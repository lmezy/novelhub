from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import get_db
from app.main import app
from app.services.auth import get_current_user


@pytest.mark.asyncio
async def test_source_search_api_returns_in_library_status():
    source = SimpleNamespace(
        id="yuedu_test",
        name="Test Source",
        enabled=True,
        plugin_name="yuedu",
        config={},
        is_r18=False,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=source)
    db.execute = AsyncMock(return_value=[])

    fake_plugin = SimpleNamespace(
        search_books=AsyncMock(return_value=[
            {
                "name": "Book One",
                "author": "Author",
                "bookUrl": "https://example.com/novel/1.html",
                "lastChapter": "Chapter 1",
            }
        ])
    )

    async def fake_user():
        return SimpleNamespace(id="user-1", role="super_admin")

    app.dependency_overrides[get_current_user] = fake_user
    app.dependency_overrides[get_db] = lambda: db

    try:
        with patch(
            "app.api.routes.sources.get_plugin",
            return_value=fake_plugin,
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get(
                    "/api/sources/yuedu_test/search",
                    params={"q": "test", "page": 1},
                )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    assert body["results"][0]["name"] == "Book One"
    assert body["results"][0]["in_library"] is False
    assert body["results"][0]["source_id"] == "yuedu_test"


@pytest.mark.asyncio
async def test_search_and_retry_open_only_visible_books(session_factory):
    from app.api.routes.sources import search_remote_books
    from app.models import Book, Source
    from app.services.search_fanout import fanout_search

    user = SimpleNamespace(id="u", role="user")
    async with session_factory() as db:
        db.add(Source(id="s", name="书源", plugin_name="yuedu", config={}))
        db.add_all([
            Book(id="mine", source_id="s", title="归途", source_book_id="1.html", owner_id="u"),
            Book(id="other", source_id="s", title="归途", source_book_id="2.html", owner_id="v"),
            Book(id="hidden", source_id="s", title="归途", source_book_id="3.html", hidden=True),
            Book(id="filtered", source_id="s", title="归途", source_book_id="4.html", is_r18=True),
        ])
        await db.commit()
        items = [
            {"name": "归途", "bookUrl": f"https://example.com/{n}.html" + ',{"method":"POST"}'}
            for n in range(1, 5)
        ]
        plugin = SimpleNamespace(search_books=AsyncMock(return_value=items))
        with patch("app.api.routes.sources.get_plugin", return_value=plugin), \
             patch("app.services.search_fanout.get_plugin", return_value=plugin):
            single = await search_remote_books("s", "归途", user=user, db=db)
            combined = await fanout_search(db, user, "归途")
        expected = ["mine", None, None, None]
        assert [book.book_id for book in single.results] == expected
        assert [book["book_id"] for book in combined["results"][0]["results"]] == expected
        assert single.results[0].url == items[0]["bookUrl"]
