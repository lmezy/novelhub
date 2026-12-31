from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import naive_now
from app.models.cookie import Cookie
from app.repositories.base import BaseRepository


class CookieRepository(BaseRepository[Cookie]):
    model = Cookie

    def __init__(self, db: AsyncSession):
        super().__init__(db)

    async def get_by_source(self, source: str) -> Cookie | None:
        return await self.db.scalar(
            select(Cookie).where(Cookie.source == source)
        )

    async def save_login(self, source: str, encrypted: str) -> None:
        """Replace a login without reviving an old expiry or dropping a future one."""
        cookie = await self.get_by_source(source)
        if cookie is None:
            self.db.add(Cookie(id=str(uuid4()), source=source, cookie_data=encrypted))
        else:
            cookie.cookie_data = encrypted
            if cookie.expired_at and cookie.expired_at <= naive_now():
                cookie.expired_at = None

    async def list_active(self) -> list[Cookie]:
        # ``cookies.expired_at`` is a naive ``DateTime`` holding *local* wall
        # clock time, so the bound parameter has to be naive local too.
        now = naive_now()
        result = await self.db.scalars(
            select(Cookie).where(
                Cookie.expired_at.is_(None) | (Cookie.expired_at > now)
            )
        )
        return list(result)
