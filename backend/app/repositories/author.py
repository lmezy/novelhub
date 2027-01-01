from app.models.author import Author
from app.repositories.base import BaseRepository


class AuthorRepository(BaseRepository[Author]):
    model = Author

    async def get_by_name(self, name: str) -> Author | None:
        return await self._find_one(Author.name == name)
