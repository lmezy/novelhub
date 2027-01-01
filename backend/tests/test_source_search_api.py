from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import get_db
from app.main import app
from app.services.auth import get_current_user
from app.services.search_fanout import search_sync_fields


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
                "kind": "悬疑,冒险",
                "coverUrl": 'https://cdn.test/1.jpg,{"headers":{"Referer":"https://example.com/"}}',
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
                row = resp.json()["results"][0]
                assert row["cover_url"] == "https://cdn.test/1.jpg"
                assert "Referer" not in resp.text
                hint = row["sync_hint"]
                assert hint
                with patch("app.api.routes.sync.SyncService.sync_book", AsyncMock(return_value={
                    "book_id": "one", "created_chapters": 1, "skipped_chapters": 0,
                })) as sync:
                    fields = dict(source_id=source.id, url=row["url"], sync_hint=hint)
                    assert (await client.post("/api/sync/book", json=fields)).status_code == 200
                    sync.assert_awaited_once_with(
                        source.id, row["url"], discovery_author="Author", discovery_tags=["悬疑,冒险"],
                        discovery_cover_url=fake_plugin.search_books.return_value[0]["coverUrl"],
                    )
                    fields["sync_hint"] = "wrong" + hint
                    assert (await client.post("/api/sync/book", json=fields)).status_code == 200
                    sync.assert_awaited_with(source.id, row["url"])
                assert not search_sync_fields(hint, "other", source.id, row["url"])
                assert not search_sync_fields(hint, "user-1", "other", row["url"])
                assert not search_sync_fields(hint, "user-1", source.id, row["url"] + "2")
                with patch("cryptography.fernet.time.time", return_value=9999999999):
                    assert not search_sync_fields(hint, "user-1", source.id, row["url"])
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
        items[0].update(author="江南", kind="悬疑", coverUrl="https://example.com/img/1.jpg")
        plugin = SimpleNamespace(search_books=AsyncMock(return_value=items))
        with patch("app.api.routes.sources.get_plugin", return_value=plugin), \
             patch("app.services.search_fanout.get_plugin", return_value=plugin):
            single = await search_remote_books("s", "归途", user=user, db=db)
            combined = await fanout_search(db, user, "归途")
        expected = ["mine", None, None, None]
        assert [book.book_id for book in single.results] == expected
        assert [book["book_id"] for book in combined["results"][0]["results"]] == expected
        assert single.results[0].url == items[0]["bookUrl"]
        streamed = combined["results"][0]["results"][0]
        for hint in (streamed["sync_hint"], single.results[0].sync_hint):
            assert search_sync_fields(hint, "u", "s", items[0]["bookUrl"]) == {
                "discovery_author": "江南", "discovery_tags": ["悬疑"],
                "discovery_cover_url": items[0]["coverUrl"],
            }
