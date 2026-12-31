"""Book metadata DB helpers for the sync service (mixin).

Split out of ``sync.py``: title/author/tag/category lookups and the global
R18-conflict bookkeeping that ``SyncService`` uses while syncing.
"""

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import MissingGreenlet
from sqlalchemy.orm import lazyload, load_only

from loguru import logger

from app.models import (
    Author,
    Book,
    BookCategory,
    BookCustomTag,
    BookTag,
    Category,
    CustomTag,
    Source,
    SourceChange,
    Tag,
    User,
)
from app.services.book_rating import apply_global_ratings, locked_global_ratings, refresh_rating_index
from app.services.book_title import normalize_title, normalized_title_sql


class SyncBookMetaMixin:
    async def _find_same_title_books(self, book: Book) -> list[Book]:
        """Compare in SQL without loading chapters, authors or tag relationships."""
        normalized = normalize_title(book.title)
        if not normalized:
            return []
        rows = await self.db.scalars(
            select(Book)
            .options(lazyload("*"), load_only(Book.id, Book.title, Book.is_r18))
            .where(
                Book.id != book.id, Book.source_id.is_not(None),
                Book.owner_id.is_(None), Book.hidden.is_(False),
                normalized_title_sql(Book.title) == normalized,
            )
        )
        return [b for b in rows.all() if normalize_title(b.title) == normalized]

    async def _book_column(self, book_id: str, column):
        """Read one ``books`` column without touching an ORM instance."""
        return await self.db.scalar(
            select(column).where(Book.id == book_id)
        )

    async def _handle_global_r18_conflicts(self, book: Book, source: Source) -> None:
        """Resolve a cross-source rating before publishing this book's metadata."""
        peers = await self._find_same_title_books(book)
        if not any(peer.is_r18 != book.is_r18 for peer in peers):
            return

        # Re-read the group under ordered row locks. Concurrent source workers
        # must agree on the initial ratings and create only one review.
        ids = [book.id, *(peer.id for peer in peers)]
        title_key = normalize_title(book.title)
        original = await locked_global_ratings(self.db, ids, book.title)
        if book.id not in original or len(set(original.values())) < 2:
            if book.id in original:
                book.is_r18 = original[book.id]
            await self.db.commit()
            return

        reviews = await self.db.scalars(
            select(SourceChange).options(lazyload(SourceChange.user))
            .where(
                SourceChange.action == "confirm_r18",
                normalized_title_sql(SourceChange.source_data["title"].as_string()) == title_key,
            ).order_by(SourceChange.created_at.desc())
        )
        for review in reviews.all():
            data = review.source_data or {}
            previous_ids = set(data.get("book_ids") or [])
            if review.status == "pending" and previous_ids.intersection(original):
                # Never replace the original ratings with the temporary restriction.
                before = {**original, **(data.get("original_r18") or {})}
                review.source_data = {
                    **data, "book_ids": sorted(previous_ids.union(original)), "original_r18": before,
                }
                break
            if previous_ids == original.keys():
                if review.status == "approved":
                    break
                if review.status == "rejected" and data.get("original_r18") == original:
                    await self.db.commit()
                    return
        else:
            submitter_id = source.submitter_id or await self.db.scalar(
                select(User.id).where(User.role.in_(("admin", "super_admin"))).order_by(User.id).limit(1)
            )
            if submitter_id:
                self.db.add(SourceChange(
                    id=str(uuid4()), user_id=submitter_id, action="confirm_r18", source_id=source.id,
                    source_data={
                        "kind": "book_r18_conflict", "title": book.title,
                        "book_ids": list(original), "original_r18": original,
                    },
                    status="pending",
                ))
            else:
                logger.warning("No submitter or administrator for rating conflict on book {}", book.id)

        affected = await apply_global_ratings(self.db, dict.fromkeys(original, True))
        await self.db.commit()
        # The caller is about to publish this book and its new chapters.
        await refresh_rating_index(self.db, affected - {book.id})

    async def _book_tag_names(self, book_id: str) -> list[str]:
        """Load tag names without triggering a sync lazy-load on ORM objects."""
        rows = await self.db.execute(
            select(Tag.name)
            .join(BookTag, BookTag.tag_id == Tag.id)
            .where(BookTag.book_id == book_id)
        )
        result = rows.all()
        if callable(getattr(result, "__await__", None)):
            # ``AsyncMock``-based tests stub ``execute`` with a coroutine for
            # ``all()``; real sessions return the list directly.
            result = await result
        return [name for (name,) in result]

    async def _book_category_names(self, book_id: str) -> list[str]:
        """Load category names without touching ORM relationships."""
        book_is_r18 = await self._book_column(book_id, Book.is_r18)
        query = (
            select(Category.name)
            .join(BookCategory, BookCategory.category_id == Category.id)
            .where(BookCategory.book_id == book_id)
        )
        if not book_is_r18:
            query = query.where(Category.is_r18.is_(False))
        rows = await self.db.execute(query)
        result = rows.all()
        if callable(getattr(result, "__await__", None)):
            result = await result
        return [name for (name,) in result]

    async def _book_author_name(self, author_id: str | None) -> str:
        """Load an author name without touching ``Book.author``."""
        if not author_id:
            return "Unknown"
        try:
            name = await self.db.scalar(
                select(Author.name).where(Author.id == author_id)
            )
        except MissingGreenlet:
            # The session was rolled back concurrently; the id is still valid,
            # but this read cannot proceed on the expired session.
            return "Unknown"
        return str(name or "").strip() or "Unknown"

    @staticmethod
    async def _book_custom_tag_names(db, book_id: str) -> list[str]:
        """Load user custom tag names without touching ORM relationships.

        ``Book.custom_tags`` is ``lazy="selectin"`` and is not loaded on every
        path that reaches here (resync, existing-book lookups without the
        loader option).  Reading it synchronously raised ``MissingGreenlet``
        once a ``rollback()`` expired the instance, so query the names
        explicitly like ``_book_tag_names`` does.
        """
        rows = await db.execute(
            select(CustomTag.name)
            .join(
                BookCustomTag,
                BookCustomTag.custom_tag_id == CustomTag.id,
            )
            .where(BookCustomTag.book_id == book_id)
        )
        result = rows.all()
        if callable(getattr(result, "__await__", None)):
            result = await result
        return [name for (name,) in result]

