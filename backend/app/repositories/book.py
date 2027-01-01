from sqlalchemy import select

from app.models.book import Book
from app.repositories.base import BaseRepository


class BookRepository(BaseRepository[Book]):
    model = Book

    async def get_by_source(self, source_id: str, source_book_id: str) -> Book | None:
        return await self._find_one(Book.source_id == source_id, Book.source_book_id == source_book_id)

    async def list_recent(self, *, offset: int = 0, limit: int = 20) -> list[Book]:
        return (
            await self.db.scalars(
                select(Book)
                .order_by(Book.updated_at.desc())
                .offset(offset)
                .limit(limit)
            )
        ).unique().all()
