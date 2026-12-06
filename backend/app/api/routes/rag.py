"""RAG (Retrieval-Augmented Generation) API endpoints."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models import Book, Chapter, ChapterEmbedding, User
from app.services import book_profiles, discovery, discovery_ai, library_jobs, rag_jobs
from app.services.ai_client import AIError
from app.services.ai_config import get_ai_config
from app.services.auth import get_current_user, require_admin
from app.services.book_kind import KIND_COMIC
from app.services.rag import RAGService
from app.services.search import search_service
from app.services.visibility import ensure_book_visible


router = APIRouter(prefix="/rag", tags=["rag"])


class RAGSearchRequest(BaseModel):
    book_id: str = Field(..., description="Book to search within")
    query: str = Field(..., description="Semantic search query")
    top_k: int = Field(default=5, ge=1, le=20)


class RAGSearchResult(BaseModel):
    chapter_id: str
    chapter_number: int
    chapter_title: str
    chunk_index: int
    content: str
    similarity: float


class RAGIndexResult(BaseModel):
    book_id: str
    chapters: int = 0
    indexed_chapters: int = 0
    chunks: int = 0
    truncated: bool = False
    skipped: bool = False
    reason: str = ""
    model: str = ""
    title: str = ""


class RAGIndexStatus(BaseModel):
    book_id: str
    indexed: bool
    chunks: int
    indexed_chapters: int
    total_chapters: int
    ready: bool
    embeddings_supported: bool
    embedding_model: str = ""


class RAGIndexedBook(BaseModel):
    book_id: str
    title: str = ""
    chunks: int = 0
    chapters: int = 0
    indexed_at: str | None = None


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ValueError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, AIError):
        return HTTPException(status_code=502, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


@router.get("/status/{book_id}", response_model=RAGIndexStatus)
async def index_status(book_id: str, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    """Whether this book is ready for semantic search."""
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    return await RAGService(db).index_status(book_id)


@router.get("/index", response_model=list[RAGIndexedBook],
            dependencies=[Depends(require_admin)])
async def list_indexed(limit: int = Query(50, ge=1, le=200),
                       db: AsyncSession = Depends(get_db)):
    """Books that currently have RAG vectors (admin view)."""
    return await RAGService(db).list_indexed_books(limit=limit)


@router.post("/index/{book_id}", response_model=RAGIndexResult,
             dependencies=[Depends(require_admin)])
async def index_book(
    book_id: str,
    force: bool = Query(False, description="Rebuild even if already indexed"),
    chapter_start: int | None = Query(None, ge=1),
    chapter_end: int | None = Query(None, ge=1),
    max_chunks: int | None = Query(None, ge=0, description="0 or omitted indexes all chunks"),
    db: AsyncSession = Depends(get_db),
):
    """Index all chapters of a book for semantic search."""
    try:
        return await RAGService(db).index_book(
            book_id, force=force,
            chapter_start=chapter_start, chapter_end=chapter_end,
            max_chunks=max_chunks,
        )
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/search", response_model=list[RAGSearchResult])
async def search_chunks(
    payload: RAGSearchRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Semantic search within a book's indexed content."""
    book = await db.get(Book, payload.book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    try:
        return await RAGService(db).search(
            book_id=payload.book_id,
            query=payload.query,
            top_k=payload.top_k,
        )
    except Exception as exc:
        raise _http_error(exc) from exc


@router.delete("/index/{book_id}", dependencies=[Depends(require_admin)])
async def delete_index(book_id: str, db: AsyncSession = Depends(get_db)):
    """Remove RAG index for a book."""
    await RAGService(db).delete_book_index(book_id)
    return {"status": "deleted"}


# ---------------------------------------------------------------------------
# Background indexing: the reader's "打开即建" queue and the admin batch run.
#
# Both live behind the same runner (app.services.rag_jobs), one book at a time.
# ---------------------------------------------------------------------------


class RAGBatchRequest(BaseModel):
    limit: int = Field(default=20, ge=0, description="0 selects all eligible books")
    max_chunks: int = Field(
        default=rag_jobs.DEFAULT_BATCH_CHUNKS, ge=0, description="0 indexes all chunks"
    )
    #: ``unindexed`` = newest novels that have no vectors yet; ``book_ids`` =
    #: exactly the ids given. A positive ``limit`` caps either selection.
    scope: str = Field(default="unindexed", description="unindexed | book_ids")
    book_ids: list[str] = Field(default_factory=list)


@router.post("/auto/{book_id}")
async def auto_index_book(book_id: str, user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    """Queue this book for background indexing (no-op unless enabled).

    Called by the reader when a book is opened; it never blocks and every
    refusal is a reason string, so the panel can stay silent.
    """
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    return await rag_jobs.request_auto(db, book)


@router.post("/batch", dependencies=[Depends(require_admin)])
async def start_batch(
    payload: RAGBatchRequest, include_queue: bool = True, db: AsyncSession = Depends(get_db),
):
    """Queue eligible books for background indexing."""
    if library_jobs.read_state().get("running"):
        raise HTTPException(status_code=409, detail="书库画像正在构建，等它结束再建索引")
    candidates = select(Book.id, Book.title).where(
        or_(Book.kind.is_(None), Book.kind != KIND_COMIC),
        exists().where(Chapter.book_id == Book.id, Chapter.content_path.is_not(None)),
    )
    titles: dict[str, str] = {}
    if payload.scope == "book_ids":
        requested = list(dict.fromkeys(str(i) for i in payload.book_ids if i))
        if payload.limit:
            requested = requested[:payload.limit]
        if not requested:
            raise HTTPException(status_code=400, detail="没有提供书籍 ID")
        # Keep large explicit selections within the database's bind-parameter limit.
        for offset in range(0, len(requested), 1000):
            book_ids = requested[offset:offset + 1000]
            rows = await db.execute(candidates.where(Book.id.in_(book_ids)))
            titles.update(rows.all())
        ids = [book_id for book_id in requested if book_id in titles]
    else:
        query = candidates.where(~exists().where(ChapterEmbedding.book_id == Book.id))
        query = query.order_by(Book.updated_at.desc()).limit(payload.limit or None)
        rows = (await db.execute(query)).all()
        titles = {row[0]: row[1] for row in rows}
        ids = list(titles)

    if not ids:
        return {
            "queued": 0,
            "candidates": 0,
            "message": "没有符合条件的小说。请检查章节和现有索引。",
        }
    try:
        result = rag_jobs.start_batch(
            ids, max_chunks=payload.max_chunks, titles=titles, include_queue=include_queue,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    result["candidates"] = len(ids)
    return result


#: The panel polls the job status every few seconds; counting a multi-million
#: row table that often is wasteful, so the aggregate stats are cached briefly.
_STATS_TTL_SECONDS = 30.0
_stats_cache: dict[str, Any] = {"at": 0.0, "stats": None}


async def _index_stats(db: AsyncSession, cfg) -> dict[str, Any]:
    now = time.monotonic()
    cached = _stats_cache.get("stats")
    if cached is not None and now - float(_stats_cache.get("at") or 0.0) < _STATS_TTL_SECONDS:
        return cached
    indexed_books = int(await db.scalar(
        select(func.count(func.distinct(ChapterEmbedding.book_id)))
    ) or 0)
    chunks = int(await db.scalar(select(func.count()).select_from(ChapterEmbedding)) or 0)
    try:
        db_bytes = int(await db.scalar(
            text("select pg_total_relation_size('chapter_embeddings')")
        ) or 0)
    except Exception:  # pragma: no cover - the estimate is optional
        db_bytes = 0
    stats = {
        "indexed_books": indexed_books,
        "chunks": chunks,
        "db_bytes": db_bytes,
        "embeddings_supported": cfg.embeddings_supported,
        "embedding_model": cfg.effective_embedding_model,
        "auto_index_enabled": cfg.rag_auto_index,
        "rag_enabled": cfg.rag_enabled,
    }
    _stats_cache["at"] = now
    _stats_cache["stats"] = stats
    return stats


@router.get("/jobs/status", dependencies=[Depends(require_admin)])
async def jobs_status(include_queue: bool = True, db: AsyncSession = Depends(get_db)):
    """Progress of the background queue plus what is already indexed."""
    state = rag_jobs.status(include_queue=include_queue)
    cfg = await get_ai_config(db)
    state["stats"] = await _index_stats(db, cfg)
    return state


@router.post("/jobs/cancel", dependencies=[Depends(require_admin)])
async def cancel_jobs(include_queue: bool = True):
    """Stop after the book currently being indexed."""
    state = rag_jobs.cancel()
    if not include_queue:
        state.pop("queue", None)
    return state


# ---------------------------------------------------------------------------
# Cross-book discovery ("找相似的书"): one profile per book, pgvector HNSW.
#
# Profile recall covers the library. Chapter evidence refines the shortlist.
# ---------------------------------------------------------------------------


class LibraryBuildRequest(BaseModel):
    limit: int = Field(
        default=library_jobs.DEFAULT_BOOKS_PER_RUN, ge=0,
        description="Maximum books to process, or 0 for all eligible books",
    )
    force: bool = Field(default=False, description="Rebuild books that already have a profile")


class LibrarySearchRequest(BaseModel):
    query: str = Field(default="", description="Standalone scene or optional focus for the source book")
    book_id: str | None = Field(default=None, description="Find books similar to this one")
    top_k: int = Field(default=10, ge=1, le=30)
    # Older clients omit this field and use embedding search without chat.
    use_ai: bool | None = None
    page: int | None = Field(default=None, ge=0, description="Zero-based keyword page. Enables progressive results.")
    keyword_only: bool = False
    seen_books: list[str] = Field(default_factory=list)
    anchor_token: str | None = Field(default=None, max_length=64)


@router.post("/library/build", dependencies=[Depends(require_admin)])
async def build_library_profiles(payload: LibraryBuildRequest):
    """Queue a library profile build, optionally bounded by ``limit`` books."""
    try:
        return library_jobs.start(limit=payload.limit, force=payload.force)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/library/status", dependencies=[Depends(require_admin)])
async def library_status(db: AsyncSession = Depends(get_db)):
    state = library_jobs.status()
    state["stats"] = await book_profiles.stats(db)
    return state


@router.post("/library/cancel", dependencies=[Depends(require_admin)])
async def library_cancel():
    return library_jobs.cancel()


async def _timed_search(response, stage, operation):
    start = time.perf_counter()
    try:
        return await operation
    finally:
        response.headers.append("Server-Timing", f"{stage};dur={(time.perf_counter() - start) * 1000:.1f}")


@router.post("/library/search")
async def library_search(payload: LibrarySearchRequest, response: Response,
                         user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    """Find books whose story resembles a scene, or that book."""
    query = str(payload.query or "").strip()
    if not query and not payload.book_id:
        raise HTTPException(status_code=400, detail="请提供一段情节描述，或指定一本书")

    seed = None
    if payload.book_id:
        seed = await db.get(Book, payload.book_id)
        if not ensure_book_visible(user, seed):
            raise HTTPException(status_code=404, detail="书籍不存在")
        if seed.kind == KIND_COMIC:
            raise HTTPException(status_code=400, detail="漫画没有可供情节匹配的小说正文。")
    paged = payload.page is not None
    local_text = payload.keyword_only or (payload.use_ai is False and bool(query))
    cfg = None if local_text else await get_ai_config(db)
    use_keywords = cfg is None or not cfg.embeddings_supported
    intent = None
    ai_status = "off"
    anchor_key = None
    if paged and not use_keywords:
        anchor_key = (user.id, payload.book_id, query, payload.use_ai, cfg.embedding_space, cfg.configured)
    token = payload.anchor_token
    cached = discovery.read_anchor(token, anchor_key) if paged and token and anchor_key else None
    if cached:
        vector, references, intent, ai_status = cached
    if not cached and payload.use_ai and query and not use_keywords:
        if cfg.configured:
            # This read-only session can return its connection while the chat provider runs.
            await db.close()
            try:
                intent = await _timed_search(response, "interpret", discovery_ai.interpret(cfg, query))
                ai_status = "no_candidates"
            except AIError:
                ai_status = "interpret_failed"
        else:
            ai_status = "unconfigured"
    if not cached and not use_keywords:
        try:
            vector, references = await _timed_search(response, "anchor", discovery.search_anchor(
                db, cfg, seed, query, scene=intent.scene if intent else "", allow_embed=payload.use_ai is not False,
            ))
            use_keywords = not vector
            if paged and vector:
                token = discovery.save_anchor(anchor_key, (vector, references, intent, ai_status))
        except AIError:
            use_keywords = True
    has_more = False
    if not use_keywords:
        rows = await _timed_search(response, "profiles", book_profiles.similar_books(
            db, vector, model=cfg.effective_embedding_model, space=cfg.embedding_space, user=user,
            limit=payload.top_k + 1 if paged else discovery.CANDIDATE_BOOKS, exclude_book_id=payload.book_id,
            **({"seen": payload.seen_books, "exhaustive": True} if paged else {}),
        ))
        if payload.use_ai is False and not rows and not payload.seen_books:
            use_keywords = True
    if use_keywords:
        keywords = discovery.keyword_query(query, seed)
        if paged and keywords.strip():
            rows, has_more = await _timed_search(response, "keywords", asyncio.to_thread(
                search_service.discovery_hits, keywords, user=user, exclude_book_id=payload.book_id,
                limit=payload.top_k, page=payload.page,
            ))
        else:
            rows = await _timed_search(response, "keywords", discovery.keyword_search(keywords, seed, user))
        intent = None
        ai_status = "off" if payload.use_ai is False else "local_fallback"
    context = {"query": query, "model": None if use_keywords else cfg.effective_embedding_model,
               "ai_status": ai_status, "search_mode": "keyword" if use_keywords else "vector",
               "intent": intent.model_dump() if intent else None,
               "source_title": seed.title if seed else None,
               "has_more": has_more, "anchor_token": token if paged and not use_keywords else None}
    best: dict[str, dict[str, Any]] = {}
    for row in rows:
        best.setdefault(row["book_id"], row)
        if not paged and len(best) == discovery.CANDIDATE_BOOKS:
            break
    if paged and not use_keywords and len(best) > payload.top_k:
        context["has_more"] = True
        best = dict(list(best.items())[:payload.top_k])
    if not best:
        return {"items": [], **context}

    # ``Book.tags`` is a joined-eager collection, so the Result has to be
    # de-duplicated before it is consumed -- without ``unique()`` SQLAlchemy
    # raises InvalidRequestError and this endpoint 500s for every query that
    # has at least one hit.
    books = list(
        (await db.scalars(select(Book).where(Book.id.in_(list(best)))))
        .unique()
        .all()
    )
    by_id = {book.id: book for book in books if book.id != payload.book_id and book.kind != KIND_COMIC
             and ensure_book_visible(user, book)}
    ranked = [row for book_id, row in best.items() if book_id in by_id]
    if use_keywords:
        if not paged:
            ranked = ranked[:payload.top_k]
        chapter_books = {row["chapter_id"]: row["book_id"] for row in ranked if row.get("chapter_id")}
        if chapter_books:
            excerpts = await _timed_search(response, "excerpts", asyncio.to_thread(
                search_service.discovery_excerpts, keywords, chapter_books,
            ))
            for row in ranked:
                if row.get("chapter_id") in excerpts:
                    row["excerpt"] = excerpts[row["chapter_id"]]
    else:
        ranked = await _timed_search(response, "rerank", discovery.rerank(db, ranked, cfg, vector, references))
    if intent and ranked:
        await db.close()
        try:
            verified = await _timed_search(response, "verify", discovery_ai.verify(cfg, query, intent, ranked, by_id, payload.top_k))
            if paged:
                verified_ids = {row["book_id"] for row in verified}
                ranked = verified + [row for row in ranked if row["book_id"] not in verified_ids]
            else:
                ranked = verified
            context["ai_status"] = "verified"
        except AIError:
            context["ai_status"] = "verify_failed"
    items = []
    if not paged:
        ranked = ranked[:payload.top_k]
    for row in ranked:
        book_id = row["book_id"]
        book = by_id[book_id]
        items.append({
            "book_id": book_id,
            "title": book.title,
            "author": getattr(book, "author_name", "") or "",
            "cover": book.display_cover or book.cover,
            "is_r18": bool(book.is_r18),
            "similarity": row["similarity"],
            "excerpt": row["excerpt"],
            "quote": row.get("quote"),
            "quote_source": row.get("quote_source"),
            "chapter_id": row.get("chapter_id"),
            "chapter_title": row.get("chapter_title"),
        })
    return {"items": items, **context}
