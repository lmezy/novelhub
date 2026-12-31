"""Exercise real httpx and Node/curl requests against loopback listeners only."""

import asyncio
import json
import shutil
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio

from app.api.routes.yuedu import _fetch_response
from app.core.config import settings
from app.crawler.base import RemoteChapter
from app.crawler.plugins.alicesw import AliceSWConfig, AliceSWPlugin
from app.crawler.plugins.yuedu import YueduPlugin
from app.crawler.plugins.yuedu.js_runtime import JsRuntime
from app.crawler.plugins.yuedu.login import YueduLoginParser
from app.crawler.plugins.yuedu.transport import SourceHttpClient
from app.main import app
from app.services import proxy_config, source_repository
from app.services.auth import require_admin
from app.services.proxy_config import ProxyConfig, set_proxy_config


@pytest.fixture
def listener():
    """Record where a request landed. A fake proxy never forwards traffic."""
    servers = []

    def start(name):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                requests.append((self.path, self.headers, body))
                path = urlsplit(self.path).path
                self.send_response({"/redirect": 302, "/unavailable": 502}.get(path, 200))
                if path == "/redirect":
                    self.send_header("Location", "/landing")
                if path in {"/login", "/redirect"}:
                    self.send_header("Set-Cookie", "sid=one; Path=/; HttpOnly")
                    self.send_header("Set-Cookie", "lang=zh; Path=/")
                if path == "/legacy/login" and self.command == "POST":
                    self.send_header("Set-Cookie", "sid=legacy-test-session; Path=/; HttpOnly")
                self.end_headers()
                self.wfile.write(name.encode())

            do_POST = do_GET

            def do_CONNECT(self):
                requests.append((self.path, self.headers, b""))
                self.send_error(407, "Proxy Authentication Required")

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}", requests

    yield start
    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest_asyncio.fixture(autouse=True)
async def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path / "books"))
    monkeypatch.setattr(proxy_config, "_config", ProxyConfig())
    monkeypatch.setattr(YueduPlugin, "_clients", {})
    monkeypatch.setattr(YueduPlugin, "_retired_clients", [])
    monkeypatch.setattr(YueduPlugin, "_transport_bad_until", {})
    set_proxy_config(ProxyConfig())
    yield
    pending = [task for task, _ in YueduPlugin._retired_clients]
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    for client in YueduPlugin._clients.values():
        await client.aclose()


def source(url, **config):
    plugin = YueduPlugin({"bookSourceUrl": url, **config})
    plugin.set_request_interval_seconds(0)
    return plugin


@pytest.mark.asyncio
async def test_hot_enable_change_and_recover_proxy(listener):
    url, direct = listener("direct")
    first, _ = listener("one")
    second, _ = listener("two")
    plugin = source(url)
    assert await plugin._get(url) == "direct"
    set_proxy_config(ProxyConfig(enabled=True, http_proxy=first, https_proxy=second))
    assert await plugin._get(url) == "one"
    assert await plugin._post(url) == "one"
    assert (await _fetch_response(url)).text == "one"
    plugin._mark_transport_failure(first)
    assert await plugin._get(url) == "direct"
    set_proxy_config(ProxyConfig(enabled=True, https_proxy=second))
    assert await plugin._get(url) == "two"
    plugin._mark_transport_failure(second)
    assert await plugin._get(url) == "direct"
    plugin._transport_bad_until[plugin._transport_key(second)] = 0
    assert await plugin._get(url) == "two"
    assert len(direct) == 3


@pytest.mark.asyncio
async def test_legacy_crawler_and_login_switch_proxy(listener):
    url, direct = listener("direct")
    proxy, forwarded = listener("proxy")
    plugin = AliceSWPlugin(AliceSWConfig(base_url=url + "/legacy", request_interval=0))
    try:
        async with plugin.crawler._get_client(url) as previous:
            set_proxy_config(ProxyConfig(enabled=True, http_proxy=proxy))
            assert await plugin.crawler.get(url) == "proxy"
            assert not previous.is_closed
        assert previous.is_closed
        assert await plugin.auto_login("test", "test") == "sid=legacy-test-session"
        assert not direct
        assert len(forwarded) == 3
        set_proxy_config(ProxyConfig())
        assert await plugin.crawler.get(url) == "direct"
    finally:
        await plugin.crawler.close()


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_js_session_cookies_do_not_follow_another_reader_on_the_same_site():
    first = source("https://books.test")
    second = source(first.base_url)
    first.set_cookie("user=one")
    first.engine._try_eval_js("java.setCookie('sid=1')", "")
    assert first.engine.for_chapter()._try_eval_js("java.getCookie()", "") == "user=one; sid=1"
    assert second.engine._try_eval_js("java.getCookie()", "") == ""
    second.engine._try_eval_js("java.setCookie('sid=2')", "")
    assert source(first.base_url).engine._try_eval_js("java.getCookie()", "") == ""
    second.engine._try_eval_js("java.setCookie('sid=2')", "")
    second.set_cookie("user=three")
    assert second.engine._try_eval_js("java.getCookie()", "") == "user=three"
    assert JsRuntime.get_instance().eval_js_sync("java.getCookie()") == ""


@pytest.mark.asyncio
async def test_no_direct_fallback_even_in_cooldown(listener, monkeypatch):
    url, direct = listener("direct")
    proxy, _ = listener("proxy")
    set_proxy_config(ProxyConfig(enabled=True, http_proxy=proxy, allow_direct_fallback=False))
    plugin = source(url)
    plugin._mark_transport_failure(proxy)
    attempts = []

    async def offline(self, request):
        attempts.append(self)
        raise httpx.ConnectTimeout("offline")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    for method in (plugin._get, plugin._post, plugin.fetch_cover, plugin.fetch_content_image):
        attempts.clear()
        if method in (plugin._get, plugin._post):
            with pytest.raises(httpx.ConnectTimeout):
                await method(url)
        else:
            assert await method(url) is None
        assert len(attempts) == 3
        assert None not in plugin._clients
        assert len(set(attempts)) == 3  # POST also reconnects after a failure
    attempts.clear()
    with pytest.raises(httpx.ConnectTimeout):
        await _fetch_response(url)
    assert len(attempts) == 1
    assert not direct


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["_get", "_post", "fetch_cover", "fetch_content_image"])
async def test_queued_requests_pick_up_strict_proxy_after_wait(listener, monkeypatch, method):
    url, direct = listener("direct" * 30)
    proxy, forwarded = listener("proxy" * 30)
    plugin = source(url)

    async def wait():
        set_proxy_config(ProxyConfig(enabled=True, http_proxy=proxy, allow_direct_fallback=False))

    monkeypatch.setattr(plugin, "_sleep_rate_limit", wait)
    assert await getattr(plugin, method)(url)
    assert not direct
    assert len(forwarded) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["_get", "_post", "fetch_cover", "fetch_content_image"])
async def test_busy_pool_keeps_connections_and_route(listener, monkeypatch, method):
    url, direct = listener("direct")
    proxy, forwarded = listener("proxy" * 30)
    set_proxy_config(ProxyConfig(enabled=True, http_proxy=proxy))
    plugin = source(url)
    pool = await plugin._get_http_client(proxy)
    send = AsyncMock(side_effect=httpx.PoolTimeout("busy"))
    monkeypatch.setattr(pool, "send", send)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    if method in ("_get", "_post"):
        with pytest.raises(httpx.PoolTimeout):
            await getattr(plugin, method)(url)
    else:
        assert await getattr(plugin, method)(url) is None
    assert send.await_count == 3
    assert await plugin._get_http_client(proxy) is pool
    assert not plugin._retired_clients
    assert not plugin._transport_in_cooldown(proxy)
    assert not direct and not forwarded


@pytest.mark.asyncio
async def test_retry_uses_updated_proxy_without_leaking_to_direct(listener, monkeypatch):
    url, direct = listener("direct")
    old, _ = listener("old")
    new, forwarded = listener("new")
    set_proxy_config(ProxyConfig(enabled=True, http_proxy=old))
    plugin = source(url)

    async def switch(*args, **kwargs):
        set_proxy_config(ProxyConfig(enabled=True, http_proxy=new, allow_direct_fallback=False))
        raise httpx.ConnectTimeout("offline")

    monkeypatch.setattr(await plugin._get_http_client(old), "send", switch)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert await plugin._get(url) == "new"
    assert len(forwarded) == 1
    assert not direct


@pytest.mark.asyncio
async def test_late_failure_does_not_retire_replacement_pool(listener):
    url, _ = listener("ok")
    plugin = source(url)
    old = await plugin._get_http_client(None)
    await plugin._reset_http_client(None, old)
    new = await plugin._get_http_client(None)
    await plugin._reset_http_client(None, old)
    assert new is not old
    assert await plugin._get_http_client(None) is new


@pytest.mark.asyncio
async def test_editing_the_proxy_keeps_only_recent_pools():
    plugin = source("https://books.test")
    direct = await plugin._get_http_client(None)
    for port in range(7010, 7015):
        await plugin._get_http_client(f"http://127.0.0.1:{port}")
        assert await plugin._get_http_client(None) is direct
    assert set(plugin._clients) == {None, "http://127.0.0.1:7013", "http://127.0.0.1:7014"}


@pytest.mark.asyncio
async def test_same_origin_redirect_preserves_login_and_respects_cookie_changes():
    received = []

    def respond(request):
        received.append(request.headers.get("Cookie", ""))
        if request.url.path == "/shelf":
            return httpx.Response(302, headers=[
                ("Location", "/shelf/"),
                ("Set-Cookie", "theme=dark; Path=/"),
                ("Set-Cookie", "old=; Max-Age=0; Path=/"),
            ])
        if request.url.path == "/shelf/":
            return httpx.Response(302, headers={"Location": "/read"})
        if request.url.path == "/read":
            return httpx.Response(302, headers={"Location": "https://cdn.test/image"})
        return httpx.Response(200)

    async with SourceHttpClient(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        await client.get("https://books.test/shelf", headers={"Cookie": "login=abc==; theme=light; old=1"})
        await client.get("https://books.test/other")
    for header in received[1:3]:
        assert sorted(header.split("; ")) == ["login=abc==", "theme=dark"]
    assert received[3:] == ["", ""]


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["https://books.test:8443", "http://books.test", "https://img.books.test"])
async def test_imported_cookie_never_follows_a_change_of_origin(destination):
    def respond(request):
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": destination + "/end"})
        return httpx.Response(200, text=request.headers.get("Cookie", ""))

    async with SourceHttpClient(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        response = await client.get("https://books.test/start", headers={"Cookie": "sid=owner"})
    assert response.text == ""


@pytest.mark.asyncio
async def test_concurrent_redirect_chains_do_not_share_cookies():
    both_started = asyncio.Barrier(2)

    async def respond(request):
        reader, step = request.url.path.strip("/").split("/")
        if step == "start":
            return httpx.Response(302, headers={"Location": f"/{reader}/step", "Set-Cookie": f"sid={reader}; Path=/"})
        if step == "step":
            await asyncio.wait_for(both_started.wait(), timeout=3)
            return httpx.Response(302, headers={"Location": f"/{reader}/read"})
        return httpx.Response(200, text=request.headers["Cookie"])

    async with SourceHttpClient(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        replies = await asyncio.gather(*(client.get(f"https://books.test/{i}/start") for i in (1, 2)))
    assert [r.text for r in replies] == ["sid=1", "sid=2"]


def test_browser_uses_target_scheme_and_separates_proxy_auth():
    cfg = ProxyConfig(enabled=True, http_proxy="http://a%40b:p%3Aq@proxy.test:8080", https_proxy="http://proxy.test:8090")
    set_proxy_config(cfg)
    assert proxy_config.get_playwright_proxy("http://books.test/") == {
        "server": "http://proxy.test:8080", "username": "a@b", "password": "p:q",
    }
    assert proxy_config.get_playwright_proxy("https://books.test/") == {"server": cfg.https_proxy}


@pytest.mark.asyncio
async def test_admin_probe_uses_only_submitted_proxy_and_does_not_save(client, listener, monkeypatch):
    url, direct = listener("direct")
    proxy, requests = listener("proxy")
    monkeypatch.setattr(source_repository, "PROXY_TEST_URL", url + "/redirect")
    path = "/api/admin/proxy/test"
    payload = dict(enabled=True, http_proxy=proxy, allow_direct_fallback=True)
    assert (await client.post(path, json=payload)).status_code in (401, 403)
    assert not requests
    monkeypatch.setitem(app.dependency_overrides, require_admin, lambda: object())
    for invalid in ({}, {"enabled": True}, dict(payload, http_proxy="invalid")):
        assert (await client.post(path, json=invalid)).status_code == 422
    result = await client.post(path, json=payload)
    assert result.status_code == 200
    assert result.json()["status_code"] == 302
    assert result.json()["elapsed_ms"] >= 0 and result.json()["error"] is None
    assert [r[0] for r in requests] == [url + "/redirect"]
    assert "Cookie" not in requests[0][1] and not direct
    assert not proxy_config.get_proxy_config().enabled


@pytest.mark.asyncio
async def test_proxy_comparison_is_explicit_and_checks_the_same_route(client, listener, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, require_admin, lambda: object())
    proxy, forwarded = listener("proxy")
    url, direct = listener("direct")
    monkeypatch.setattr(source_repository, "PROXY_TEST_URL", url + "/unavailable")
    monkeypatch.setattr(source_repository, "PROXY_REFERENCE_URL", url + "/redirect")
    payload = dict(enabled=True, http_proxy=proxy)
    path = "/api/admin/proxy/test"
    single = (await client.post(path, json=payload)).json()
    assert single["status_code"] == 502 and not single.get("reference")
    assert len(forwarded) == 1
    result = (await client.post(path + "?compare=true", json=payload)).json()
    assert result["status_code"] == 502 and result["reference"]["status_code"] == 302
    assert sorted(r[0] for r in forwarded[1:]) == [url + "/redirect", url + "/unavailable"]
    assert not direct and not proxy_config.get_proxy_config().enabled


@pytest.mark.asyncio
async def test_proxy_comparison_distinguishes_repository_certificate_error(client, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, require_admin, lambda: object())
    requested = []
    reference_started = asyncio.Event()
    contexts = []
    original_init = httpx.AsyncClient.__init__

    def record_context(self, *args, **kwargs):
        contexts.append(kwargs["verify"])
        original_init(self, *args, **kwargs)

    async def respond(self, request):
        requested.append(str(request.url))
        if request.url.host == "example.com":
            reference_started.set()
            return httpx.Response(200)
        await asyncio.wait_for(reference_started.wait(), 1)
        error = ssl.SSLCertVerificationError()
        error.verify_message = "self-signed certificate"
        raise httpx.ConnectError("private details") from error

    monkeypatch.setattr(httpx.AsyncClient, "__init__", record_context)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    response = await client.post("/api/admin/proxy/test?compare=true", json={
        "enabled": True, "https_proxy": "http://user:secret@proxy.test:7890",
    })
    result = response.json()
    assert len(contexts) == 2 and contexts[0] is contexts[1]
    assert contexts[0].check_hostname and contexts[0].verify_mode == ssl.CERT_REQUIRED
    assert sorted(requested) == ["https://example.com/", source_repository.PROXY_TEST_URL]
    assert result["error"] == "tls" and result["tls_reason"] == "self_signed"
    assert result["reference"]["status_code"] == 200 and not result["reference"]["error"]
    assert "private" not in response.text and "secret" not in response.text


@pytest.mark.asyncio
async def test_admin_probe_connect_failure_no_fallback_or_details(client, listener, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, require_admin, lambda: object())
    plain, unused = listener("http")
    proxy, requests = listener("https")
    target = plain.replace("http://", "https://")
    monkeypatch.setattr(source_repository, "PROXY_TEST_URL", target)
    proxy = proxy.replace("://", "://tester:private@")
    response = await client.post("/api/admin/proxy/test", json={
        "enabled": True, "https_proxy": proxy, "http_proxy": plain,
        "allow_direct_fallback": True,
    })
    assert not unused
    assert [r[0] for r in requests] == [urlsplit(target).netloc]
    assert response.json()["error"] == "proxy"
    assert response.json()["status_code"] is None
    assert "private" not in response.text and "tester" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "tls", "connect"])
async def test_admin_probe_classifies_transport_errors_without_retry(monkeypatch, failure):
    calls = []

    async def fail(self, request):
        calls.append(str(request.url))
        if failure == "timeout":
            raise httpx.ReadTimeout("late")
        if failure == "tls":
            raise httpx.ConnectError("bad certificate") from ssl.SSLCertVerificationError()
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail)
    result = await source_repository.check_repository_proxy(
        ProxyConfig(enabled=True, https_proxy="http://proxy.test:7890"),
    )
    assert calls == ["https://www.yckceo.com/yuedu/shuyuan/index.html"]
    assert result.error == failure and result.status_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [
    httpx.PoolTimeout("busy"), httpx.TooManyRedirects("loop"), httpx.LocalProtocolError("invalid header"),
])
async def test_import_skips_direct_retry_on_local_pool_and_redirect_errors(listener, monkeypatch, exc):
    url, _ = listener("direct")
    proxy, _ = listener("proxy")
    set_proxy_config(ProxyConfig(enabled=True, http_proxy=proxy))
    send = AsyncMock(side_effect=exc)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    with pytest.raises(type(exc)):
        await _fetch_response(url)
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_import_rechecks_policy_before_direct_fallback(listener, monkeypatch):
    url, direct = listener("direct")
    proxy, _ = listener("proxy")
    set_proxy_config(ProxyConfig(enabled=True, http_proxy=proxy))
    send = httpx.AsyncHTTPTransport.handle_async_request

    async def disable_fallback(self, request):
        if not proxy_config.get_proxy_config().allow_direct_fallback:
            return await send(self, request)
        set_proxy_config(ProxyConfig(enabled=True, http_proxy=proxy, allow_direct_fallback=False))
        raise httpx.ConnectTimeout("offline")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", disable_fallback)
    with pytest.raises(httpx.ConnectTimeout):
        await _fetch_response(url)
    assert not direct


@pytest.mark.asyncio
async def test_admin_config_atomic_save_and_visible_errors(client, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, require_admin, lambda: object())
    path = "/api/admin/proxy"
    payload = dict(enabled=True, http_proxy=" http://127.0.0.1:7890 ", allow_direct_fallback=False)
    response = await client.put(path, json=payload)
    assert response.status_code == 200
    saved = response.json()
    assert saved["http_proxy"] == payload["http_proxy"].strip()
    assert saved["allow_direct_fallback"] is False
    assert (await client.get(path)).json() == saved
    for address in ("", "127.0.0.1:7890", "http://localhost:99999", "http://host/path"):
        response = await client.put(path, json=dict(payload, http_proxy=address))
        assert response.status_code == 422
    assert (await client.get(path)).json() == saved

    def refuse(*args):
        raise PermissionError("simulated private path")

    monkeypatch.setattr(proxy_config.os, "replace", refuse)
    response = await client.put(path, json={"enabled": False})
    assert response.status_code == 503
    assert "simulated" not in response.text
    assert (await client.get(path)).json() == saved
    assert not list(proxy_config._config_path().parent.glob("*.tmp"))


@pytest.mark.asyncio
async def test_config_replaced_by_another_process_and_invalid_file(client, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, require_admin, lambda: object())
    path = proxy_config._config_path()
    assert not proxy_config.get_proxy_config().enabled
    other = path.with_suffix(".other")
    other.write_text(json.dumps(dict(enabled=True, https_proxy="http://proxy.test")), encoding="utf-8")
    other.replace(path)
    cfg = proxy_config.get_proxy_config()
    assert cfg.allow_direct_fallback and cfg.proxy_for("http://example.test") == "http://proxy.test"
    path.write_text("{broken", encoding="utf-8")
    assert (await client.get("/api/admin/proxy")).status_code == 503
    with pytest.raises(proxy_config.ProxyConfigError):
        source("http://example.test")._request_transports("http://example.test")


@pytest.mark.asyncio
async def test_cookie_scope_ends_after_redirect_unless_jar_enabled(listener):
    url, requests = listener("ok")
    first = source(url, enabledCookieJar=True)
    other = source(url)
    await first._get(url + "/redirect")
    assert "sid=one" in requests[-1][1]["Cookie"]
    await other._get(url)
    assert "Cookie" not in requests[-1][1]
    await first._get(url)
    assert "sid=one" in requests[-1][1]["Cookie"]
    await other._get(url)
    assert "Cookie" not in requests[-1][1]


@pytest.mark.asyncio
async def test_request_headers_follow_search_discovery_and_images(listener):
    url, requests = listener("test" * 40)
    suffix = ',' + json.dumps({"headers": {"user-agent": "request", "X-Page": "page"}})
    plugin = source(
        url, searchUrl="/search" + suffix,
        header=json.dumps({"User-Agent": "source", "X-Source": "source", "proxy": "private"}),
    )
    plugin.set_cookie("sid=owner")
    await plugin.search_books("book")
    await plugin._fetch_explore_url(url + "/explore" + suffix)
    await plugin._get(url + "/book" + suffix)
    await plugin.fetch_cover(url + "/cover" + suffix)
    await plugin.fetch_content_image(url + "/image" + suffix)
    assert [path for path, _, _ in requests] == ["/search", "/explore", "/book", "/cover", "/image"]
    for _, headers, _ in requests:
        assert headers.get_all("User-Agent") == ["request"]
        assert headers["X-Source"] == "source"
        assert headers["X-Page"] == "page"
        assert headers["Cookie"] == "sid=owner"
        assert "proxy" not in headers


@pytest.mark.asyncio
async def test_session_cookie_is_not_sent_to_or_replaced_by_an_image_host(listener):
    url, site = listener("site")
    cdn, images = listener("image" * 40)
    plugin = source(url + "##rule", enabledCookieJar=True, header={"cookie": "language=cn"})
    plugin.set_cookie("sid=owner")
    await plugin.fetch_cover(cdn + "/login")
    await plugin.fetch_content_image(cdn + "/page")
    await plugin._get(cdn + "/remote")
    await plugin._post(cdn + "/remote")
    assert len(images) == 4 and all("Cookie" not in headers for _, headers, _ in images)
    await plugin.fetch_content_image(cdn + '/asset,{"headers":{"Cookie":"cdn=own"}}')
    assert images[-1][1]["Cookie"] == "cdn=own"
    await plugin._get(url + "/next")
    assert site[-1][1]["Cookie"] == "language=cn; sid=owner"


@pytest.mark.skipif(not (shutil.which("node") and shutil.which("curl")), reason="needs Node and curl")
def test_js_response_status_survives_a_proxy_error_and_a_later_success(listener):
    url, direct = listener("direct")
    proxy, forwarded = listener("proxy")
    set_proxy_config(ProxyConfig(enabled=True, http_proxy=proxy, allow_direct_fallback=False))
    runtime = JsRuntime.get_instance()
    assert runtime.start_sync()
    proc = runtime._proc
    with pytest.raises(ConnectionError, match="HTTP 502"):
        runtime.eval_js_sync("java.ajax(result); ''", url + "/unavailable", raise_errors=True)
    assert runtime._proc is proc
    actual = runtime.eval_js_sync("""
        var failed = java.connect(result + '/unavailable');
        var post = java.post(result + '/unavailable', 'id=1', {});
        var ok = java.get(result, {});
        [failed.code(), failed.isSuccessful(), failed.body(), post.statusCode(),
         post.isSuccess(), ok.code(), ok.isSuccessful(), ok.body()];
    """, url, raise_errors=True)
    assert actual == [502, False, "proxy", 502, False, 200, True, "proxy"]
    assert len(forwarded) == 4 and not direct


@pytest.mark.skipif(not (shutil.which("node") and shutil.which("curl")), reason="needs Node and curl")
def test_js_cookie_defaults_are_limited_to_the_source_origin(listener):
    url, site = listener("site")
    cdn, images = listener("cdn")
    plugin = source(url + "##rule")
    plugin.set_cookie("sid=reader")
    js = plugin.engine._try_eval_js
    assert js("java.ajax(result)", url) == "site"
    assert site[0][1]["Cookie"] == "sid=reader"
    assert js("java.connect(result).body()", cdn) == "cdn"
    assert "Cookie" not in images[-1][1]
    assert js("java.connect(result, {Cookie:'asset=id'}).body()", cdn) == "cdn"
    assert images[-1][1]["Cookie"] == "asset=id"
    plugin = source(url, header={"Cookie": "site=one", "X-Lang": "zh"})
    assert plugin.engine._try_eval_js("java.connect(result).body()", cdn) == "cdn"
    assert images[-1][1]["X-Lang"] == "zh" and "Cookie" not in images[-1][1]


@pytest.mark.asyncio
async def test_browser_required_for_lists_and_chapters_without_webjs(listener, monkeypatch):
    url, direct = listener("wrong route")
    suffix = ',{"webView":true,"headers":{"X-Page":"browser"}}'
    plugin = source(url, searchUrl="/search" + suffix, ruleContent={"content": "p@text"})
    plugin.set_cookie("sid=owner")
    browser = AsyncMock(return_value="<p>这里是用于验证渲染请求和规则上下文的章节内容。</p>")
    monkeypatch.setattr(plugin, "_get_with_web_js", browser)
    await plugin.search_books("book")
    await plugin._fetch_explore_url(url + "/explore" + suffix)
    chapter = RemoteChapter(source_chapter_id="1", title="chapter", url=url + "/read" + suffix, chapter_number=1)
    extract = plugin._extract_chapter_page

    def capture(engine, html, page_url):
        assert page_url == url + "/read"
        assert engine._configured_cookie == "sid=owner"
        return extract(engine, html, page_url)

    monkeypatch.setattr(plugin, "_extract_chapter_page", capture)
    assert "章节内容" in await plugin.fetch_chapter_content(chapter)
    assert not direct
    assert [call.args[0] for call in browser.await_args_list] == [
        url + "/search", url + "/explore", url + "/read",
    ]
    for call in browser.await_args_list:
        assert not call.kwargs["fallback_http"]
        assert call.kwargs["request_headers"]["X-Page"] == "browser"


@pytest.mark.asyncio
@pytest.mark.parametrize("form", [False, True])
async def test_api_login_uses_http_proxy_and_collects_multiple_cookies(listener, form):
    url, direct = listener("direct")
    proxy, requests = listener("proxy")
    set_proxy_config(ProxyConfig(enabled=True, http_proxy=proxy, https_proxy=url))
    parser = YueduLoginParser({"bookSourceUrl": url})
    template = {"_form": True} if form else {"username": "username", "password": "password"}
    info = dict(url=url + "/login", headers={}, method="POST", body_template=template)
    credentials = {"username": 'name "A"', "password": "abc+&=汉字"}
    assert await parser._do_api_login(info, **credentials) == "sid=one; lang=zh"
    assert not direct
    path, headers, body = requests[0]
    assert path == info["url"]
    if form:
        assert headers["Content-Type"] == "application/x-www-form-urlencoded"
        assert parse_qs(body.decode()) == {k: [v] for k, v in credentials.items()}
    else:
        assert json.loads(body) == credentials


@pytest.mark.skipif(not (shutil.which("node") and shutil.which("curl")), reason="needs Node and curl")
@pytest.mark.asyncio
async def test_live_js_and_login_follow_proxy_changes_without_restart(listener, monkeypatch):
    url, direct = listener("direct")
    first, one = listener("one")
    second, two = listener("two")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("ALL_PROXY", first)
    runtime = JsRuntime.get_instance()
    try:
        assert await runtime.start()
        proc = runtime._proc
        assert await runtime.eval_js("java.ajax(result)", url) == "direct"
        set_proxy_config(ProxyConfig(enabled=True, http_proxy=first, https_proxy=second))
        assert await runtime.eval_js("java.ajax(result)", url) == "one"
        set_proxy_config(ProxyConfig(enabled=True, https_proxy=second))
        assert await runtime.eval_js("java.ajax(result)", url) == "two"
        login = """function login() {
            java.put('key', 'sid=');
            java.setCookie(java.get('key') + java.get(baseUrl + '/login', {'X-Source':'login'}));
        }"""
        assert await runtime.eval_login_js(login, "test", "test", url) == "sid=two"
        assert two[-1][1]["X-Source"] == "login"
        set_proxy_config(ProxyConfig())
        assert await runtime.eval_js("java.ajax(result)", url) == "direct"
        assert runtime._proc is proc
        assert [len(direct), len(one), len(two)] == [2, 1, 2]
    finally:
        runtime.stop_sync()
