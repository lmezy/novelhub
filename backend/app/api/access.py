"""Resource lookups after route-specific authentication."""

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Book, Source, User
from app.services.visibility import ensure_book_visible


async def require_visible_book(
    db: AsyncSession, user: User, book_id: str, *, detail: str = "Book not found",
) -> Book:
    """Use the same 404 for missing books and books outside the reader's scope."""
    book = await db.get(Book, book_id)
    if not ensure_book_visible(user, book):
        raise HTTPException(status_code=404, detail=detail)
    return book


def can_manage_source(user: User, source: Source) -> bool:
    """Only admins and the source owner can edit its credentials or trigger a sync."""
    return user.role in ("admin", "super_admin") or (
        source.owner_id is not None and source.owner_id == user.id
    )


async def require_manageable_source(
    db: AsyncSession, user: User, source_id: str, *, detail: str = "Source not found",
) -> Source:
    source = await db.get(Source, source_id)
    if source is None or not can_manage_source(user, source):
        raise HTTPException(status_code=404, detail=detail)
    return source
