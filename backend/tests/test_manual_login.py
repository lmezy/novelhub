"""Manual login integration with SQLite, isolated browser state and a local proxy."""

import asyncio
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.clock import naive_now
from app.core.database import get_db
from app.crawler.plugins.yuedu.login import YueduLoginParser
from app.main import app
from app.models import Cookie, Source, User
from app.models.source_credential import SourceCredential
from app.services import proxy_config
from app.services.auth import get_current_user
from app.services.cookie_crypto import decrypt_cookie, encrypt_cookie
from app.services.manual_login import ManualLoginManager, ManualLoginSession

START = "/api/credentials/cred/manual-login/start"
ROOT = "/api/manual-login/"
SNAPSHOT = {"screenshot": "data:image/jpeg;base64,AA==", "origin": "https://books.test"}


@pytest_asyncio.fixture
async def account(session_factory, monkeypatch):
    async with session_factory() as db:
        db.add(Source(id="src", name="Test", owner_id="owner", plugin_name="yuedu",
                      url="https://books.test", config={"loginUrl": "/signin"}))
        db.add(SourceCredential(id="cred", source="src", username="reader",
                                password_encrypted=encrypt_cookie("pw")))
        await db.commit()

    async def database():
        async with session_factory() as db:
            yield db

    user = User(id="owner", role="user")
    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setattr(ManualLoginManager, "_sessions", {})
    try:
        yield user
    finally:
        await ManualLoginManager.close_all()


@pytest_asyncio.fixture
async def window(account, client, monkeypatch):
    async def start(self, username, password):
        assert (username, password) == ("reader", "pw")
        self._context = AsyncMock()
        self._context.cookies.return_value = [{"name": "sid", "value": "fresh"}]
        self._browser = AsyncMock()
        self._pw = AsyncMock()
        return SNAPSHOT

    monkeypatch.setattr(ManualLoginSession, "start", start)
    result = await client.post(START)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert result.json()["login_url"] == "https://books.test/signin"
    session = ManualLoginManager.get_session(result.json()["session_id"])
    assert not hasattr(session, "password")
    return session


@pytest.mark.parametrize(("rule", "url"), [
    ('/signin,{"webView":true}', "https://books.test/signin"),
    ("{{baseUrl}}/login", "https://books.test/login"),
    ("login", "https://books.test/login"),
    ("@js:function login(){ java.post('/api', '') }", "https://books.test"),
    ("file:///tmp/page", None),
])
def test_login_targets(rule, url):
    parser = YueduLoginParser({"bookSourceUrl": "https://books.test##test", "loginUrl": rule})
    assert parser.resolve_login_url() == url


@pytest.mark.asyncio
async def test_form_target_does_not_run_as_login_script(monkeypatch):
    parser = YueduLoginParser({"bookSourceUrl": "https://books.test", "loginUrl": "/signin"})
    script = AsyncMock()
    monkeypatch.setattr(parser, "_execute_js_login", script)
    monkeypatch.setattr(parser, "_execute_playwright_login", AsyncMock(return_value="sid=good"))
    assert await parser.execute_login("user", "pw") == "sid=good"
    script.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "form", "success"), [
    ("账号或密码不正确", False, False), ("Login failed", True, False),
    ("", True, False), ("我的书架", False, True),
])
async def test_auto_login_needs_a_completed_form(text, form, success):
    parser = YueduLoginParser({"bookSourceUrl": "https://books.test"})
    page = AsyncMock()
    page.locator = Mock(return_value=SimpleNamespace(inner_text=AsyncMock(return_value=text)))
    page.query_selector.return_value = form
    assert await parser._wait_for_login_result(page) is success


@pytest.mark.asyncio
async def test_auto_login_updates_expired_cookie(account, client, session_factory, monkeypatch):
    from app.crawler import registry

    async with session_factory() as db:
        db.add(Cookie(id="cookie", source="src", cookie_data="expired", expired_at=naive_now() - timedelta(days=1)))
        await db.commit()
    plugin = SimpleNamespace(auto_login=AsyncMock(return_value="sid=renewed"))
    monkeypatch.setattr(registry, "get_plugin", lambda *args, **kwargs: plugin)
    response = await client.post("/api/credentials/cred/auto-login")
    assert response.status_code == 200 and "renewed" not in response.text
    async with session_factory() as db:
        cookie = (await db.scalars(select(Cookie))).one()
        assert decrypt_cookie(cookie.cookie_data) == "sid=renewed" and cookie.expired_at is None


@pytest.mark.asyncio
async def test_controls_require_the_starting_user(account, window, client, monkeypatch):
    context = window._context
    path = ROOT + window.session_id
    account.id = "other"
    account.role = "admin"
    assert (await client.post(START)).status_code == 200  # Can open a separate session.
    for status in [404, 401]:
        for action, payload in [
            ("click", {"x": 10, "y": 20}), ("type", {"text": "文字"}), ("key", {"key": "Enter"}),
            ("scroll", {}), ("finish", {}), ("cancel", {}),
        ]:
            assert (await client.post(f"{path}/{action}", json=payload)).status_code == status
        assert (await client.get(f"{path}/screenshot")).status_code == status
        if status == 404:
            monkeypatch.delitem(app.dependency_overrides, get_current_user)
    context.cookies.assert_not_awaited()
    context.close.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [True, False])
async def test_save_login_only_replaces_past_expiry(window, client, session_factory, expired):
    expiry = naive_now() + timedelta(days=-1 if expired else 1)
    async with session_factory() as db:
        db.add(Cookie(id="c", source="src", cookie_data="old", expired_at=expiry))
        await db.commit()
    context, browser, pw = window._context, window._browser, window._pw
    path = ROOT + window.session_id + "/finish"
    context.cookies.return_value = []
    assert (await client.post(path)).status_code == 400
    context.close.assert_not_awaited()
    context.cookies.return_value = [{"name": "sid", "value": "fresh"}]
    result = await client.post(path)
    assert result.status_code == 200 and "fresh" not in result.text
    context.cookies.assert_awaited_with("https://books.test")
    context.close.assert_awaited_once()
    browser.close.assert_awaited_once()
    pw.stop.assert_awaited_once()
    assert (await client.post(path)).status_code == 404
    async with session_factory() as db:
        saved = (await db.scalars(select(Cookie))).one()
        assert decrypt_cookie(saved.cookie_data) == "sid=fresh"
        assert saved.expired_at == (None if expired else expiry)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["access", "url", "delete"])
async def test_cannot_write_after_source_or_credential_change(window, client, session_factory, change):
    async with session_factory() as db:
        source = await db.get(Source, "src")
        if change == "access":
            source.owner_id = "other"
        elif change == "url":
            source.url = "https://new.test"
        else:
            await db.delete(await db.get(SourceCredential, "cred"))
        await db.commit()
    context = window._context
    assert (await client.post(ROOT + window.session_id + "/finish")).status_code == 404
    context.cookies.assert_not_awaited()
    context.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_and_finish_cannot_race(window, client, session_factory):
    context = window._context
    path = ROOT + window.session_id
    results = await asyncio.gather(client.post(path + "/finish"), client.post(path + "/cancel"))
    assert sorted(r.status_code for r in results) == [200, 404]
    context.close.assert_awaited_once()
    async with session_factory() as db:
        assert bool(await db.scalar(select(Cookie))) == (results[0].status_code == 200)


@pytest.mark.asyncio
async def test_failed_start_releases_partial_browser(account, client, monkeypatch):
    pw = AsyncMock()

    async def broken(self, username, password):
        self._pw = pw
        raise ConnectionError("private information")

    monkeypatch.setattr(ManualLoginSession, "start", broken)
    result = await client.post(START)
    assert result.status_code == 502 and "private" not in result.text
    pw.stop.assert_awaited_once()
    assert not ManualLoginManager._sessions


@pytest.mark.asyncio
async def test_app_lifespan_runs_startup_and_closes_open_sessions(window, monkeypatch):
    from app import main

    seed = AsyncMock()
    indexes = AsyncMock()
    monkeypatch.setattr(main, "seed_default_super_admin", seed)
    monkeypatch.setattr(main, "ensure_search_indexes", indexes)
    browser = window._browser
    async with app.router.lifespan_context(app):
        seed.assert_awaited_once()
        indexes.assert_awaited_once()
        browser.close.assert_not_awaited()
    browser.close.assert_awaited_once()
    assert not ManualLoginManager._sessions


@pytest.mark.asyncio
async def test_abandoned_browser_closes_even_without_another_request(window, monkeypatch):
    browser = window._browser
    monkeypatch.setattr(ManualLoginManager, "IDLE_SECONDS", 0.01)
    # Wake a newly armed timer instead of waiting for the original five minutes.
    window.expiry_task.cancel()
    async with window.lock:
        window.expiry_task = asyncio.create_task(ManualLoginManager._expire(window))
        await asyncio.sleep(0.03)
        browser.close.assert_not_awaited()
    await asyncio.wait_for(window.expiry_task, 1)
    assert ManualLoginManager.get_session(window.session_id) is None
    browser.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_browser_uses_configured_proxy_and_only_source_cookies(monkeypatch):
    """The proxy serves a local login form and never forwards the request."""
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed")

    seen = []

    async def proxy(reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            seen.append(request.split(b"\r\n")[0])
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n"
                         b"Set-Cookie: sid=local; Path=/; HttpOnly\r\n\r\n"
                         b"<form><input name=user><input type=password></form>")
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(proxy, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    cfg = proxy_config.ProxyConfig(enabled=True, http_proxy=f"http://127.0.0.1:{port}",
                                   allow_direct_fallback=False)
    monkeypatch.setattr(proxy_config, "get_proxy_config", lambda: cfg)
    base = "http://books.invalid"
    session = ManualLoginSession("u", "cred", "src", "name", base, base + "/signin")
    async with server:
        try:
            response = await session.start("local-user", "local-pass")
            assert response["screenshot"].startswith("data:image/jpeg;base64,")
            assert response["origin"] == base
            assert b"GET http://books.invalid/signin HTTP/1.1" in seen
            assert await session._page.input_value("[name=user]") == "local-user"
            assert await session._page.input_value("[type=password]") == "local-pass"
            await session._page.focus("[name=user]")
            await session.press_key("Control+a")
            await session.type_text("测试读者")
            assert await session._page.input_value("[name=user]") == "测试读者"
            await session._context.add_cookies([dict(url="http://other.invalid", name="other", value="1")])
            assert await session.source_cookies() == "sid=local"
        finally:
            await session.close()
