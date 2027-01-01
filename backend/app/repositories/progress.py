from app.models.reading_progress import ReadingProgress
from app.repositories.base import BaseRepository


class ReadingProgressRepository(BaseRepository[ReadingProgress]):
    model = ReadingProgress

    async def get_by_user_book(self, user_id: str, book_id: str) -> ReadingProgress | None:
        return await self._find_one(ReadingProgress.user_id == user_id, ReadingProgress.book_id == book_id)
