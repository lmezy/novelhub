import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from bs4 import BeautifulSoup
from fastapi import HTTPException
from sqlalchemy import event, func, select

from app.api.routes.yuedu import (
    YueduImportSyncRequest,
    YueduImportRequest,
    _fetch_sources_from_url,
    _load_import_sources,
    _load_sources_from_text,
    _make_source_id,
    _normalize_import_url,
    _parse_yckceo_listing_ids,
    import_and_sync_all,
    import_yuedu_sources,
    import_yuedu_sources_as_tasks,
    preview_yuedu_sources,
)
from app.core.clock import naive_now
from app.models import Cookie, CrawlTask, Source, SourceChange
from app.services.proxy_config import ProxyConfigError
from app.services.sync import SyncService


def fake_response(text: str, url: str) -> httpx.Response:
    return httpx.Response(
        200,
        text=text,
        request=httpx.Request("GET", url),
        headers={"content-type": "text/html; charset=utf-8"},
    )


def test_normalize_import_url_accepts_yckceo_and_legado_links():
    assert _normalize_import_url(
        "yuedu://booksource/importonline?src=https%3A%2F%2Fwww.yckceo.com%2Fyuedu%2Fshuyuan%2Fjson%2Fid%2F7630.json"
    ) == "https://www.yckceo.com/yuedu/shuyuan/json/id/7630.json"
    assert _normalize_import_url(
        "legado://import/bookSource?src=https://example.com/a.json"
    ) == "https://example.com/a.json"
    assert _normalize_import_url(
        "https://www.yckceo.com/yuedu/shuyuan/index.html#requestWithoutUA"
    ) == "https://www.yckceo.com/yuedu/shuyuan/index.html"


@pytest.mark.asyncio
async def test_fetch_sources_from_url_passes_no_ua_flag():
    seen_headers: dict | None = None

    async def fake_fetch(url: str, timeout: float = 30.0, headers: dict | None = None):
        nonlocal seen_headers
        seen_headers = headers
        return fake_response(
            json.dumps(
                [{"bookSourceName": "A", "bookSourceUrl": "https://a.com"}]
            ),
            url,
        )

    with patch("app.api.routes.yuedu._fetch_response", side_effect=fake_fetch):
        await _fetch_sources_from_url("https://example.com/a.json#requestWithoutUA")

    assert seen_headers == {"User-Agent": "null"}


def test_parse_yckceo_listing_ids():
    soup = BeautifulSoup(
        """
        <input type="checkbox" class="class_one" name="ids[]" value="7630">
        <input type="checkbox" class="class_one" name="ids[]" value="7657">
        """,
        "lxml",
    )
    assert _parse_yckceo_listing_ids(soup) == ["7630", "7657"]


@pytest.mark.asyncio
async def test_listing_prefers_batches_over_per_row_links():
    listing = "".join(
        f'<input name="ids[]" value="{i}"><a href="/json/{i}.json">import</a>'
        for i in range(1, 102)
    )
    listing += '<input name="ids[]" value="101"><input name="ids[]" value="invalid">'
    url = "https://www.yckceo.com/yuedu/shuyuan/index.html"
    seen = []

    async def fetch(target, **kwargs):
        seen.append(target)
        if target == url:
            return fake_response(listing, target)
        assert "/shuyuan/jsons?id=" in target
        ids = target.split("?id=")[1].split("-")
        payload = [{"bookSourceName": i, "bookSourceUrl": f"https://{i}.test"} for i in ids]
        return fake_response(json.dumps(payload), target)

    with patch("app.api.routes.yuedu._fetch_response", side_effect=fetch):
        sources = await _fetch_sources_from_url(url)
    assert len(seen) == 3 and seen[-1].endswith("?id=101")
    assert [src["bookSourceName"] for src in sources] == [str(i) for i in range(1, 102)]


@pytest.mark.asyncio
async def test_nested_repository_cycle_redirects_and_latest_rule():
    root = "https://repo.test/"
    seen = []

    async def fetch(url, **kwargs):
        assert url not in seen
        seen.append(url)
        if url == root:
            return fake_response(
                json.dumps({"sourceUrls": [root, "a.json", "b.json", "./a.json#part"]}),
                root + "dir/list.json",
            )
        if url.endswith("a.json"):
            return fake_response(
                '<a href="list.json">back</a><input id="jsonurl" value="./c.json">', url,
            )
        timestamp = 20 if url.endswith("b.json") else 10
        return fake_response("\ufeff" + json.dumps([{
            "bookSourceName": "Book", "bookSourceUrl": "https://book.test", "lastUpdateTime": timestamp,
        }]), url)

    with patch("app.api.routes.yuedu._fetch_response", side_effect=fetch):
        sources = await _load_sources_from_text(json.dumps({"sourceUrls": [root, root]}))
    assert seen == [root, root + "dir/a.json", root + "dir/c.json", root + "dir/b.json"]
    assert len(sources) == 1 and sources[0]["lastUpdateTime"] == 20


@pytest.mark.asyncio
async def test_encoded_legado_link_preserves_signed_values_and_inner_ua_flag():
    from urllib.parse import quote

    target = "https://repo.test/book.json?sig=a%2Bb%26c%3D&path=x%2Fy"
    url = "legado://import/bookSource?src=" + quote(target + "#requestWithoutUA", safe="")
    result = fake_response('[{"bookSourceUrl":"https://book.test"}]', target)
    with patch("app.api.routes.yuedu._fetch_response", AsyncMock(return_value=result)) as fetch:
        assert len(await _fetch_sources_from_url(url)) == 1
    fetch.assert_awaited_once_with(target, headers={"User-Agent": "null"})
    with pytest.raises(ValueError):
        _normalize_import_url("yuedu://booksource/importonline?src=file%3A%2F%2Ftest")


@pytest.mark.asyncio
async def test_changing_query_cycle_reports_error_before_writing(mock_db):
    calls = []

    async def fetch(url, **kwargs):
        calls.append(url)
        return fake_response(json.dumps({"sourceUrls": [f"?step={len(calls)}"]}), url)

    with (
        patch("app.api.routes.yuedu._MAX_IMPORT_LINKS", 3),
        patch("app.api.routes.yuedu._fetch_response", side_effect=fetch),
        pytest.raises(HTTPException) as caught,
    ):
        await import_yuedu_sources(
            YueduImportRequest(url="https://repo.test/list"),
            SimpleNamespace(id="reader", role="user"), mock_db,
        )
    assert len(calls) == 3 and caught.value.status_code == 400
    assert "循环引用" in caught.value.detail
    mock_db.add.assert_not_called()
    mock_db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_import_errors_are_actionable_and_omit_credentials():
    url = "https://repo.test/book.json?token=private"
    status = httpx.Response(403, request=httpx.Request("GET", url))
    for exc, code, expected in (
        (httpx.HTTPStatusError(url, request=status.request, response=status), 502, "403"),
        (httpx.ReadTimeout(""), 502, "超时"),
        (ProxyConfigError("代理配置文件格式错误"), 503, "代理配置"),
    ):
        with patch("app.api.routes.yuedu._fetch_response", side_effect=exc):
            with pytest.raises(HTTPException) as caught:
                await _load_import_sources(YueduImportRequest(url=url))
            assert caught.value.status_code == code
            assert expected in caught.value.detail and "private" not in caught.value.detail


@pytest.mark.asyncio
async def test_fetch_sources_from_yckceo_listing():
    listing = """
    <html><body>
      <input type="checkbox" class="class_one" name="ids[]" value="7630">
      <input type="checkbox" class="class_one" name="ids[]" value="7657">
    </body></html>
    """
    payload = json.dumps(
        [
            {"bookSourceName": "One", "bookSourceUrl": "https://one.com"},
            {"bookSourceName": "Two", "bookSourceUrl": "https://two.com"},
        ]
    )
    seen: list[str] = []

    async def fake_fetch(url: str, timeout: float = 30.0, headers: dict | None = None):
        seen.append(url)
        if "jsons?id=" in url:
            return fake_response(payload, url)
        return fake_response(listing, url)

    with patch("app.api.routes.yuedu._fetch_response", side_effect=fake_fetch):
        sources = await _fetch_sources_from_url(
            "https://www.yckceo.com/yuedu/shuyuan/index.html"
        )

    assert len(sources) == 2
    assert any("jsons?id=7630-7657" in url for url in seen)


@pytest.mark.asyncio
async def test_fetch_sources_from_yckceo_detail_page():
    source = {"bookSourceName": "One", "bookSourceUrl": "https://one.com"}
    detail_html = (
        '<html><body><input id="jsonurl" value="https://www.yckceo.com/yuedu/shuyuan/json/id/7630.json">'
        f'<pre id="jsonpre">{json.dumps(source)}</pre></body></html>'
    )

    async def fake_fetch(url: str, timeout: float = 30.0, headers: dict | None = None):
        return fake_response(detail_html, url)

    with patch("app.api.routes.yuedu._fetch_response", side_effect=fake_fetch):
        sources = await _fetch_sources_from_url(
            "https://www.yckceo.com/yuedu/shuyuan/content/id/7630.html"
        )

    assert len(sources) == 1
    assert sources[0]["bookSourceName"] == "One"
    assert sources[0]["bookSourceUrl"] == "https://one.com"
    assert sources[0]["ruleSearch"] == {}


@pytest.mark.asyncio
async def test_fetch_sources_from_json_object_with_source_urls():
    async def fake_fetch(url: str, timeout: float = 30.0, headers: dict | None = None):
        if url == "https://repo.example/import":
            return fake_response(
                json.dumps(
                    {
                        "sourceUrls": [
                            "https://repo.example/a.json",
                            "https://repo.example/b.json",
                        ]
                    }
                ),
                url,
            )
        if url.endswith("a.json"):
            return fake_response(
                json.dumps(
                    [{"bookSourceName": "A", "bookSourceUrl": "https://a.com"}]
                ),
                url,
            )
        return fake_response(
            json.dumps(
                [{"bookSourceName": "B", "bookSourceUrl": "https://b.com"}]
            ),
            url,
        )

    with patch("app.api.routes.yuedu._fetch_response", side_effect=fake_fetch):
        sources = await _fetch_sources_from_url("https://repo.example/import")

    assert {source["bookSourceName"] for source in sources} == {"A", "B"}


@pytest.mark.asyncio
async def test_load_sources_from_text_accepts_url():
    async def fake_fetch(url: str, timeout: float = 30.0, headers: dict | None = None):
        return fake_response(
            json.dumps(
                [{"bookSourceName": "A", "bookSourceUrl": "https://a.com"}]
            ),
            url,
        )

    with patch("app.api.routes.yuedu._fetch_response", side_effect=fake_fetch):
        sources = await _load_sources_from_text("https://repo.example/a.json")

    assert len(sources) == 1
    assert sources[0]["bookSourceName"] == "A"


@pytest.mark.asyncio
async def test_load_sources_from_text_skips_html_parser_for_cookie_text():
    with patch("app.api.routes.yuedu._load_sources_from_html") as parse_html:
        sources = await _load_sources_from_text(
            "server_name_session=708a51e1dbbab4fad1062dc28739af2c; theme=light"
        )

    assert sources == []
    parse_html.assert_not_called()


@pytest.mark.asyncio
async def test_import_yuedu_sources_falls_back_to_url_when_json_text_is_cookie(mock_db):
    mock_db.scalars = AsyncMock(return_value=[])
    source = {"bookSourceName": "Alice", "bookSourceUrl": "https://www.alicesw.com"}
    import_url = "https://www.yckceo.com/yuedu/shuyuan/json/id/7585.json"

    with patch(
        "app.api.routes.yuedu._fetch_sources_from_url",
        AsyncMock(return_value=[source]),
    ) as fetch:
        result = await import_yuedu_sources(
            YueduImportRequest(
                url=import_url,
                json_text="server_name_session=708a51e1dbbab4fad1062dc28739af2c; theme=light",
            ),
            SimpleNamespace(id="u1", role="user"),
            mock_db,
        )

    assert result.total == 1
    assert result.imported == 1
    fetch.assert_awaited_once_with(import_url)


@pytest.mark.asyncio
async def test_import_yuedu_sources_saves_cookie_for_new_source(mock_db):
    source = {"bookSourceName": "Cookie source", "bookSourceUrl": "https://cookie.example"}
    mock_db.scalars = AsyncMock(return_value=[])

    with (
        patch("app.api.routes.yuedu._fetch_sources_from_url", AsyncMock(return_value=[source])),
        patch("app.api.routes.yuedu.encrypt_cookie", return_value="encrypted"),
    ):
        result = await import_yuedu_sources(
            YueduImportRequest(
                url="https://repo.example/json",
                cookie="session=abc",
            ),
            SimpleNamespace(id="u1", role="user"),
            mock_db,
        )

    assert result.imported == 1
    saved_cookie, = (call.args[0] for call in mock_db.add.call_args_list if isinstance(call.args[0], Cookie))
    assert saved_cookie.source == _make_source_id("Cookie source", "https://cookie.example", "u1")
    assert saved_cookie.cookie_data == "encrypted"
    mock_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_preview_yuedu_sources_falls_back_to_url_when_json_text_is_cookie():
    source = {"bookSourceName": "Alice", "bookSourceUrl": "https://www.alicesw.com"}
    import_url = "https://www.yckceo.com/yuedu/shuyuan/json/id/7585.json"

    with patch(
        "app.api.routes.yuedu._fetch_sources_from_url",
        AsyncMock(return_value=[source]),
    ) as fetch:
        result = await preview_yuedu_sources(
            YueduImportRequest(
                url=import_url,
                json_text="server_name_session=708a51e1dbbab4fad1062dc28739af2c; theme=light",
            ),
            SimpleNamespace(id="u1", role="user"),
        )

    assert result["count"] == 1
    assert result["sources"][0]["name"] == "Alice"
    fetch.assert_awaited_once_with(import_url)


@pytest.mark.asyncio
async def test_import_yuedu_sources_imports_yckceo_listing(mock_db):
    mock_db.scalars = AsyncMock(return_value=[])
    listing = """
    <html><body>
      <input type="checkbox" class="class_one" name="ids[]" value="7630">
      <input type="checkbox" class="class_one" name="ids[]" value="7657">
    </body></html>
    """
    payload = json.dumps(
        [
            {"bookSourceName": "One", "bookSourceUrl": "https://one.com"},
            {"bookSourceName": "Two", "bookSourceUrl": "https://two.com"},
        ]
    )

    async def fake_fetch(url: str, timeout: float = 30.0, headers: dict | None = None):
        if "jsons?id=" in url:
            return fake_response(payload, url)
        return fake_response(listing, url)

    with patch("app.api.routes.yuedu._fetch_response", side_effect=fake_fetch):
        result = await import_yuedu_sources(
            YueduImportRequest(
                url="https://www.yckceo.com/yuedu/shuyuan/index.html"
            ),
            SimpleNamespace(id="u1", role="user"),
            mock_db,
        )

    assert result.total == 2
    assert result.imported == 2
    assert result.updated == 0
    assert mock_db.commit.await_count == 1


@pytest.mark.asyncio
async def test_import_and_sync_all_runs_all_sources(mock_db):
    mock_db.scalar = AsyncMock(return_value=SimpleNamespace())
    source_infos = [
        {"id": "s1", "name": "One"},
        {"id": "s2", "name": "Two"},
    ]
    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=mock_db)
    session.__aexit__ = AsyncMock(return_value=False)

    with (
        patch(
            "app.api.routes.yuedu.import_yuedu_sources",
            AsyncMock(
                    return_value=SimpleNamespace(
                        total=2,
                        imported=2,
                        skipped=0,
                        updated=0,
                        status="imported",
                        sources=source_infos,
                    )
                ),
        ),
        patch("app.core.database.SessionLocal", return_value=session),
        patch.object(
            SyncService,
            "sync_bookshelf",
            AsyncMock(return_value={"total": 1, "results": []}),
        ),
        patch.object(
            SyncService,
            "discover_and_sync_all",
            AsyncMock(return_value={
                "pages_checked": 1,
                "books_found": 2,
                "books_synced": 1,
                "books_failed": 0,
                "chapters_created": 3,
            }),
        ),
    ):
        result = await import_and_sync_all(
            YueduImportSyncRequest(url="https://repo.example/json", discover=True),
            SimpleNamespace(id="u1", role="user"),
            mock_db,
        )

    assert result.sources_total == 2
    assert len(result.details) == 2
    assert result.books_discovered == 4
    assert result.chapters_downloaded == 6


@pytest.mark.asyncio
async def test_import_yuedu_sources_updates_newer_existing_source(mock_db):
    remote = {
        "bookSourceName": "New",
        "bookSourceUrl": "https://new.com",
        "lastUpdateTime": "200",
    }
    existing = SimpleNamespace(
        id=_make_source_id("New", "https://new.com", "u1"),
        name="Old",
        url="https://old.com",
        config={"lastUpdateTime": "100"},
        is_r18=False,
        owner_id="u1",
        submitter_id=None,
    )
    mock_db.scalars = AsyncMock(return_value=[existing])

    with patch(
        "app.api.routes.yuedu._fetch_sources_from_url",
        AsyncMock(return_value=[remote]),
    ):
        result = await import_yuedu_sources(
            YueduImportRequest(url="https://repo.example/json"),
            SimpleNamespace(id="u1", role="user"),
            mock_db,
        )

    assert result.updated == 1
    assert result.imported == 0
    assert existing.name == "New"
    assert existing.config == remote


@pytest.mark.asyncio
async def test_large_import_batches_queries_and_refreshes_unchanged_cookies(session_factory):
    user = SimpleNamespace(id="u1", role="user")
    sources = [
        dict(bookSourceName=str(i), bookSourceUrl=f"https://{i}.test", lastUpdateTime=10)
        for i in range(501)
    ]
    async with session_factory() as db:
        reads = []

        @event.listens_for(db.get_bind(), "before_cursor_execute")
        def record_reads(conn, cursor, statement, *args):
            if statement.startswith("SELECT"):
                reads.append(statement)

        with patch("app.api.routes.yuedu.encrypt_cookie", side_effect=["first", "updated"]):
            first = await import_yuedu_sources(
                YueduImportRequest(json_text=json.dumps(sources), cookie="session=1"), user, db,
            )
            assert first.imported == 501 and len(reads) == 4
            reads.clear()
            sources[-1]["lastUpdateTime"] = 20
            again = await import_yuedu_sources(
                YueduImportRequest(json_text=json.dumps(sources), cookie="session=2"), user, db,
            )
        assert len(reads) == 4
        assert (again.imported, again.updated, again.skipped) == (0, 1, 500)
        assert again.sources[-1]["status"] == "updated"
        assert [entry["name"] for entry in again.sources] == [str(i) for i in range(501)]
        assert await db.scalar(select(func.count()).select_from(Cookie)) == 501
        assert set(await db.scalars(select(Cookie.cookie_data))) == {"updated"}
        assert set(await db.scalars(select(Source.owner_id))) == {"u1"}


@pytest.mark.asyncio
async def test_reimport_replaces_past_cookie_expiry_but_keeps_future_deadline(session_factory):
    user = SimpleNamespace(id="u1", role="user")
    sources = [dict(bookSourceName=i, bookSourceUrl=f"https://{i}.test") for i in ("a", "b")]
    request = YueduImportRequest(json_text=json.dumps(sources), cookie="session=new")
    async with session_factory() as db:
        future = naive_now() + timedelta(days=7)
        rows = [
            Cookie(id=name, source=_make_source_id(name, f"https://{name}.test", user.id),
                   cookie_data="old", expired_at=expiry)
            for name, expiry in [("a", naive_now() - timedelta(days=1)), ("b", future)]
        ]
        db.add_all(rows)
        await db.commit()
        with patch("app.api.routes.yuedu.encrypt_cookie", return_value="updated"):
            await import_yuedu_sources(request, user, db)
        assert all(row.cookie_data == "updated" for row in rows)
        assert [row.expired_at for row in rows] == [None, future]


@pytest.mark.asyncio
async def test_global_approval_batches_reuse_pending_ids_and_do_not_store_cookies(session_factory):
    user = SimpleNamespace(id="u1", role="user")
    sources = [dict(bookSourceName=i, bookSourceUrl=f"https://{i}.test") for i in ("a", "b", "c")]
    request = YueduImportRequest(json_text=json.dumps(sources), scope="global", cookie="session=1")
    async with session_factory() as db:
        source_id = _make_source_id("b", "https://b.test")
        db.add(Source(id=source_id, name="b", url="https://b.test"))
        await db.commit()
        first = await import_yuedu_sources(request, user, db)
        again = await import_yuedu_sources(request, user, db)
        assert [row["status"] for row in first.sources] == ["pending", "skipped", "pending"]
        assert first.approval_ids == again.approval_ids
        assert await db.scalar(select(func.count()).select_from(SourceChange)) == 2
        assert await db.scalar(select(func.count()).select_from(Cookie)) == 0


@pytest.mark.asyncio
async def test_batch_import_tasks_have_timestamps_and_keep_order(session_factory):
    sources = [dict(bookSourceName=i, bookSourceUrl=f"https://{i}.test") for i in ("b", "a", "c")]
    async with session_factory() as db:
        result = await import_yuedu_sources_as_tasks(
            YueduImportSyncRequest(json_text=json.dumps(sources)), SimpleNamespace(id="u1", role="user"), db,
        )
        assert [task["source_name"] for task in result.tasks] == ["b", "a", "c"]
        assert all(task["created_at"] and task["status"] == "pending" for task in result.tasks)
        assert set(await db.scalars(select(CrawlTask.id))) == {task["task_id"] for task in result.tasks}


def test_legacy_v3_field_names_are_renamed():
    from app.api.routes.yuedu import _normalize_source_config

    source = {
        "bookSourceName": "Legacy V3",
        "bookSourceUrl": "https://legacy.example",
        "enable": True,
        "searchRule": {"bookList": ".list a", "name": "h3@text"},
        "tocRule": {"chapterList": "#list a", "chapterName": "@text"},
        "contentRule": {"content": "#content@html", "replaceRegex": ""},
    }

    normalized = _normalize_source_config(source)

    assert normalized["enabled"] is True
    assert normalized["ruleSearch"] == {"bookList": ".list a", "name": "h3@text"}
    assert normalized["ruleToc"]["chapterList"] == "#list a"
    assert normalized["ruleContent"]["content"] == "#content@html"
    assert "searchRule" not in normalized
    assert "enable" not in normalized


def test_empty_rule_arrays_are_normalized_to_dicts():
    from app.api.routes.yuedu import _normalize_source_config

    source = {
        "bookSourceName": "Empty Rules",
        "bookSourceUrl": "https://empty.example",
        "ruleSearch": [],
        "ruleExplore": [],
        "ruleToc": [],
        "ruleContent": [],
        "ruleBookInfo": {"name": "h1@text"},
    }

    normalized = _normalize_source_config(source)

    assert normalized["ruleSearch"] == {}
    assert normalized["ruleExplore"] == {}
    assert normalized["ruleToc"] == {}
    assert normalized["ruleContent"] == {}
    assert normalized["ruleBookInfo"] == {"name": "h1@text"}


def test_legacy_rule_field_names_are_normalized():
    from app.api.routes.yuedu import _normalize_source_config

    source = {
        "bookSourceName": "Field Norm",
        "bookSourceUrl": "https://norm.example",
        "ruleBookInfo": {
            "name": "h1@text",
            "cover": "img@src",
            "catalogUrl": "a@href",
        },
        "ruleContent": {
            "content": "#content@html",
            "nextContent": "a.next@href",
            "filter": ["\u5e7f\u544a"],
        },
    }

    normalized = _normalize_source_config(source)

    assert normalized["ruleBookInfo"]["coverUrl"] == "img@src"
    assert normalized["ruleBookInfo"]["tocUrl"] == "a@href"
    assert normalized["ruleContent"]["nextContentUrl"] == "a.next@href"
    assert normalized["ruleContent"]["replaceRegex"] == ["\u5e7f\u544a"]


def test_rule_flat_source_is_converted_to_new_format():
    from app.api.routes.yuedu import _normalize_source_config

    source = {
        "bookSourceName": "Old Flat",
        "bookSourceUrl": "https://old.example",
        "ruleSearchUrl": "search?key=searchKey",
        "ruleFindUrl": "category/{{page}}",
        "ruleSearchList": ".list a",
        "ruleSearchName": "h3@text",
        "ruleBookName": ".book h1@text",
        "ruleBookContent": "#content@html",
        "ruleChapterList": "#list a",
        "httpUserAgent": "Mozilla/5.0",
        "lastUpdateTime": "100",
    }

    normalized = _normalize_source_config(source)

    assert normalized["searchUrl"] == "search?key={{key}}"
    assert normalized["exploreUrl"] == "category/{{page}}"
    assert normalized["ruleSearch"]["bookList"] == ".list a"
    assert normalized["ruleBookInfo"]["name"] == ".book h1@text"
    assert normalized["ruleToc"]["chapterList"] == "##list a"
    assert normalized["ruleContent"]["content"] == "##content@html"
    assert '"User-Agent":"Mozilla/5.0"' in normalized["header"]
    assert normalized["lastUpdateTime"] == "100"
    assert "ruleSearchUrl" not in normalized


def test_very_old_flat_source_is_converted_to_new_format():
    from app.api.routes.yuedu import _normalize_source_config

    source = {
        "bookSourceName": "Very Old",
        "bookSourceUrl": "https://old.example",
        "enable": True,
        "searchUrl": "search?keyword={{key}}",
        "searchList": "div.result-list > div",
        "searchName": "h3 a@text",
        "searchAuthor": "p.author@text",
        "searchCover": "img@src",
        "searchIntro": "p.intro@text",
        "searchKind": "p.kind@text",
        "searchDetailUrl": "h3 a@href",
        "bookDetailUrl": "div.book-info a@href",
        "bookInfoRule": {
            "name": "h1@text",
            "author": "p.author@text",
            "cover": "img@src",
            "intro": "div.intro@text",
            "catalogUrl": "div.chapter-list a:first-child@href",
        },
        "catalogRule": {
            "chapterList": "a",
            "chapterName": "@text",
            "chapterUrl": "@href",
        },
        "contentRule": {
            "content": "p@text",
            "nextContent": "a.next@href",
            "filter": ["\u5e7f\u544a"],
        },
        "contentReplace": ["\u66f4\u591a"],
        "headers": {"User-Agent": "Mozilla/5.0"},
        "lastUpdateTime": "100",
    }

    normalized = _normalize_source_config(source)

    assert normalized["enabled"] is True
    assert normalized["ruleSearch"]["bookList"] == "div.result-list > div"
    assert normalized["ruleSearch"]["bookUrl"] == "h3 a@href"
    assert normalized["ruleSearch"]["kind"] == "p.kind@text"
    assert normalized["ruleBookInfo"]["name"] == "h1@text"
    assert normalized["ruleBookInfo"]["tocUrl"] == "div.chapter-list a:first-child@href"
    assert normalized["ruleToc"]["chapterList"] == "a"
    assert normalized["ruleContent"]["content"] == "p@text"
    assert normalized["ruleContent"]["nextContentUrl"] == "a.next@href"
    assert normalized["ruleContent"]["replaceRegex"] == ["\u5e7f\u544a"]
    assert normalized["header"] == '{"User-Agent":"Mozilla/5.0"}'
    assert "catalogRule" not in normalized
