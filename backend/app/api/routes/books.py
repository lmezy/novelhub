from uuid import uuid4
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import lazyload, selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.file_response import cached_file_response
from app.core.config import settings
from app.core.database import get_db
from app.models import (
    Book, BookCategory, BookFavorite, BookFavoriteGroup, BookTag, Category,
    Chapter, ReadingProgress, Source, Tag, User,
)
from app.services.book_enrichment import analyze_book_text
from app.services.book_kind import KINDS, classify_stored_book, normalize_kind, refresh_search_kinds
from app.services import reclassify_progress
from app.services.auth import get_current_user, get_current_user_or_token, require_admin
from app.services.book_cleanup import delete_books
from app.services.book_title import normalize_title, normalized_title_sql
from app.services.bookshelf import favorite_group_ids_by_book
from app.services.custom_tags import list_book_custom_tags_map
from app.services.epub import EpubService
from app.services.local_file_parser import split_text_chapters
from app.services.search import search_service
from app.services.storage import BookStorage
from app.services.sync import SyncService
from app.services.visibility import (
    apply_book_visibility,
    can_view_r18,
    can_view_all_ages,
    ensure_book_visible,
    visible_tags,
)
from app.schemas.book import (
    BookCreate,
    BookHomeOut,
    BookHomeSectionOut,
    BookOut,
    BookPageOut,
    BookSourceAlternate,
    BookSourceAlternatesOut,
    FavoriteBookOut,
    FavoriteProgressOut,
    ManualAnalyzeRequest,
    ManualAnalyzeResult,
    ManualBookCreate,
)
from app.services.manual_import import ManualImportService


router = APIRouter(prefix="/books", tags=["books"])


class BatchDeleteRequest(BaseModel):
    ids: list[str]


class BatchFavoriteRequest(BaseModel):
    ids: list[str]


class BatchDeleteBySourceRequest(BaseModel):
    source_id: str


class BatchDeleteByCategoryRequest(BaseModel):
    category_id: str


class SetBookCoverRequest(BaseModel):
    source_book_id: str | None = None
    cover: str | None = None


class SetBookKindRequest(BaseModel):
    kind: Literal["novel", "comic"] | None


class PublishBookRequest(BaseModel):
    confirm_all_ages: bool = False


def _apply_kind_filter(query, kind: str | None):
    """Restrict a book query to novels or comics when ``kind`` is given."""
    value = str(kind or "").strip().lower()
    if value in KINDS:
        return query.where(Book.kind == value)
    return query


def _normalize_book_title(title: str) -> str:
    """Fold a title for the "other sources" comparison (see ``book_title``)."""
    return normalize_title(title)


def _book_cover_value(book: Book) -> str | None:
    """Return the display cover, preferring the user-selected cover."""
    cover = getattr(book, "display_cover", None) or getattr(book, "cover", None)
    if not cover:
        return None
    if cover.startswith(("http://", "https://", "data:", "/api/books/")):
        return cover
    return f"/api/books/{book.id}/cover"


def _serialize_book(
    book: Book,
    user: User,
    is_favorite: bool = False,
    custom_tags: dict[str, list[dict]] | None = None,
    shelf_group_ids: dict[str, list[str]] | None = None,
) -> BookOut:
    is_admin = user.role in ("admin", "super_admin")
    cover = _book_cover_value(book)
    if can_view_r18(user):
        category_names = [bc.category.name for bc in book.categories if bc.category]
    else:
        category_names = [
            bc.category.name
            for bc in book.categories
            if bc.category and not bc.category.is_r18
        ]
    return BookOut(
        id=book.id,
        title=book.title,
        author_id=book.author_id,
        source_id=book.source_id,
        source_book_id=book.source_book_id,
        cover=cover,
        description=book.description,
        status=book.status,
        is_r18=book.is_r18 if (is_admin or book.owner_id == user.id) else False,
        owner_id=(
            book.owner_id
            if is_admin or book.owner_id == user.id
            else None
        ),
        is_public=book.is_public,
        all_ages_confirmed=book.all_ages_confirmed,
        kind=normalize_kind(getattr(book, "kind", None)),
        kind_override=getattr(book, "kind_override", None),
        is_favorite=is_favorite,
        created_at=book.created_at,
        updated_at=book.updated_at,
        tag_names=visible_tags(user, book.tag_names),
        category_names=category_names,
        author_name=book.author_name,
        custom_tags=(custom_tags or {}).get(book.id, []),
        shelf_group_ids=(shelf_group_ids or {}).get(book.id, []),
    )


def _apply_book_visibility(query, user: User):
    return apply_book_visibility(query, user)


async def _serialize_books(db: AsyncSession, books: list[Book], user: User) -> list[BookOut]:
    if not books:
        return []
    book_ids = [book.id for book in books]
    favorite_ids = set(
        await db.scalars(
            select(BookFavorite.book_id).where(
                BookFavorite.user_id == user.id,
                BookFavorite.book_id.in_(book_ids),
            )
        )
    )
    custom_tags = await list_book_custom_tags_map(db, book_ids, user)
    return [
        _serialize_book(book, user, book.id in favorite_ids, custom_tags)
        for book in books
    ]


@router.get("", response_model=list[BookOut])
async def list_books(user: User = Depends(get_current_user_or_token), db: AsyncSession = Depends(get_db)):
    query = _apply_book_visibility(
        select(Book).options(selectinload(Book.tags), selectinload(Book.categories)),
        user,
    ).order_by(Book.updated_at.desc())
    result = await db.scalars(query)
    books = list(result.unique().all()) if hasattr(result, "unique") else list(result)
    return await _serialize_books(db, books, user)


@router.get("/home", response_model=BookHomeOut)
async def get_books_home(
    section_limit: int = Query(6, ge=1, le=12),
    kind: str | None = Query(None, description="novel | comic"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    total = int(await db.scalar(_apply_kind_filter(_apply_book_visibility(
        select(func.count()).select_from(Book), user
    ), kind)) or 0)
    latest_rows = await db.scalars(
        _apply_kind_filter(_apply_book_visibility(
            select(Book).options(selectinload(Book.tags), selectinload(Book.categories)),
            user,
        ), kind).order_by(Book.updated_at.desc(), Book.id).limit(section_limit)
    )
    latest_books = list(latest_rows.unique().all())

    category_query = select(Category).order_by(Category.name)
    if not can_view_r18(user):
        category_query = category_query.where(Category.is_r18 == False)
    categories = list((await db.scalars(category_query)).all())

    # One grouped count for every section instead of one ``count(*)`` per
    # category, and one ranked query for the previews instead of one ``LIMIT``
    # per category.  The loop this replaces issued 2 x 22 queries and took
    # 1.8 s on the live library (46 436 books / 62 668 book-category links);
    # the two queries below do the same work in ~0.2 s.
    section_rows: list[tuple[Category, int, list[Book]]] = []
    all_books = list(latest_books)
    if categories:
        count_rows = await db.execute(
            _apply_kind_filter(
                _apply_book_visibility(
                    select(
                        BookCategory.category_id,
                        func.count(Book.id).label("total"),
                    )
                    .join(Book, Book.id == BookCategory.book_id)
                    .group_by(BookCategory.category_id),
                    user,
                ),
                kind,
            )
        )
        totals = {
            str(category_id): int(total) for category_id, total in count_rows.all()
        }

        ranked = _apply_kind_filter(
            _apply_book_visibility(
                select(
                    BookCategory.category_id.label("category_id"),
                    Book.id.label("book_id"),
                    func.row_number()
                    .over(
                        partition_by=BookCategory.category_id,
                        order_by=(Book.updated_at.desc(), Book.id),
                    )
                    .label("position"),
                ).join(Book, Book.id == BookCategory.book_id),
                user,
            ),
            kind,
        ).subquery()
        preview_rows = (
            await db.execute(
                select(ranked.c.category_id, ranked.c.book_id)
                .where(ranked.c.position <= section_limit)
                .order_by(ranked.c.category_id, ranked.c.position)
            )
        ).all()
        preview_ids = list(dict.fromkeys(str(book_id) for _, book_id in preview_rows))
        preview_books: dict[str, Book] = {}
        if preview_ids:
            loaded = await db.scalars(
                select(Book)
                .where(Book.id.in_(preview_ids))
                .options(selectinload(Book.tags), selectinload(Book.categories))
            )
            preview_books = {book.id: book for book in loaded.unique().all()}
        previews: dict[str, list[Book]] = {}
        for category_id, book_id in preview_rows:
            book = preview_books.get(str(book_id))
            if book is not None:
                previews.setdefault(str(category_id), []).append(book)
        for category in categories:
            section_books = previews.get(str(category.id), [])
            section_total = totals.get(str(category.id), 0)
            if not section_total:
                continue
            section_rows.append((category, section_total, section_books))
            all_books.extend(section_books)

    serialized = await _serialize_books(
        db,
        list({book.id: book for book in all_books}.values()),
        user,
    )
    by_id = {book.id: book for book in serialized}
    return BookHomeOut(
        total=total,
        latest=[by_id[book.id] for book in latest_books if book.id in by_id],
        sections=[
            BookHomeSectionOut(
                category_id=category.id,
                category_name=category.name,
                category_color=category.color,
                total=category_total,
                books=[by_id[book.id] for book in books if book.id in by_id],
            )
            for category, category_total, books in section_rows
        ],
    )


@router.get("/browse", response_model=BookPageOut)
async def browse_books(
    category: str | None = None,
    source_id: str | None = None,
    kind: str | None = Query(None, description="novel | comic"),
    offset: int = Query(0, ge=0),
    limit: int = Query(24, ge=1, le=48),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    query = select(Book)
    count_query = select(func.count()).select_from(Book)
    if category:
        query = query.join(BookCategory, BookCategory.book_id == Book.id).join(
            Category, Category.id == BookCategory.category_id
        ).where(Category.name == category)
        count_query = count_query.join(
            BookCategory, BookCategory.book_id == Book.id
        ).join(Category, Category.id == BookCategory.category_id).where(
            Category.name == category
        )
    if source_id:
        query = query.where(Book.source_id == source_id)
        count_query = count_query.where(Book.source_id == source_id)
    total = int(await db.scalar(
        _apply_kind_filter(_apply_book_visibility(count_query, user), kind)
    ) or 0)
    rows = await db.scalars(
        _apply_kind_filter(_apply_book_visibility(
            query.options(selectinload(Book.tags), selectinload(Book.categories)),
            user,
        ), kind).order_by(Book.updated_at.desc(), Book.id).offset(offset).limit(limit)
    )
    books = list(rows.unique().all())
    return BookPageOut(
        items=await _serialize_books(db, books, user),
        total=total,
        offset=offset,
        limit=limit,
    )


@router.post("/reclassify", dependencies=[Depends(require_admin)])
async def reclassify_book_kinds_endpoint(
    scan_content: bool = Query(
        True,
        description="Read stored chapters to catch galleries from text sources",
    ),
    source_id: str | None = Query(None, description="Only re-check one source"),
    force: bool = Query(
        False,
        description="Also clear the kind of books that have nothing stored",
    ),
    wait: bool = Query(False, description="Run inline instead of in the background"),
    db: AsyncSession = Depends(get_db),
):
    """Recompute novel/comic for the whole library (or one source).

    The migration backfills the obvious cases; this endpoint is the escape
    hatch for galleries whose source does not declare an image type, for
    re-checking a source after its rules changed, and for the novels that a
    stray 漫画 tag or a placeholder first chapter locked as comics.

    It reads several chapters per book, so on a large library it is minutes of
    work: it therefore runs **in the background** and the UI polls
    ``GET /books/reclassify/status``.  Pass ``?wait=true`` for the old blocking
    behaviour (scripts, smoke tests).
    """
    if not wait:
        return reclassify_progress.start(
            scan_content=scan_content, source_id=source_id, force=force
        )
    return await reclassify_progress.run_reclassify(
        db,
        scan_content=scan_content,
        source_id=source_id,
        force=force,
    )


@router.get("/reclassify/status", dependencies=[Depends(require_admin)])
async def reclassify_status():
    """Progress of the current/last re-classification (bars, counters)."""
    return reclassify_progress.read_progress()


@router.post("/reclassify/cancel", dependencies=[Depends(require_admin)])
async def reclassify_cancel():
    """Ask a running re-classification to stop after the chunk it is on."""
    return reclassify_progress.cancel()


@router.post("/batch-delete", dependencies=[Depends(require_admin)])
async def batch_delete_books(
    payload: BatchDeleteRequest,
    db: AsyncSession = Depends(get_db),
):
    if not payload.ids:
        raise HTTPException(status_code=400, detail="No book ids provided")

    books = (
        await db.scalars(select(Book).where(Book.id.in_(payload.ids)))
    ).unique().all()
    if not books:
        raise HTTPException(status_code=404, detail="No books found")

    book_ids = [book.id for book in books]
    await delete_books(db, book_ids)
    return {"deleted": len(book_ids)}


@router.post("/batch-delete-by-source", dependencies=[Depends(require_admin)])
async def batch_delete_books_by_source(
    payload: BatchDeleteBySourceRequest,
    db: AsyncSession = Depends(get_db),
):
    source_id = payload.source_id.strip()
    if not source_id:
        raise HTTPException(status_code=400, detail="Source id is required")
    source = await db.get(Source, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found")
    book_ids = list(
        await db.scalars(
            select(Book.id).where(Book.source_id == source_id)
        )
    )
    deleted = await delete_books(db, book_ids)
    return {"source_id": source_id, "deleted": deleted}


@router.post("/batch-delete-by-category", dependencies=[Depends(require_admin)])
async def batch_delete_books_by_category(
    payload: BatchDeleteByCategoryRequest,
    db: AsyncSession = Depends(get_db),
):
    category_id = payload.category_id.strip()
    if not category_id:
        raise HTTPException(status_code=400, detail="Category id is required")
    category = await db.get(Category, category_id)
    if category is None:
        raise HTTPException(status_code=404, detail="Category not found")
    book_ids = list(await db.scalars(
        select(BookCategory.book_id).where(BookCategory.category_id == category_id)
    ))
    deleted = await delete_books(db, book_ids)
    return {
        "category_id": category_id,
        "category_name": category.name,
        "deleted": deleted,
    }


@router.post("/batch-favorite")
async def batch_favorite_books(
    payload: BatchFavoriteRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not payload.ids:
        raise HTTPException(status_code=400, detail="No book ids provided")
    books = (
        await db.scalars(select(Book).where(Book.id.in_(payload.ids)))
    ).all()
    existing = set(
        await db.scalars(
            select(BookFavorite.book_id).where(
                BookFavorite.user_id == user.id,
                BookFavorite.book_id.in_(payload.ids),
            )
        )
    )
    added = 0
    for book in books:
        if not ensure_book_visible(user, book):
            continue
        if book.id in existing:
            continue
        db.add(BookFavorite(id=str(uuid4()), user_id=user.id, book_id=book.id))
        added += 1
    await db.commit()
    return {"added": added}


@router.post("/batch-unfavorite")
async def batch_unfavorite_books(
    payload: BatchFavoriteRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not payload.ids:
        raise HTTPException(status_code=400, detail="No book ids provided")
    result = await db.execute(
        delete(BookFavorite).where(
            BookFavorite.user_id == user.id,
            BookFavorite.book_id.in_(payload.ids),
        )
    )
    await db.commit()
    return {"removed": result.rowcount}


@router.post("/manual", dependencies=[Depends(require_admin)])
async def create_manual_book(
    payload: ManualBookCreate,
    db: AsyncSession = Depends(get_db),
):
    try:
        return await ManualImportService(db).import_book(
            title=payload.title,
            author=payload.author,
            description=payload.description,
            status=payload.status,
            tags=payload.tags,
            chapters=[chapter.model_dump() for chapter in payload.chapters],
            is_r18=payload.is_r18,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/manual/analyze",
    response_model=ManualAnalyzeResult,
    dependencies=[Depends(require_admin)],
)
async def analyze_manual_book(payload: ManualAnalyzeRequest):
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Text is required")
    result = analyze_book_text(text, payload.filename, is_r18=payload.is_r18)
    return ManualAnalyzeResult(
        **result,
        chapter_count=len(split_text_chapters(text)),
    )


@router.post("", response_model=BookOut, status_code=201)
async def create_book(payload: BookCreate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    book = Book(id=str(uuid4()), **payload.model_dump())
    db.add(book)
    await db.commit()
    await db.refresh(book)
    return book


@router.get("/favorites", response_model=list[FavoriteBookOut])
async def list_favorite_books(
    group_id: str | None = None,
    kind: str | None = Query(None, description="novel | comic"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # The recent reads endpoint only returns 20 books. Attach the current
    # user's position to every favorite without fetching chapters per book.
    latest = (
        select(func.max(Chapter.chapter_number))
        .where(Chapter.book_id == Book.id)
        .correlate(Book)
        .scalar_subquery()
    )
    query = (
        select(
            Book, ReadingProgress, Chapter.id, Chapter.title, Chapter.chapter_number,
            Chapter.hash, latest,
        )
        .select_from(Book)
        .join(BookFavorite, BookFavorite.book_id == Book.id)
        .outerjoin(ReadingProgress, and_(
            ReadingProgress.book_id == Book.id, ReadingProgress.user_id == user.id,
        ))
        .outerjoin(Chapter, and_(
            Chapter.id == ReadingProgress.chapter_id, Chapter.book_id == Book.id,
        ))
        .where(BookFavorite.user_id == user.id)
        .options(selectinload(Book.tags), lazyload(Book.custom_tags))
        .order_by(BookFavorite.created_at.desc(), Book.id)
    )
    if group_id:
        query = query.join(
            BookFavoriteGroup,
            BookFavoriteGroup.favorite_id == BookFavorite.id,
        ).where(BookFavoriteGroup.group_id == group_id)
    result = await db.execute(_apply_kind_filter(apply_book_visibility(query, user), kind))
    rows = result.unique().all()
    book_ids = [row[0].id for row in rows]
    custom_tags = await list_book_custom_tags_map(db, book_ids, user)
    shelf_groups = await favorite_group_ids_by_book(db, user.id, book_ids)
    favorites = []
    for book, progress, chapter_id, title, number, digest, last in rows:
        item = FavoriteBookOut.model_validate(_serialize_book(book, user, True, custom_tags, shelf_groups))
        if chapter_id:
            item.progress = FavoriteProgressOut(
                book_id=book.id, chapter_id=chapter_id, position=progress.position,
                updated_at=progress.updated_at, chapter_title=title, chapter_number=number,
                chapter_hash=digest, latest_chapter_number=last,
            )
        favorites.append(item)
    return favorites


@router.get("/{book_id}/cover")
async def get_book_cover(book_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Serve a locally stored cover image, or redirect to the remote URL."""
    book = await db.get(Book, book_id)
    if book is None:
        raise HTTPException(status_code=404, detail="Cover not found")
    cover_value = book.display_cover or book.cover
    if not cover_value:
        raise HTTPException(status_code=404, detail="Cover not found")
    if cover_value.startswith(("http://", "https://")):
        return RedirectResponse(cover_value)
    cover_path = Path(settings.STORAGE_PATH).parent / cover_value
    if not cover_path.is_file():
        raise HTTPException(status_code=404, detail="Cover not found")
    # A re-sync overwrites the cover file, so keep the max-age short and let
    # the etag/304 do the work after that.
    return cached_file_response(request, cover_path, max_age=300)


@router.put("/{book_id}/cover")
async def set_book_cover(
    book_id: str,
    payload: SetBookCoverRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Choose a cover from another source book or a direct cover URL."""
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")

    if payload.cover is not None:
        cover = str(payload.cover).strip()
        book.display_cover = cover or None
    elif payload.source_book_id:
        source_book = await db.get(Book, payload.source_book_id)
        if source_book is None or not ensure_book_visible(user, source_book):
            raise HTTPException(status_code=404, detail="Source book not found")
        source_cover = source_book.display_cover or source_book.cover
        if not source_cover:
            raise HTTPException(status_code=400, detail="Source book has no cover")
        if source_cover.startswith(("http://", "https://", "data:")):
            book.display_cover = source_cover
        else:
            source_path = Path(settings.STORAGE_PATH).parent / source_cover
            if not source_path.is_file():
                raise HTTPException(status_code=400, detail="Source cover file not found")
            book.display_cover = BookStorage().save_display_cover(
                book.id,
                source_path.read_bytes(),
            )
    else:
        # Empty payload resets to the source cover.
        book.display_cover = None

    await db.commit()
    return {
        "book_id": book.id,
        "cover": _book_cover_value(book),
        "display_cover": book.display_cover,
    }


@router.post("/{book_id}/publish", response_model=BookOut)
async def publish_book(
    book_id: str,
    payload: PublishBookRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    if user.role not in ("admin", "super_admin") and book.owner_id != user.id:
        raise HTTPException(status_code=403, detail="Cannot publish this book")
    if book.is_r18:
        raise HTTPException(status_code=400, detail="R18 books cannot be published as all-ages")
    if not payload.confirm_all_ages:
        raise HTTPException(status_code=400, detail="All-ages confirmation is required")

    from app.repositories.tag import TagRepository

    book.is_public = True
    book.all_ages_confirmed = True
    tag = await TagRepository(db).get_or_create("all-ages")
    existing_tag = await db.scalar(
        select(BookTag).where(
            BookTag.book_id == book.id,
            BookTag.tag_id == tag.id,
        )
    )
    if existing_tag is None:
        db.add(BookTag(book_id=book.id, tag_id=tag.id))
    await db.commit()
    book = await db.scalar(
        select(Book)
        .options(selectinload(Book.tags), selectinload(Book.categories))
        .where(Book.id == book.id)
    )
    if book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    search_service.update_book_tags(book.id, list(book.tag_names))
    favorite = await db.scalar(
        select(BookFavorite).where(
            BookFavorite.user_id == user.id,
            BookFavorite.book_id == book.id,
        )
    )
    return _serialize_book(book, user, favorite is not None)


@router.delete("/{book_id}/publish", response_model=BookOut)
async def unpublish_book(
    book_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    if user.role not in ("admin", "super_admin") and book.owner_id != user.id:
        raise HTTPException(status_code=403, detail="Cannot unpublish this book")

    from app.repositories.tag import TagRepository

    book.is_public = False
    book.all_ages_confirmed = False
    tag = await TagRepository(db).get_or_create("all-ages")
    await db.execute(
        delete(BookTag).where(
            BookTag.book_id == book.id,
            BookTag.tag_id == tag.id,
        )
    )
    await db.commit()
    book = await db.scalar(
        select(Book)
        .options(selectinload(Book.tags), selectinload(Book.categories))
        .where(Book.id == book.id)
    )
    if book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    search_service.update_book_tags(book.id, list(book.tag_names))
    favorite = await db.scalar(
        select(BookFavorite).where(
            BookFavorite.user_id == user.id,
            BookFavorite.book_id == book.id,
        )
    )
    return _serialize_book(book, user, favorite is not None)


@router.post("/{book_id}/to-r18", response_model=BookOut)
async def convert_book_to_r18(
    book_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Mark an all-ages book as R18, unpublishing it in the process."""
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    if user.role not in ("admin", "super_admin") and book.owner_id != user.id:
        raise HTTPException(status_code=403, detail="Cannot modify this book")

    from app.repositories.tag import TagRepository

    book.is_r18 = True
    book.is_public = False
    book.all_ages_confirmed = False
    tag_repo = TagRepository(db)
    all_ages_tag = await tag_repo.get_or_create("all-ages")
    await db.execute(
        delete(BookTag).where(
            BookTag.book_id == book.id,
            BookTag.tag_id == all_ages_tag.id,
        )
    )
    r18_tag = await tag_repo.get_or_create("r18")
    existing_r18 = await db.scalar(
        select(BookTag).where(
            BookTag.book_id == book.id,
            BookTag.tag_id == r18_tag.id,
        )
    )
    if existing_r18 is None:
        db.add(BookTag(book_id=book.id, tag_id=r18_tag.id))
    await db.commit()

    book = await db.scalar(
        select(Book)
        .options(selectinload(Book.tags), selectinload(Book.categories))
        .where(Book.id == book.id)
    )
    if book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    search_service.index_book({
        "id": book.id,
        "title": book.title,
        "author": book.author_name or "",
        "description": book.description or "",
        "status": book.status or "",
        "source_id": book.source_id or "",
        "author_id": book.author_id or "",
        "is_r18": book.is_r18,
        "owner_id": book.owner_id or None,
        "is_public": bool(book.is_public),
        "tags": list(book.tag_names),
        "category_names": list(book.category_names),
        "kind": normalize_kind(getattr(book, "kind", None)),
    })
    favorite = await db.scalar(
        select(BookFavorite).where(
            BookFavorite.user_id == user.id,
            BookFavorite.book_id == book.id,
        )
    )
    return _serialize_book(book, user, favorite is not None)


@router.delete("/{book_id}/tags", status_code=204, dependencies=[Depends(require_admin)])
async def remove_book_tag(
    book_id: str,
    tag_name: str = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """Remove one source tag from a book without touching other books' tags."""
    book = await db.get(Book, book_id)
    if book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    tag = await db.scalar(select(Tag).where(Tag.name == tag_name))
    if tag is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    book_tag = await db.scalar(
        select(BookTag).where(
            BookTag.book_id == book_id,
            BookTag.tag_id == tag.id,
        )
    )
    if book_tag is None:
        raise HTTPException(status_code=404, detail="Tag not found on book")

    await db.delete(book_tag)
    remaining = await db.scalar(
        select(func.count()).select_from(BookTag).where(BookTag.tag_id == tag.id)
    )
    if not remaining:
        await db.delete(tag)
    await db.commit()

    remaining_names = [
        name
        for (name,) in (
            await db.execute(
                select(Tag.name)
                .join(BookTag, BookTag.tag_id == Tag.id)
                .where(BookTag.book_id == book_id)
            )
        ).all()
    ]
    search_service.update_book_tags(book_id, remaining_names)


@router.post("/{book_id}/favorite")
async def favorite_book(
    book_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    existing = await db.scalar(
        select(BookFavorite).where(
            BookFavorite.user_id == user.id,
            BookFavorite.book_id == book_id,
        )
    )
    if existing is None:
        db.add(BookFavorite(id=str(uuid4()), user_id=user.id, book_id=book_id))
        await db.commit()
    return {"favorited": True}


@router.delete("/{book_id}/favorite")
async def unfavorite_book(
    book_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    await db.execute(
        delete(BookFavorite).where(
            BookFavorite.user_id == user.id,
            BookFavorite.book_id == book_id,
        )
    )
    await db.commit()
    return {"favorited": False}


@router.get("/{book_id}", response_model=BookOut)
async def get_book(book_id: str, user: User = Depends(get_current_user_or_token), db: AsyncSession = Depends(get_db)):
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    favorite = await db.scalar(
        select(BookFavorite).where(
            BookFavorite.user_id == user.id,
            BookFavorite.book_id == book_id,
        )
    )
    book.is_favorite = favorite is not None
    custom_tags = await list_book_custom_tags_map(db, [book.id], user)
    shelf_groups = await favorite_group_ids_by_book(db, user.id, [book.id])
    return _serialize_book(book, user, book.is_favorite, custom_tags, shelf_groups)


@router.patch("/{book_id}/kind", response_model=BookOut)
async def set_book_kind(
    book_id: str,
    payload: SetBookKindRequest,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")

    kind = payload.kind
    if kind is None:
        source = await db.get(Source, book.source_id) if book.source_id else None
        kind = await classify_stored_book(
            db, BookStorage(), book_id, source=source, labels=[*book.tag_names, *book.category_names],
        )
    await db.refresh(book, attribute_names=["kind", "kind_override"], with_for_update=True)
    book.kind_override = payload.kind
    book.kind = kind
    await db.commit()
    await db.refresh(book, attribute_names=["updated_at"])
    await refresh_search_kinds([book_id])
    return await get_book(book_id, user, db)


@router.get("/{book_id}/sources", response_model=BookSourceAlternatesOut)
async def list_book_sources(
    book_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List other library books with the same title and reading format."""
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")

    normalized = _normalize_book_title(book.title)
    kind = normalize_kind(getattr(book, "kind", None))
    query = select(Book).options(selectinload(Book.author)).where(
        Book.id != book_id,
        # Narrow in the database: normalising titles in Python meant loading
        # every book in the library (eager tags/categories included) and this
        # call took 10s on a 24k-book library.  The Python comparison below
        # stays as the authority -- it can only ever drop a row, never invent
        # one -- but the database is what keeps this fast.
        normalized_title_sql(Book.title) == normalized,
    )
    if user.role not in ("admin", "super_admin"):
        query = query.where(or_(
            Book.owner_id.is_(None),
            Book.owner_id == user.id,
            Book.is_public == True,
        ))
    conditions = []
    if can_view_all_ages(user):
        conditions.append(Book.is_r18 == False)
    if can_view_r18(user):
        conditions.append(Book.is_r18 == True)
    query = query.where(or_(*conditions)) if conditions else query.where(Book.id == "__none__")

    candidates = [
        b
        for b in (await db.scalars(query)).unique().all()
        if _normalize_book_title(b.title) == normalized
        and normalize_kind(getattr(b, "kind", None)) == kind
    ]
    candidates.append(book)

    if not candidates:
        return BookSourceAlternatesOut(book_id=book_id, sources=[])

    chapter_counts = dict(
        (
            await db.execute(
                select(Chapter.book_id, func.count(Chapter.id))
                .where(Chapter.book_id.in_([b.id for b in candidates]))
                .group_by(Chapter.book_id)
            )
        ).all()
    )

    source_ids = {b.source_id for b in candidates if b.source_id}
    source_names: dict[str, str] = {}
    if source_ids:
        source_rows = await db.execute(
            select(Source.id, Source.name).where(Source.id.in_(source_ids))
        )
        source_names = dict(source_rows.all())

    sources = [
        BookSourceAlternate(
            id=b.id,
            source_id=b.source_id,
            source_name=source_names.get(b.source_id),
            source_book_id=b.source_book_id,
            title=b.title,
            author_name=b.author_name,
            cover=_book_cover_value(b),
            status=b.status,
            chapter_count=chapter_counts.get(b.id, 0),
            updated_at=b.updated_at,
            is_current=b.id == book.id,
        )
        for b in candidates
    ]
    sources.sort(
        key=lambda s: (
            not s.is_current,
            s.author_name != book.author_name,
            s.source_name or "",
        )
    )
    return BookSourceAlternatesOut(book_id=book_id, sources=sources)


@router.delete("/{book_id}", status_code=204, dependencies=[Depends(require_admin)])
async def delete_book(book_id: str, db: AsyncSession = Depends(get_db)):
    book = await db.get(Book, book_id)
    if book is None:
        raise HTTPException(status_code=404, detail="Book not found")
    await delete_books(db, [book.id])
@router.get("/{book_id}/epub")
async def download_epub(book_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    try:
        epub_bytes = await EpubService(db).generate(book_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    safe_name = book.title.replace("/", "_").replace("\\", "_")[:60]
    return Response(
        content=epub_bytes,
        media_type="application/epub+zip",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}.epub"'},
    )
@router.post("/{book_id}/sync", dependencies=[Depends(require_admin)])
async def resync_book(
    book_id: str,
    refetch_content: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """Re-sync one book.

    With ``refetch_content=true`` each chapter in the current TOC is fetched
    again. A successful refresh updates the existing chapter in place so its
    bookmarks and reading progress continue to work.
    """
    try:
        return await SyncService(db).resync_book(
            book_id,
            refetch_content=refetch_content,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


