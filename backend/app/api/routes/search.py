from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Literal
from loguru import logger
from sqlalchemy import or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.database import get_db
from app.models import Book, BookCustomTag, BookTag, CustomTag, Tag, User
from app.services.auth import get_current_user, get_current_user_or_token
from app.services.visibility import apply_book_visibility, can_view_all_ages, can_view_r18, visible_tags
from pydantic import BaseModel, Field

from app.services.search import search_service
from app.services.search_index import read_rebuild_progress
from app.services.search_recent import BookRanking


class SearchResult(BaseModel):
    hits: list[dict]
    total: int
    offset: int
    limit: int


class SearchCondition(BaseModel):
    field: Literal[
        "title",
        "author",
        "chapter_title",
        "description",
        "content",
        "tags",
        "category",
    ]
    mode: Literal["exact", "fuzzy"] = "exact"
    value: str = ""


class AdvancedSearchRequest(BaseModel):
    conditions: list[SearchCondition] = Field(default_factory=list)
    match: Literal["and", "or"] = "and"
    #: ``book`` aggregates 正文 ANDs per book: a book qualifies when each
    #: condition appears somewhere in it, even in different chapters (the
    #: chapter-level default needs them in the same chapter).  Only meaningful
    #: for two or more 正文 conditions joined with AND.
    aggregate: Literal["chapter", "book"] = "chapter"
    scope: Literal["all", "books", "chapters"] = "all"
    tag: str | None = None
    source_id: str | None = None
    # ``/novels`` and ``/comics`` search their own half of the library; the
    # index used to ignore the distinction and returned both kinds together.
    kind: Literal["novel", "comic"] | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


router = APIRouter(prefix="/search", tags=["search"])


async def _load_book_meta(
    db: AsyncSession,
    book_ids: set[str],
    user: User,
) -> dict[str, tuple[str | None, bool, str | None, str | None]]:
    """``book_id -> (owner_id, is_public, cover, display_cover)`` for one page.

    One query serves both jobs the route needs: the visibility decision and the
    cover the result list draws.  The cover deliberately does *not* live in the
    search index -- a re-sync or a user-chosen cover would then need an index
    write, and ``PUT /books/{id}/cover`` does not do one, so the index would go
    stale.  The page is at most ``limit`` hits, so this is a single small query.
    """
    if not book_ids:
        return {}
    query = select(Book.id, Book.owner_id, Book.is_public, Book.cover, Book.display_cover)
    rows = await db.execute(apply_book_visibility(query.where(Book.id.in_(book_ids)), user))
    return {
        str(book_id): (owner_id, bool(is_public), cover, display_cover)
        for book_id, owner_id, is_public, cover, display_cover in rows.all()
    }


async def _page_tags(db: AsyncSession, book_ids: set[str], user: User) -> dict[str, list[str]]:
    """Read the current page's labels, including only custom tags visible to this reader."""
    if not book_ids:
        return {}
    rows = await db.execute(union_all(
        select(BookTag.book_id, Tag.name).join(Tag).where(BookTag.book_id.in_(book_ids)),
        select(BookCustomTag.book_id, CustomTag.name).join(CustomTag).where(
            BookCustomTag.book_id.in_(book_ids),
            or_(CustomTag.is_public.is_(True), CustomTag.owner_id == user.id),
        ),
    ))
    labels: dict[str, set[str]] = {}
    for book_id, name in rows.all():
        if name:
            labels.setdefault(book_id, set()).add(name)
    return {key: visible_tags(user, sorted(names)) for key, names in labels.items()}


def _cover_path(book_id: str, meta: tuple | None) -> str | None:
    """The URL a search result shows for a book's cover, or ``None``.

    Same rule as ``books._book_cover_value``: a user-chosen cover wins, a remote
    URL is used as-is, and a locally stored file is reached through the
    ``/api/books/{id}/cover`` route.  Unlike ``_book_cover_value`` this returns
    ``None`` when the book has no cover at all, so the list can hide the slot
    instead of pointing an ``<img>`` at a guaranteed 404.
    """
    if meta is None:
        return None
    cover = meta[3] or meta[2]
    if not cover:
        return None
    if cover.startswith(("http://", "https://", "data:", "/api/books/")):
        return cover
    return f"/api/books/{book_id}/cover"


def _with_cover(hit: dict, meta: tuple | None) -> dict:
    """Attach the display cover to one hit (books and chapters alike).

    A chapter hit reaches its book through ``book_id``, and the cover lives on
    the book, so both types of result end up with a picture of the same book.
    """
    book_id = str(hit.get("book_id") or hit.get("id") or "")
    cover = _cover_path(book_id, meta)
    if cover is None:
        return hit
    return {**hit, "cover": cover, "cover_url": cover}


async def _filter_visible_hits(
    user: User,
    db: AsyncSession,
    hits: list[dict],
) -> list[dict]:
    keyed = [(str(hit.get("book_id") or hit.get("id") or ""), hit) for hit in hits]
    try:
        meta = await _load_book_meta(db, {key for key, _ in keyed if key}, user)
        tags = await _page_tags(db, {key for key, hit in keyed if key in meta and "tags" in hit}, user)
    except Exception as exc:
        # An index may still hold an old rating, owner or deleted book.
        logger.warning("Could not verify search visibility: {}", exc)
        raise HTTPException(status_code=503, detail="暂时无法核对书籍可见范围，请稍后重试") from exc
    visible = []
    for key, hit in keyed:
        if key not in meta:
            continue
        if "tags" in hit:
            hit = {**hit, "tags": tags.get(key, [])}
        visible.append(_with_cover(hit, meta[key]))
    return visible


@router.get("", response_model=SearchResult)
async def search(
    user: User = Depends(get_current_user_or_token),
    db: AsyncSession = Depends(get_db),
    q: str = Query(default="", description="Search query"),
    scope: str = Query("books", pattern="^(books|chapters)$"),
    tag: str | None = Query(default=None, description="Book tag name"),
    kind: str | None = Query(default=None, description="novel | comic"),
    offset: int = 0,
    limit: int = 20,
):
    allow_r18 = can_view_r18(user)
    allow_all_ages = can_view_all_ages(user)
    # ``search_service`` speaks the synchronous Meilisearch client, and this
    # backend runs a single uvicorn worker: calling it directly from the event
    # loop froze *every* other request for the whole search.  A 正文 search
    # measured 105 s against the live index, so one reader's search was a
    # 105-second outage for everybody.  The thread pool keeps the loop serving
    # while the search runs.
    if scope == "books":
        result = await run_in_threadpool(
            search_service.search_books,
            q,
            offset=offset,
            limit=limit,
            allow_r18=allow_r18,
            allow_all_ages=allow_all_ages,
            tag=tag,
            kind=kind,
            owner_clause=search_service.owner_visibility_clause(
                user.id, user.role in ("admin", "super_admin")
            ),
        )
    else:
        result = await run_in_threadpool(
            search_service.search_chapters,
            q,
            offset=offset,
            limit=limit,
            allow_r18=allow_r18,
            allow_all_ages=allow_all_ages,
            tag=tag,
            kind=kind,
            owner_clause=search_service.owner_visibility_clause(
                user.id, user.role in ("admin", "super_admin")
            ),
        )

    hits = await _filter_visible_hits(user, db, result["hits"])
    # Same rule as ``/advanced``: the count is everybody's, so a non-admin client
    # still knows there is a page 2 (see the comment there).
    return SearchResult(
        hits=hits,
        total=int(result.get("total", result.get("estimatedTotalHits", len(hits)))),
        offset=result.get("offset", offset),
        limit=result.get("limit", limit),
    )


@router.post("/advanced", response_model=SearchResult)
async def advanced_search(
    payload: AdvancedSearchRequest,
    user: User = Depends(get_current_user_or_token),
    db: AsyncSession = Depends(get_db),
):
    allow_r18 = can_view_r18(user)
    allow_all_ages = can_view_all_ages(user)
    # Same reason as ``GET /search`` above: an advanced search is a synchronous
    # engine call that can run for minutes on a broad 正文 query, and blocking
    # the event loop for it takes the whole API down with it.
    result = await run_in_threadpool(
        search_service.advanced_search,
        [condition.model_dump() for condition in payload.conditions],
        live_books=True,
        match=payload.match,
        aggregate=payload.aggregate,
        scope=payload.scope,
        tag=payload.tag,
        source_id=payload.source_id,
        kind=payload.kind,
        offset=payload.offset,
        limit=payload.limit,
        allow_r18=allow_r18,
        allow_all_ages=allow_all_ages,
        owner_clause=search_service.owner_visibility_clause(
            user.id, user.role in ("admin", "super_admin")
        ),
    )
    if isinstance(result, BookRanking):
        result = await result.page(
            db, user, search_service, kind=payload.kind, source_id=payload.source_id,
            offset=payload.offset, limit=payload.limit,
        )
    result["hits"] = await _filter_visible_hits(user, db, result["hits"])
    # The total is served to everyone.  It used to be blanked to ``len(hits)``
    # for non-admins, to avoid counting books their visibility rules hide -- but
    # a total that can never exceed one page turns paging off for exactly the
    # users who need it ("下一页" was disabled forever and the page counter said
    # "1 / 1").  The count itself reveals nothing about *which* books are hidden,
    # and the sum of visible + hidden hits is a closer answer than "however many
    # happened to fit on this page".
    return SearchResult(**result)


@router.get("/index/stats")
async def index_stats(user: User = Depends(get_current_user)):
    """Get Meilisearch index statistics."""
    return await run_in_threadpool(search_service.get_index_stats)


@router.post("/index/rebuild")
async def rebuild_index(
    wait: bool = False,
    user: User = Depends(get_current_user),
):
    """Rebuild search indexes from database and storage records.

    The rebuild reads every chapter file and pushes ~760 000 documents, which is
    hours of work on a NAS.  It therefore runs **in the background** by default:
    this returns immediately and the UI polls ``/index/rebuild/status``.  Send
    ``?wait=true`` for the old blocking behaviour (scripts, smoke tests).
    """
    if not wait:
        progress = search_service.start_rebuild()
        status = "running" if progress.get("running") else "started"
        return {"status": status, "progress": progress}
    try:
        result = await search_service.rebuild_index(
            progress=search_service.rebuild_progress_callback(),
        )
        return {"status": "ok", **result}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/index/rebuild/status")
async def rebuild_status(user: User = Depends(get_current_user)):
    """Progress of the current/last rebuild (bars, counters, ETA inputs)."""
    return read_rebuild_progress()


@router.post("/index/rebuild/cancel")
async def rebuild_cancel(user: User = Depends(get_current_user)):
    """Ask a running rebuild to stop after the batch it is writing."""
    return search_service.cancel_rebuild()


@router.post("/index/kinds")
async def sync_index_kinds(user: User = Depends(get_current_user)):
    """Copy ``books.kind`` into the books index (novel/comic search filter).

    Runs automatically on startup when the index still lacks the field; this
    endpoint is the manual escape hatch after a re-classification.
    """
    try:
        return {"status": "ok", **await search_service.sync_book_kinds(force=True)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/index/grams")
async def sync_index_grams(user: User = Depends(get_current_user)):
    """Merge the derived gram fields into both indexes (metadata search depth).

    A metadata search can only see every match once *every* document carries
    these fields, and it falls back to the old truncated window until then.  The
    startup task calls this on an index that still lacks them; this endpoint is
    the manual escape hatch after restoring or re-importing an index.
    """
    try:
        return {"status": "ok", **await search_service.sync_book_grams(force=True)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
