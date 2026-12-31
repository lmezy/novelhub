"""Keep global book ratings, reserved tags and search documents consistent."""

import asyncio

from loguru import logger
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Book, BookTag, Tag
from app.repositories.tag import TagRepository
from app.services.book_title import normalize_title
from app.services.search import search_service
from app.services.search_index import book_index_document


async def locked_global_ratings(db: AsyncSession, ids: list[str], title: str) -> dict[str, bool]:
    """Workers and reviewers lock the same books in the same order."""
    rows = await db.execute(
        select(Book.id, Book.title, Book.is_r18).where(
            Book.id.in_(ids), Book.owner_id.is_(None), Book.hidden.is_(False),
            Book.source_id.is_not(None),
        ).order_by(Book.id).with_for_update()
    )
    key = normalize_title(title)
    return {book_id: rating for book_id, name, rating in rows.all() if normalize_title(name) == key}


async def set_rating_tags(db: AsyncSession, ids: list[str], is_r18: bool) -> None:
    """Keep exactly one classification tag, preserving genres and custom tags."""
    if not ids:
        return
    tags = TagRepository(db)
    label, opposite = ("r18", "all-ages") if is_r18 else ("all-ages", "r18")
    tag = await tags.get_or_create(label)
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        await db.execute(
            delete(BookTag).where(
                BookTag.book_id.in_(batch),
                BookTag.tag_id.in_(select(Tag.id).where(Tag.name == opposite)),
            )
        )
        await tags.link_books([(key, tag.id) for key in batch])


async def apply_global_ratings(db: AsyncSession, ratings: dict[str, bool]) -> set[str]:
    """Apply review decisions in the same transaction as the reserved tags."""
    affected = set()
    for value in (False, True):
        ids = [key for key, rating in ratings.items() if rating == value]
        if not ids:
            continue
        rows = await db.scalars(
            update(Book).where(Book.id.in_(ids), Book.owner_id.is_(None))
            .values(is_r18=value).returning(Book.id)
        )
        book_ids = sorted(rows.all())
        affected.update(book_ids)
        await set_rating_tags(db, book_ids, value)
    return affected


async def refresh_rating_index(db: AsyncSession, book_ids: set[str]) -> None:
    """Publish the committed rating to both indexes, including existing chapters."""
    if not book_ids:
        return
    books = await db.scalars(
        select(Book).options(selectinload(Book.tags))
        .where(Book.id.in_(book_ids), Book.hidden.is_(False), Book.owner_id.is_(None))
        .execution_options(populate_existing=True)
    )
    for book in books:
        doc = book_index_document(book)
        try:
            await asyncio.to_thread(search_service.index_book, doc)
            await asyncio.to_thread(
                search_service.reconcile_chapter_labels, book.id, doc["tags"], doc["category_names"],
                book_author=doc["author"], book_title=doc["title"], is_r18=doc["is_r18"],
                source_id=doc["source_id"], owner_id=doc["owner_id"], is_public=doc["is_public"],
            )
        except Exception as exc:
            logger.warning("Could not refresh indexed rating for book {}: {}", book.id, exc)
