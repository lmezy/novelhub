from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import lazyload, load_only

from app.api.routes.books import _book_cover_value
from app.core.database import get_db
from app.models import Author, Book, Chapter, ReadingProgress, User
from app.services.auth import get_current_user
from app.services.visibility import apply_book_visibility, ensure_book_visible
from app.schemas.progress import ReadingProgressOut, ReadingProgressUpsert, RecentReadOut


router = APIRouter(prefix="/progress", tags=["progress"])


@router.put("", response_model=ReadingProgressOut)
async def upsert_progress(payload: ReadingProgressUpsert, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    book = await db.get(Book, payload.book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    # Always scope progress to the authenticated user; ignore any client-supplied user_id.
    progress = await db.scalar(
        select(ReadingProgress).where(
            ReadingProgress.user_id == user.id,
            ReadingProgress.book_id == payload.book_id,
        )
    )
    if progress is None:
        progress = ReadingProgress(
            id=str(uuid4()),
            user_id=user.id,
            book_id=payload.book_id,
            chapter_id=payload.chapter_id,
            position=max(0, min(100, int(payload.position))),
        )
        db.add(progress)
    else:
        progress.chapter_id = payload.chapter_id
        progress.position = max(0, min(100, int(payload.position)))
    await db.commit()
    await db.refresh(progress)
    return progress


@router.get("/{book_id}", response_model=ReadingProgressOut | None)
async def get_progress(
    book_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the authenticated user's reading progress for a single book."""
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail="Book not found")
    return await db.scalar(
        select(ReadingProgress).where(
            ReadingProgress.user_id == user.id,
            ReadingProgress.book_id == book_id,
        )
    )


@router.get("", response_model=list[RecentReadOut])
async def list_progress(
    user_id: str = Query(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if user.role not in ("admin", "super_admin") and user_id != user.id:
        return []
    # Use the (book_id, chapter_number) index for just the recent books.
    latest = (
        select(func.max(Chapter.chapter_number))
        .where(Chapter.book_id == Book.id)
        .correlate(Book)
        .scalar_subquery()
    )
    query = (
        select(
            ReadingProgress, Book, Author.name, Chapter.id, Chapter.title,
            Chapter.chapter_number, Chapter.hash, latest,
        )
        .select_from(ReadingProgress)
        .options(lazyload("*"), load_only(Book.id, Book.title, Book.cover, Book.display_cover))
        .join(Book, Book.id == ReadingProgress.book_id)
        .outerjoin(Author, Author.id == Book.author_id)
        .outerjoin(Chapter, and_(
            Chapter.id == ReadingProgress.chapter_id, Chapter.book_id == Book.id,
        ))
        .where(ReadingProgress.user_id == user_id)
        .order_by(ReadingProgress.updated_at.desc())
        .limit(20)
    )
    rows = await db.execute(apply_book_visibility(query, user))
    return [
        RecentReadOut(
            **ReadingProgressOut.model_validate(progress).model_dump(exclude={"chapter_id"}),
            chapter_id=chapter_id,
            book_title=book.title, author_name=author, cover=_book_cover_value(book),
            chapter_title=title, chapter_number=number, chapter_hash=digest, latest_chapter_number=last,
        )
        for progress, book, author, chapter_id, title, number, digest, last in rows
    ]
