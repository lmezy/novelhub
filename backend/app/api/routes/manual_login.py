"""User-scoped interactive browser login for a saved source credential."""

import logging
import time
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.crawler.plugins.yuedu.login import YueduLoginParser
from app.models import Source, User
from app.models.source_credential import SourceCredential
from app.repositories.cookie import CookieRepository
from app.services.auth import get_current_user
from app.services.cookie_crypto import decrypt_cookie, encrypt_cookie
from app.services.manual_login import ManualLoginManager, ManualLoginSession
from app.services.proxy_config import ProxyConfigError

logger = logging.getLogger(__name__)
router = APIRouter(tags=["manual-login"])


class ClickRequest(BaseModel):
    x: int
    y: int


class TypeRequest(BaseModel):
    text: str


class KeyRequest(BaseModel):
    key: str


class ScrollRequest(BaseModel):
    delta_y: int = 300


async def _login_source(db: AsyncSession, cred_id: str, user: User):
    cred = await db.get(SourceCredential, cred_id)
    source = await db.get(Source, cred.source) if cred else None
    if source is None or (user.role not in ("admin", "super_admin") and source.owner_id != user.id):
        raise HTTPException(404, "书源账号不存在或你已无权管理该书源。")

    config = (source.config or {}) if source.plugin_name == "yuedu" else {}
    parser = YueduLoginParser({**config, "bookSourceUrl": config.get("bookSourceUrl") or source.url})
    login_url = parser.resolve_login_url()
    if not login_url:
        raise HTTPException(400, "无法确定登录页，请检查书源网址和登录地址。")
    return cred, source, parser.base_url or login_url, login_url


@router.post("/credentials/{cred_id}/manual-login/start")
async def start_manual_login(
    cred_id: str,
    response: Response,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    cred, source, base_url, login_url = await _login_source(db, cred_id, user)
    session = ManualLoginSession(
        user_id=user.id, credential_id=cred_id, source_id=source.id,
        source_name=source.name or source.id, base_url=base_url, login_url=login_url,
    )
    username, password = cred.username, decrypt_cookie(cred.password_encrypted)
    # Return the connection before launching Chromium or waiting for the proxy.
    await db.rollback()
    try:
        snapshot = await ManualLoginManager.start(session, username, password)
    except ProxyConfigError as exc:
        raise HTTPException(503, str(exc)) from exc
    except ConnectionError:
        raise HTTPException(502, "无法打开登录页，请检查书源网址、网络和代理设置。") from None
    except Exception as exc:
        logger.warning("Login browser unavailable (%s)", type(exc).__name__)
        raise HTTPException(503, "无法启动登录浏览器，请检查后端的 Chromium 安装和可用内存。") from None

    response.headers["Cache-Control"] = "no-store"
    return {
        **snapshot, "session_id": session.session_id, "login_url": login_url,
        "source_name": session.source_name, "error": None,
    }


async def _get_session(
    session_id: str,
    response: Response,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AsyncIterator[ManualLoginSession]:
    session = ManualLoginManager.get_session(session_id)
    missing = HTTPException(404, "登录窗口已关闭或超时，请重新打开。")
    if session is None or session.user_id != user.id:
        raise missing

    # Keep the screenshot and the action producing it together. A queued
    # action may acquire the lock after finish, cancel or the idle timer.
    async with session.lock:
        if ManualLoginManager.get_session(session_id) is not session:
            raise missing
        try:
            _, source, base_url, login_url = await _login_source(db, session.credential_id, user)
            if (source.id, base_url, login_url) != (session.source_id, session.base_url, session.login_url):
                raise missing
        except HTTPException:
            await ManualLoginManager.remove(session)
            raise missing from None
        await db.rollback()
        response.headers["Cache-Control"] = "no-store"
        try:
            yield session
        finally:
            session.last_used = time.monotonic()


LoginSession = Annotated[ManualLoginSession, Depends(_get_session)]


@router.post("/manual-login/{session_id}/click")
async def manual_login_click(session: LoginSession, req: ClickRequest):
    return await session.click(req.x, req.y)


@router.post("/manual-login/{session_id}/type")
async def manual_login_type(session: LoginSession, req: TypeRequest):
    return await session.type_text(req.text)


@router.post("/manual-login/{session_id}/key")
async def manual_login_key(session: LoginSession, req: KeyRequest):
    return await session.press_key(req.key)


@router.post("/manual-login/{session_id}/scroll")
async def manual_login_scroll(session: LoginSession, req: ScrollRequest):
    return await session.scroll(req.delta_y)


@router.get("/manual-login/{session_id}/screenshot")
async def manual_login_screenshot(session: LoginSession):
    return {**await session.snapshot(), "url": await session.get_url()}


@router.post("/manual-login/{session_id}/finish")
async def manual_login_finish(session: LoginSession, db: AsyncSession = Depends(get_db)):
    cookie_str = await session.source_cookies()
    if not cookie_str:
        # Keep the window available for the user to complete the login.
        raise HTTPException(400, "还没有此书源可用的 Cookie，请完成登录后再保存。")

    await CookieRepository(db).save_login(session.source_id, encrypt_cookie(cookie_str))
    await db.commit()
    await ManualLoginManager.remove(session)
    return {"message": "Login successful, cookie saved", "source": session.source_id}


@router.post("/manual-login/{session_id}/cancel")
async def manual_login_cancel(session: LoginSession):
    await ManualLoginManager.remove(session)
    return {"message": "Session cancelled"}
