import asyncio
import logging
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.transient import UpstreamBackoff, UpstreamStatusError, is_transient_transport_error
from app.crawler.base import BookshelfLoginRequired, BookshelfUnavailable
from app.models import Cookie, Source, User
from app.services.cookie_crypto import encrypt_cookie, safe_decrypt_cookie
from app.repositories.cookie import CookieRepository
from app.schemas.cookie import CookieCreate, CookieOut, CookieUpdate
from app.services.auth import get_current_user, require_admin
from app.services.source_interval import apply_source_interval

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/cookies",
    tags=["cookies"],
    dependencies=[Depends(get_current_user)],
)


def _can_access_source(user: User, source: Source) -> bool:
    if user.role in ("admin", "super_admin"):
        return True
    return source.owner_id is not None and source.owner_id == user.id


@router.get("", response_model=list[CookieOut])
async def list_cookies(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if user.role not in ("admin", "super_admin"):
        rows = await db.execute(
            select(Cookie)
            .join(Source, Source.id == Cookie.source)
            .where(Source.owner_id == user.id)
        )
        return list(rows.scalars().all())
    # The settings panel requests the full list, including sources beyond
    # the generic repository's default first page of fifty.
    return list(await db.scalars(select(Cookie)))


@router.post("", response_model=CookieOut, status_code=201)
async def create_cookie(
    payload: CookieCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        repo = CookieRepository(db)
        source = await db.get(Source, payload.source)
        if source is None or not _can_access_source(user, source):
            raise HTTPException(status_code=404, detail="Source not found")
        existing = await repo.get_by_source(payload.source)
        if existing:
            raise HTTPException(status_code=409, detail="Cookie for this source already exists")

        encrypted = encrypt_cookie(payload.cookie_data)
        cookie = Cookie(
            id=str(uuid4()),
            source=payload.source,
            cookie_data=encrypted,
            expired_at=payload.expired_at,
        )
        result = await repo.add(cookie)
        await db.commit()
        await db.refresh(result)
        logger.info("Cookie saved for source=%s id=%s", payload.source, cookie.id)
        return result
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to save cookie for source=%s", payload.source)
        raise HTTPException(status_code=500, detail=f"Internal error while saving cookie: {str(exc)[:300]}")


@router.get("/{cookie_id}", response_model=CookieOut)
async def get_cookie(
    cookie_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    repo = CookieRepository(db)
    cookie = await repo.get(cookie_id)
    if cookie is None:
        raise HTTPException(status_code=404, detail="Cookie not found")
    source = await db.get(Source, cookie.source)
    if source is None or not _can_access_source(user, source):
        raise HTTPException(status_code=404, detail="Cookie not found")
    return cookie


@router.put("/{cookie_id}", response_model=CookieOut)
async def update_cookie(
    cookie_id: str,
    payload: CookieUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    repo = CookieRepository(db)
    cookie = await repo.get(cookie_id)
    if cookie is None:
        raise HTTPException(status_code=404, detail="Cookie not found")
    source = await db.get(Source, cookie.source)
    if source is None or not _can_access_source(user, source):
        raise HTTPException(status_code=404, detail="Cookie not found")
    data = payload.model_dump(exclude_unset=True)
    if "cookie_data" in data and data["cookie_data"] is not None:
        cookie.cookie_data = encrypt_cookie(data["cookie_data"])
    if "expired_at" in data:
        cookie.expired_at = data["expired_at"]
    await db.flush()
    await db.commit()
    await db.refresh(cookie)
    logger.info(
        "Cookie updated for source=%s id=%s (cookie_data replaced=%s, expired_at=%s)",
        cookie.source,
        cookie.id,
        "cookie_data" in data and data["cookie_data"] is not None,
        cookie.expired_at,
    )
    return cookie


@router.delete("/{cookie_id}", status_code=204)
async def delete_cookie(
    cookie_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    repo = CookieRepository(db)
    cookie = await repo.get(cookie_id)
    if cookie is None:
        raise HTTPException(status_code=404, detail="Cookie not found")
    source = await db.get(Source, cookie.source)
    if source is None or not _can_access_source(user, source):
        raise HTTPException(status_code=404, detail="Cookie not found")
    await repo.delete(cookie)
    await db.commit()


@router.post("/test", status_code=200)
async def test_cookie(
    payload: CookieCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Test if a cookie works by attempting to fetch the bookshelf.

    Does NOT save the cookie. Returns book count if successful.
    """
    from app.crawler.registry import get_plugin

    source = await db.get(Source, payload.source)
    if source is None or not _can_access_source(user, source):
        raise HTTPException(status_code=404, detail="Source not found")

    value = payload.cookie_data.strip()
    if not value:
        saved = await CookieRepository(db).get_by_source(payload.source)
        if not saved or not saved.cookie_data:
            raise HTTPException(400, "请先输入 Cookie 或登录此书源。")
        value = safe_decrypt_cookie(saved.cookie_data)

    config = source.config if source.plugin_name == "yuedu" else None
    try:
        plugin = get_plugin(source.plugin_name, config=config)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    apply_source_interval(plugin, source)

    if not hasattr(plugin, "fetch_bookshelf"):
        raise HTTPException(
            status_code=400,
            detail=f"Source '{payload.source}' does not support bookshelf fetch",
        )

    # This request has no database writes. Release the connection before
    # waiting for a rate-limited site or a slow proxy.
    await db.rollback()
    plugin.set_cookie(value)

    try:
        async with asyncio.timeout(max(1, settings.COOKIE_CHECK_ITEM_TIMEOUT)):
            shelf = await plugin.fetch_bookshelf(value)
        if not shelf:
            return {
                "status": "unknown",
                "message": "书架为空或未找到书架，无法确认 Cookie 是否有效。",
                "books_count": 0,
                "sample_books": [],
            }
        return {
            "status": "ok",
            "message": f"书架请求成功，识别到 {len(shelf)} 本书。",
            "books_count": len(shelf),
            "sample_books": [
                {"title": b.title, "author": b.author} for b in shelf[:5]
            ],
        }
    except UpstreamBackoff:
        raise
    except UpstreamStatusError as exc:
        raise HTTPException(502, f"书源返回 HTTP {exc.status_code}，请稍后再测试。") from exc
    except BookshelfLoginRequired as exc:
        raise HTTPException(400, str(exc)) from exc
    except BookshelfUnavailable as exc:
        raise HTTPException(502, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(504, "测试书架超时，请检查网络、代理和书源请求间隔。") from exc
    except Exception as exc:
        if is_transient_transport_error(exc):
            raise HTTPException(502, "书架连接失败，请检查网络和代理设置。") from exc
        raise HTTPException(400, "无法测试 Cookie，请检查书架规则。") from exc
    finally:
        if hasattr(plugin, "close"):
            try:
                await plugin.close()
            except Exception:
                pass


@router.post("/{cookie_id}/refresh", status_code=200)
async def refresh_cookie(
    cookie_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Refresh an expired cookie using stored credentials (auto-login)."""
    from app.services.cookie_health import CookieHealthService
    cookie = await db.get(Cookie, cookie_id)
    if cookie is None:
        raise HTTPException(status_code=404, detail="Cookie not found")
    source = await db.get(Source, cookie.source)
    if source is None or not _can_access_source(user, source):
        raise HTTPException(status_code=404, detail="Cookie not found")
    try:
        result = await CookieHealthService.refresh_single_cookie(cookie_id)
        if result.get("success"):
            return {"status": "ok", "message": result.get("message", "Cookie refreshed")}
        raise HTTPException(status_code=400, detail=result.get("error", "Refresh failed"))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/health-check", status_code=200, dependencies=[Depends(require_admin)])
async def check_all_cookies_health(db: AsyncSession = Depends(get_db)):
    """Check all cookies and auto-refresh any that are expired/invalid."""
    from app.services.cookie_health import CookieHealthService
    return await CookieHealthService.check_all_cookies()
