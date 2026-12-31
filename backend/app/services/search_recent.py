"""Fill the gap between a committed book and its asynchronous search task."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, func, literal, or_, select
from sqlalchemy.orm import lazyload

from app.models import Author, Book
from app.services.search_index import book_index_document
from app.services.visibility import apply_book_visibility

if TYPE_CHECKING:
    from app.services.search import SearchService


@dataclass
class BookRanking:
    """An unsliced engine ranking. Only the API has the reader's DB session."""

    rows: list[tuple[int, str, str]]
    condition: dict
    queue: tuple[int | None, datetime | None]

    def _merge(self, search: "SearchService", candidates) -> list[tuple[int, str, str]]:
        # Never mutate the shared page cache. Keep engine scores for matches
        # that have already made it through the queue.
        existing = {row[1] for row in self.rows}
        additions = []
        removed = set()
        term = self.condition["value"]
        for book_id, text in candidates:
            text = text or ""
            tie = 1.0 if text.lower() == term.lower() else 0.0
            score = search._condition_score(term, text, self.condition["mode"], tie)
            if book_id in existing:
                if not score:
                    removed.add(book_id)
            elif score:
                additions.append((score, book_id, ""))
        rows = [row for row in self.rows if row[1] not in removed] if removed else self.rows
        if not additions:
            return rows
        return sorted(rows + additions, key=lambda row: (-row[0], row[1]))

    async def page(self, db, user, search: "SearchService", *, kind, source_id, offset, limit) -> dict:
        def scoped(query):
            if kind:
                query = query.where(Book.kind == kind)
            if source_id:
                query = query.where(Book.source_id == source_id)
            return apply_book_visibility(query, user)

        # Include work still being batched by the crawler and books committed
        # during the lifetime of an otherwise valid cached engine ranking.
        field = self.condition["field"]
        column = Author.name if field == "author" else Book.title
        query = select(Book.id, column)
        pending, oldest = self.queue
        # If the probe failed, check all matching books instead of guessing
        # how many days the queue spans.
        if pending == 0 or oldest is not None:
            now = datetime.now(timezone.utc)
            since = min(oldest or now, now) - timedelta(seconds=search.PAGE_CACHE_TTL_SECONDS + 60)
            # PostgreSQL compares timestamptz to the local Book.updated_at
            # using the DB session's zone. SQLite's CURRENT_TIMESTAMP is UTC.
            query = query.where(Book.updated_at >= literal(since, type_=DateTime(timezone=True)))
        if field == "author":
            query = query.outerjoin(Author, Author.id == Book.author_id)
        # Include recent edits to existing hits even if a rename removed the
        # keyword. For broad queries scan the time range without a huge IN list.
        term = self.condition["value"].lower()
        if len(self.rows) <= 500:
            fragment = term if self.condition["mode"] == "exact" else term[0]
            matches = func.lower(column).contains(fragment, autoescape=True)
            if self.rows:
                matches = or_(matches, Book.id.in_([row[1] for row in self.rows]))
            query = query.where(matches)
        candidates = (await db.execute(scoped(query))).all()
        ranked = await asyncio.to_thread(self._merge, search, candidates) if candidates else self.rows
        ids = [row[1] for row in ranked[offset:offset + limit]]
        hits = []
        if ids:
            # Hydrate only the requested page, including books Meilisearch
            # cannot return yet. The route applies its normal tag/cover checks.
            books = await db.scalars(scoped(
                select(Book).options(lazyload(Book.tags), lazyload(Book.custom_tags)).where(Book.id.in_(ids)),
            ))
            by_id = {book.id: book_index_document(book, include_tags=False) for book in books}
            hits = [
                search._serialize_engine_hit(by_id[key], field, "books")
                for key in ids if key in by_id
            ]
        return {"hits": hits, "total": len(ranked), "offset": offset, "limit": limit}
