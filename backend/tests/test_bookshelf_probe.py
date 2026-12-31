"""Source login checks use saved credentials without treating outages as logouts."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.database import get_db
from app.core.transient import UpstreamBackoff
from app.crawler import registry
from app.crawler.base import BookshelfLoginRequired, BookshelfUnavailable
from app.crawler.plugins.yuedu import YueduPlugin
from app.main import app
from app.models import Cookie, Source, User
from app.services import cookie_health
from app.services.auth import get_current_user
from app.services.cookie_crypto import decrypt_cookie, encrypt_cookie

BASE = "https://books.test"
SHELF = """
<div class="shelf-list"><li><a href="book/123">已收藏书籍</a></li></div>
<aside><a href="/book/456">推荐书籍</a></aside>
"""


@pytest.mark.asyncio
async def test_nav_shelf_precedes_guesses_and_resolves_relative_links():
    home = """
        <a href="/book/1">新书推荐</a>
        <a href="/favorite?add=1">加入书架</a>
        <a href="https://other.test/shelf">我的书架</a>
        <a href="/personal/list#shelf">我的书架 (2)</a>
    """
    plugin = YueduPlugin({"bookSourceUrl": BASE})
    plugin._get = AsyncMock(side_effect=[home, SHELF, SHELF])
    books = await plugin.fetch_bookshelf("uid=reader")
    assert plugin.engine._configured_cookie == "uid=reader"
    assert [b.url for b in books] == [BASE + "/personal/book/123"]
    assert await plugin.fetch_bookshelf("uid=reader") == books
    assert [c.args[0] for c in plugin._get.await_args_list] == [
        BASE, BASE + "/personal/list", BASE + "/personal/list",
    ]


@pytest.mark.asyncio
async def test_no_public_homepage_import_or_duplicate_attempts():
    plugin = YueduPlugin({"bookSourceUrl": BASE, "bookshelf_url": "/user/bookshelf"})
    home = '<a href="/book/1">推荐书籍</a><a href="/user/bookshelf">书架</a>'

    async def fetch(url):
        if url == BASE:
            return home
        response = httpx.Response(404, request=httpx.Request("GET", url))
        response.raise_for_status()

    plugin._get = AsyncMock(side_effect=fetch)
    assert await plugin.fetch_bookshelf("uid=1") == []
    paths = [c.args[0] for c in plugin._get.await_args_list]
    assert paths[:2] == [BASE + "/user/bookshelf", BASE]
    assert len(set(paths)) == len(paths)
    assert BASE + "/books" not in paths


@pytest.mark.asyncio
async def test_redirects_to_the_public_homepage_are_not_favourites():
    plugin = YueduPlugin({"bookSourceUrl": BASE})
    plugin._get = AsyncMock(return_value='<a href="/book/1">推荐书籍</a>')
    assert await plugin.fetch_bookshelf("uid=1") == []


@pytest.mark.asyncio
async def test_login_page_with_public_recommendations_is_inconclusive():
    plugin = YueduPlugin({"bookSourceUrl": BASE, "bookshelf_url": "/bookshelf"})
    plugin._get = AsyncMock(return_value='<form><input type="password"></form><a href="/book/1">推荐书籍</a>')
    with pytest.raises(BookshelfUnavailable):
        await plugin.fetch_bookshelf("uid=1")
    plugin._get.assert_awaited_once()


@pytest.mark.asyncio
async def test_cross_origin_shelf_is_not_fetched():
    plugin = YueduPlugin({"bookSourceUrl": BASE, "bookshelf_url": "https://other.test/shelf"})
    plugin._get = AsyncMock()
    with pytest.raises(BookshelfUnavailable):
        await plugin.fetch_bookshelf("uid=1")
    plugin._get.assert_not_awaited()


@pytest.mark.asyncio
async def test_configured_empty_shelf_does_not_fall_through_to_recommendations():
    plugin = YueduPlugin({"bookSourceUrl": BASE, "bookshelf_url": "/bookcase"})
    plugin._get = AsyncMock(return_value='书架为空 <a href="/book/1">推荐书籍</a>')
    assert await plugin.fetch_bookshelf("uid=1") == []
    plugin._get.assert_awaited_once_with(BASE + "/bookcase")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.ConnectTimeout("timeout"), UpstreamBackoff(429, BASE, 1)])
async def test_one_exhausted_route_or_cooldown_stops_all_guesses(failure):
    plugin = YueduPlugin({"bookSourceUrl": BASE})
    plugin._get = AsyncMock(side_effect=failure)
    with pytest.raises(UpstreamBackoff if isinstance(failure, UpstreamBackoff) else BookshelfUnavailable):
        await plugin.fetch_bookshelf("uid=1")
    plugin._get.assert_awaited_once()


@pytest_asyncio.fixture
async def saved_cookie(session_factory, monkeypatch):
    async with session_factory() as db:
        db.add(Source(id="src", name="Source", owner_id="u", plugin_name="yuedu", config={"bookSourceUrl": BASE}))
        db.add(Cookie(id="cookie", source="src", cookie_data=encrypt_cookie("sid=saved")))
        await db.commit()

    async def database():
        async with session_factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User(id="u", role="user"))
    plugin = SimpleNamespace(set_cookie=Mock(), fetch_bookshelf=AsyncMock(return_value=[]))
    monkeypatch.setattr(registry, "get_plugin", lambda *args, **kwargs: plugin)
    monkeypatch.setattr(cookie_health, "get_plugin", lambda *args: plugin)
    monkeypatch.setattr(cookie_health, "SessionLocal", session_factory)
    return plugin


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "expected"), [("", "sid=saved"), (" sid=typed ", "sid=typed")])
async def test_check_saved_or_pasted_cookie_is_read_only(client, saved_cookie, session_factory, text, expected):
    response = await client.post("/api/cookies/test", json={"source": "src", "cookie_data": text})
    assert response.status_code == 200
    assert response.json()["status"] == "unknown"
    assert "sid=" not in response.text
    saved_cookie.set_cookie.assert_called_once_with(expected)
    saved_cookie.fetch_bookshelf.assert_awaited_once_with(expected)
    async with session_factory() as db:
        assert decrypt_cookie((await db.scalar(select(Cookie))).cookie_data) == "sid=saved"


@pytest.mark.asyncio
async def test_admin_cookie_status_includes_every_source(saved_cookie, session_factory, client, monkeypatch):
    async with session_factory() as db:
        db.add_all([Cookie(id=f"c{i}", source=f"s{i}", cookie_data="encrypted") for i in range(60)])
        await db.commit()
    assert len((await client.get("/api/cookies")).json()) == 1
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User(id="admin", role="admin"))
    assert len((await client.get("/api/cookies")).json()) == 61


@pytest.mark.asyncio
async def test_test_cookie_propagates_cooldown_and_hides_request_details(client, saved_cookie):
    body = {"source": "src", "cookie_data": ""}
    saved_cookie.fetch_bookshelf.side_effect = UpstreamBackoff(429, BASE, time.monotonic() + 60)
    response = await client.post("/api/cookies/test", json=body)
    assert response.status_code == 429 and int(response.headers["retry-after"]) > 0
    saved_cookie.fetch_bookshelf.side_effect = httpx.ConnectTimeout("private details")
    response = await client.post("/api/cookies/test", json=body)
    assert response.status_code == 502 and "private" not in response.text


@pytest.mark.asyncio
async def test_only_admin_can_trigger_global_checks_and_readers_cannot_probe_others(client, saved_cookie, monkeypatch):
    assert (await client.post("/api/cookies/health-check")).status_code == 403
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: User(id="other", role="user"))
    response = await client.post("/api/cookies/test", json={"source": "src", "cookie_data": ""})
    assert response.status_code == 404
    saved_cookie.fetch_bookshelf.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, httpx.ConnectTimeout("offline"), UpstreamBackoff(429, BASE, 1),
                                  BookshelfLoginRequired("rejected")])
async def test_health_only_refreshes_confirmed_rejections(saved_cookie, monkeypatch, error):
    saved_cookie.fetch_bookshelf.side_effect = error
    refresh = AsyncMock(return_value={"success": True})
    service = cookie_health.CookieHealthService
    monkeypatch.setattr(service, "_try_refresh", refresh)
    result = await service.check_all_cookies()
    assert result["valid"] == 0
    if isinstance(error, BookshelfLoginRequired):
        refresh.assert_awaited_once()
        assert result["expired"] == 1 and result["refreshed"] == 1
    else:
        refresh.assert_not_awaited()
        assert not result["expired"] and result["failed"] == 1
        assert result["details"][0]["reason"] == "unconfirmed"
