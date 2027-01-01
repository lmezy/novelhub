from sqlalchemy import select

from app.models.source import Source
from app.repositories.base import BaseRepository


class SourceRepository(BaseRepository[Source]):
    model = Source

    async def list_enabled(self) -> list[Source]:
        result = await self.db.scalars(
            select(Source).where(Source.enabled == True).order_by(Source.name.asc())
        )
        return list(result)
