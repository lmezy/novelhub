import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import MissingGreenlet, SQLAlchemyError

from app.crawler.base import EmptyTocError, RemoteBook, RemoteChapter, RemoteShelfBook
from app.models import Author, Book, Chapter, Cookie, Source
from app.services.sync import SyncPaused, SyncService, load_source_cookie




def _mock_db() -> AsyncMock:
    db = AsyncMock()
    db.scalars = AsyncMock(return_value=SimpleNamespace(all=lambda: []))
    db.scalar = AsyncMock(return_value=None)
    return db

def _source(source_id: str = "src1") -> Source:
    return Source(
        id=source_id,
        name="test source",
        url="https://example.com",
        plugin_name="yuedu",
        enabled=True,
        config={},
    )


@pytest.fixture(autouse=True)
def _no_stored_cookie():
    """Default every sync test to "this source has no stored Cookie".

    The Cookie is read through ``app.services.sync.load_source_cookie``, which
    opens its own session on the real ``SessionLocal`` -- deliberately, so the
    read does not inherit the caller's long crawl transaction.  Stubbing it
    keeps the tests off a database; the tests that need a Cookie patch it
    themselves inside their own ``with`` block.
    """
    with patch(
        "app.services.sync.load_source_cookie",
        AsyncMock(return_value=None),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("webview", [False, True])
async def test_browser_verification_is_not_retried_by_http_or_book_sync(webview):
    from app.crawler.plugins.yuedu import YueduPlugin

    db = _mock_db()
    db.get.return_value = _source()
    plugin = YueduPlugin({"bookSourceUrl": "https://example.test"})
    plugin.set_request_interval_seconds(0)

    async def load(url):
        return await plugin._get_with_web_js(url, fallback_http=not webview)

    blocked = plugin._blocked_page_error(plugin.base_url)
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch.object(plugin, "fetch_book", side_effect=load) as fetch,
        patch.object(plugin, "_fetch_with_playwright", AsyncMock(side_effect=blocked)) as browser,
        patch.object(plugin, "_get", AsyncMock(side_effect=blocked)) as plain,
        patch("asyncio.sleep", AsyncMock()),
        pytest.raises(RuntimeError, match="anti-bot/captcha"),
    ):
        await SyncService(db).sync_book("src1", plugin.base_url)
    fetch.assert_awaited_once()
    browser.assert_awaited_once()
    plain.assert_not_awaited()


@pytest.mark.asyncio
async def test_stored_cookie_is_read_on_its_own_session():
    """The Cookie must not be read on the caller's long crawl transaction.

    Reading it on ``self.db`` kept Postgres' ACCESS SHARE lock on ``cookies``
    for the whole book crawl -- pg_stat_activity showed the transaction parked
    at ``idle in transaction`` with the lock granted.  A deploy's
    ``ALTER TABLE cookies`` then queued for ACCESS EXCLUSIVE behind it and,
    because the container starts with ``alembic upgrade head && uvicorn``, the
    server never came up: nginx answered 502 to every request for nine minutes.
    """
    read_db = _mock_db()
    read_db.scalar = AsyncMock(return_value="plain-cookie")
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=read_db)
    session.__aexit__ = AsyncMock(return_value=False)

    with patch("app.services.sync.SessionLocal", return_value=session):
        assert await load_source_cookie("src1") == "plain-cookie"

    # Its own session, and it is closed again before the caller starts crawling.
    session.__aenter__.assert_awaited_once()
    session.__aexit__.assert_awaited_once()


def test_normalize_title_for_match():
    assert SyncService._normalize_title_for_match("《剑来》") == "剑来"
    assert SyncService._normalize_title_for_match("剑来（全文）") == "剑来全文"
    assert SyncService._normalize_title_for_match(" 剑来 ") == "剑来"


def test_safe_title_clamps_to_column_limit():
    remote = SimpleNamespace(title="x" * 500, source_book_id="src-id")
    title = SyncService._safe_title(remote)
    assert len(title) == 255


def test_upstream_blocked_includes_http_status_errors():
    assert SyncService._is_upstream_blocked(
        SimpleNamespace(response=SimpleNamespace(status_code=403))
    )
    assert SyncService._is_upstream_blocked(RuntimeError("验证码/限流"))
    assert not SyncService._is_upstream_blocked(RuntimeError("解析失败"))
    # Infrastructure noise is never an upstream block: a full pool says
    # nothing about the site, and treating it as a block made pool exhaustion
    # abort books with a captcha/anti-crawl error (online 2026-09-23).
    assert not SyncService._is_upstream_blocked(
        RuntimeError("QueuePool limit of size 10 overflow 20 reached, "
                     "connection timed out, timeout 30.00")
    )
    assert not SyncService._is_upstream_blocked(
        RuntimeError("greenlet_spawn has not been called; can't call "
                     "await_only() here")
    )


def test_infrastructure_errors_are_recognized_through_wrappers():
    """Pool/greenlet failures must be found even when wrapped.

    SQLAlchemy wraps the pool timeout (``TimeoutError``/``QueuePool`` in the
    chain), so only checking the outer message misses it.
    """
    inner = RuntimeError(
        "QueuePool limit of size 10 overflow 20 reached, "
        "connection timed out, timeout 30.00"
    )
    outer = RuntimeError("could not start a new transaction")
    outer.__cause__ = inner
    assert SyncService._is_infrastructure_error(outer) is True
    assert SyncService._is_infrastructure_error(inner) is True
    assert SyncService._is_infrastructure_error(ValueError("boom")) is False
    # "pool" alone is too loose: a site can ban a "pool" of IPs.
    assert SyncService._is_infrastructure_error(
        RuntimeError("your IP pool is banned")
    ) is False


@pytest.mark.asyncio
async def test_discover_and_sync_all_skips_infrastructure_failures_without_aborting():
    """A pool outage must not abort a task, and never as "anti-crawl".

    Ten ``QueuePool limit`` failures in a row used to trip
    ``SYNC_MAX_CONSECUTIVE_FAILURES`` and abort the whole task with the
    misleading "同步连续失败超过 N 本…反爬" message (online 2026-09-23).
    They are now recorded as failed books but counted toward nothing.
    """
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = [
        RemoteShelfBook(
            source_book_id=f"{i}.html",
            title=f"Book {i}",
            author="Author",
            url=f"https://example.com/{i}.html",
        )
        for i in range(5)
    ]

    fake_settings = SimpleNamespace(
        SYNC_BOOK_CONCURRENCY=1,
        SYNC_MAX_CONSECUTIVE_FAILURES=3,
        SYNC_BOOK_CONTINUOUS=False,
    )
    pool_error = RuntimeError(
        "QueuePool limit of size 10 overflow 20 reached, "
        "connection timed out, timeout 30.00"
    )
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.settings", fake_settings),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(side_effect=pool_error),
        ),
    ):
        result = await SyncService(db).discover_and_sync_all("src1", max_pages=1)

    assert result["books_failed"] == 5
    assert result["books_synced"] == 0
    # No abort: all five books were attempted, none tripped the counters.
    assert len(result["details"]) == 5
    assert all("QueuePool limit" in (d.get("error") or "") for d in result["details"])


def test_transient_book_fetch_classification():
    assert SyncService._is_transient_book_fetch(
        RuntimeError("Upstream server returned a transient 5xx error page")
    ) is True
    assert SyncService._is_transient_book_fetch(
        RuntimeError("Browser request failed: https://example.com/book/1")
    ) is True
    # 风月文学網 answered 5xx on every attempt until the transient retries ran
    # out; the old classification counted that as a rule failure and aborted
    # the whole task after ten books.
    assert SyncService._is_transient_book_fetch(
        RuntimeError("Request failed after retries: http://www.h528.com/post/1.html")
    ) is True
    assert SyncService._is_transient_book_fetch(
        ValueError("Book page returned no usable metadata/chapters")
    ) is False


def test_permanent_chapter_error_detection():
    assert SyncService._is_permanent_chapter_error(
        RuntimeError("章节在源站已被删除或禁用（站点提示：小说被禁用或已删除）: http://x")
    ) is True
    assert SyncService._is_permanent_chapter_error(
        RuntimeError("该书在源站已被删除或禁用: http://x")
    ) is True
    # Transient upstream errors must still be retried.
    assert SyncService._is_permanent_chapter_error(
        RuntimeError("Upstream server returned a transient 5xx error page (Cloudflare/520 etc.)")
    ) is False
    assert SyncService._is_permanent_chapter_error(
        RuntimeError("Chapter returned empty content: http://x")
    ) is False


def test_transient_chapter_classification_excludes_empty_content():
    assert SyncService._is_transient_chapter_error(
        RuntimeError(
            "Upstream server returned a transient 5xx error page "
            "(Cloudflare/520 etc.)"
        )
    ) is True
    assert SyncService._is_transient_chapter_error(
        RuntimeError("Browser request failed: https://example.com/read/1")
    ) is True
    assert SyncService._is_transient_chapter_error(
        RuntimeError("Chapter returned empty content: https://example.com/read/1")
    ) is False


def test_message_less_network_errors_count_as_transient():
    """httpx/asyncio timeouts stringify to "", so classification must use types.

    Live crawler logs showed dozens of ``Failed to sync book X (url): `` lines:
    the empty message was an ``httpx.ReadTimeout``, it was counted as a rule
    failure, and ten of them aborted the whole task with a misleading
    "被反爬" error.

    Verified in the crawler container (httpx 0.28.1): a real connect timeout
    surfaces as ``ConnectTimeout`` whose ``str()`` is ``''`` -- the class name
    is the only signal available.
    """
    httpx = pytest.importorskip("httpx")
    timeouts = [
        asyncio.TimeoutError(),
        TimeoutError(),
        httpx.ReadTimeout(""),
        httpx.ConnectTimeout(""),
        httpx.ReadError(""),
        httpx.ConnectError(""),
        httpx.RemoteProtocolError(""),
    ]

    for exc in timeouts:
        assert str(exc) == ""
        assert SyncService._is_transient_book_fetch(exc) is True
        assert SyncService._is_transient_chapter_error(exc) is True

    # A deterministic parse/rule failure must stay non-transient.
    assert SyncService._is_transient_book_fetch(
        ValueError("Book page returned no usable metadata/chapters")
    ) is False


def test_describe_error_never_returns_empty_text():
    from app.services.sync import describe_error

    assert describe_error(asyncio.TimeoutError()) == "TimeoutError"
    assert describe_error(RuntimeError("boom")) == "boom"

    # The cause chain is surfaced so a wrapped timeout still explains itself.
    wrapped = RuntimeError("Chapter fetch failed")
    wrapped.__cause__ = asyncio.TimeoutError()
    assert describe_error(wrapped) == "Chapter fetch failed (TimeoutError)"


def test_anyio_and_deque_transport_noise_counts_as_transient():
    """A proxy hiccup must not abort a task with "被反爬".

    2026-09-14 (crawler container): the shared HTTP client was torn down while
    a dozen books/chapters were in flight, so unrelated books failed almost
    simultaneously with ``ClosedResourceError()`` and
    ``IndexError("pop from an empty deque")``.  Both were classified as
    deterministic rule/Cookie failures, ten in a row aborted the whole task and
    the user was told to re-check their book source.
    """
    from app.services.sync import SyncService

    # Neither anyio's stream errors nor the deque IndexError necessarily need
    # anyio installed to be classified, so stand-ins with the real names are
    # enough.
    closed = type("ClosedResourceError", (Exception,), {})()
    broken = type("BrokenResourceError", (Exception,), {})()
    for exc in (
        closed,
        IndexError("pop from an empty deque"),
        broken,
    ):
        assert SyncService._is_transient_book_fetch(exc) is True
        assert SyncService._is_transient_chapter_error(exc) is True

    # The rule stays narrow: unrelated programming errors are still treated as
    # real book-source problems.
    assert SyncService._is_transient_book_fetch(
        IndexError("list index out of range")
    ) is False
    assert SyncService._is_transient_chapter_error(KeyError("chapters")) is False


def test_chapter_image_downloads_are_unlimited_by_default(monkeypatch):
    from app.core.config import settings
    from app.services.sync import content_image_limit

    assert content_image_limit(comic=True) == 0
    assert content_image_limit() == 512
    monkeypatch.setattr(
        settings, "MAX_CONTENT_IMAGES_PER_CHAPTER", 7, raising=False
    )
    assert content_image_limit() == 7


def test_checkpoint_throttle_rate_limits_the_database_refresh():
    """The per-chapter pause/cancel check must not SELECT on every chapter.

    ``checkpoint_cb`` runs once per chapter and used to ``db.refresh`` the task
    row every time -- a query per chapter on the hot path of a whole-site sync,
    plus a trip through the lock the progress writer holds.
    """
    from app.services.crawl_runner import CheckpointThrottle

    throttle = CheckpointThrottle(1.0)

    assert throttle.should_refresh(100.0) is True
    assert throttle.should_refresh(100.5) is False
    assert throttle.should_refresh(100.999) is False
    assert throttle.should_refresh(101.0) is True
    assert throttle.should_refresh(101.2) is False
    # 0 disables the throttle (every chapter is checked, the old behaviour).
    assert CheckpointThrottle(0.0).should_refresh(5.0) is True
    assert CheckpointThrottle(0.0).should_refresh(5.0) is True


@pytest.mark.asyncio
async def test_content_images_are_fetched_in_parallel(monkeypatch):
    """Album chapters fetch several images at once, and still rewrite in order.

    Sequential downloads meant one comic chapter (hundreds of images) spent
    minutes waiting for the image host while the sync did nothing else.
    """
    from app.core.config import settings
    from app.services.sync import SyncService

    monkeypatch.setattr(settings, "SYNC_IMAGE_CONCURRENCY", 4, raising=False)

    active = 0
    peak = 0
    fetched: list[str] = []

    class FakePlugin:
        async def fetch_content_image(self, url, referer=None):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.05)
                fetched.append(url)
                return (b"image-bytes", "image/jpeg")
            finally:
                active -= 1

    storage = MagicMock()
    storage.save_chapter_image = MagicMock(
        side_effect=lambda book_id, url, data: "images/" + url.rsplit("/", 1)[-1]
    )
    service = SyncService(AsyncMock())
    service.storage = storage

    content = "".join(
        f'<img src="https://img.example.com/{index}.jpg" alt="p{index}">'
        for index in range(1, 9)
    )
    progress: list[tuple[int, int]] = []

    async def report(handled: int, total: int) -> None:
        progress.append((handled, total))

    book = SimpleNamespace(id="book-1")
    result = await service._process_content_images(
        book, "chapter-1", content, "https://example.com/book/1", FakePlugin(),
        image_progress_cb=report,
    )

    assert peak > 1, "images were fetched one at a time"
    assert len(fetched) == 8
    assert result.count('/api/chapters/chapter-1/images/') == 8
    # The progress counter still advances for every image, exactly once each.
    assert [handled for handled, _ in progress] == list(range(1, 9))
    assert all(total == 8 for _, total in progress)


def test_last_book_diagnosis_appends_the_page_verdict():
    """A book that yields no chapters must say what the site answered."""
    from app.services.sync import _last_book_diagnosis

    plugin = SimpleNamespace(
        _book_page_diagnosis=(
            "https://www.yaoluku.com/book/54294",
            "页面已加载，目录容器 id=\"ul_all_chapters\" 是空的（站点可能对该出口 IP 限流）",
        )
    )
    hint = _last_book_diagnosis(plugin)

    assert "书页诊断" in hint
    assert "ul_all_chapters" in hint
    assert "限流" in hint

    # Nothing recorded, or a malformed record: no suffix, never an exception.
    assert _last_book_diagnosis(SimpleNamespace()) == ""
    assert _last_book_diagnosis(SimpleNamespace(_book_page_diagnosis=None)) == ""
    assert _last_book_diagnosis(SimpleNamespace(_book_page_diagnosis="oops")) == ""
    assert _last_book_diagnosis(SimpleNamespace(_book_page_diagnosis=("u", ""))) == ""


def test_empty_catalog_error_reports_what_the_site_answered():
    """A Cloudflare 520 must not look like a book source whose rules broke."""
    from app.services.sync import _last_explore_diagnosis

    plugin = SimpleNamespace(
        _explore_page_diagnostics={
            "https://www.yaoluku.com/sort/1/": (
                "bytes=7095 title='yaoluku.com | 520: Web server is "
                "returning an unknown error' text='520 ...'"
            )
        }
    )
    hint = _last_explore_diagnosis(plugin)

    assert "https://www.yaoluku.com/sort/1/" in hint
    assert "520" in hint
    assert _last_explore_diagnosis(SimpleNamespace()) == ""
    assert _last_explore_diagnosis(SimpleNamespace(_explore_page_diagnostics={})) == ""


def test_clean_sync_tags_drops_title_and_author_fragments():
    tags = {
        "官路之谁与争锋(卷帘西风666)",
        "卷帘西风666",
        "官路之谁与争锋最新章节",
        "仙侠武侠",
    }

    result = SyncService._clean_sync_tags(
        tags,
        title="官路之谁与争锋",
        author="卷帘西风666",
    )

    assert result == ["仙侠武侠"]


def test_chapter_concurrency_uses_env_override():
    from app.core.config import settings

    with (
        patch.object(settings, "SYNC_IGNORE_RATE_LIMIT", True),
        patch.object(settings, "SYNC_CHAPTER_CONCURRENCY", 9),
    ):
        assert SyncService._chapter_concurrency({"concurrentRate": "2000"}) == 9


def test_chapter_concurrency_serialises_a_throttled_source():
    """A configured 拉取间隔 already lets one request through at a time."""
    # Without a note the source's 3/1000 window allows three at once ...
    assert SyncService._chapter_concurrency({"concurrentRate": "3/1000"}) == 3
    # ... but a per-source interval must not park nine tasks on the limiter.
    assert SyncService._chapter_concurrency({"concurrentRate": "3/1000"}, 60) == 1
    # 0 means "explicitly unthrottled", so the source's own rate still applies.
    assert SyncService._chapter_concurrency({"concurrentRate": "3/1000"}, 0) == 3


def test_source_plugin_applies_the_configured_interval():
    db = _mock_db()
    service = SyncService(db)
    plugin = SimpleNamespace(set_request_interval_seconds=MagicMock())
    source = SimpleNamespace(
        id="yuedu_abc",
        plugin_name="yuedu",
        config={"bookSourceUrl": "https://example.com"},
        sync_interval_seconds=60,
    )

    with patch("app.services.sync.get_plugin", return_value=plugin) as getter:
        assert service._source_plugin(source) is plugin

    getter.assert_called_once_with("yuedu", config=source.config)
    plugin.set_request_interval_seconds.assert_called_once_with(60)


def test_source_plugin_still_works_without_the_interval_column():
    """Plugins/rows without a request-interval hook must not break a sync."""
    db = _mock_db()
    service = SyncService(db)
    plugin = SimpleNamespace()
    source = SimpleNamespace(
        id="local_1",
        plugin_name="local_markdown",
        config=None,
    )

    with patch("app.services.sync.get_plugin", return_value=plugin):
        assert service._source_plugin(source) is plugin


def test_strip_content_images_removes_html_and_markdown_images():
    content = (
        '开头 <img src="/api/chapters/c1/images/a.jpg" alt="a"> 中间 '
        "![b](https://example.com/b.jpg) 结尾"
    )

    cleaned = SyncService._strip_content_images(content)

    assert "<img" not in cleaned
    assert "![b]" not in cleaned
    assert "开头" in cleaned
    assert "中间" in cleaned
    assert "结尾" in cleaned


@pytest.mark.asyncio
async def test_process_content_images_downloads_and_rewrites_references():
    db = _mock_db()
    storage = MagicMock()
    storage.save_chapter_image.return_value = "book-1/images/abc.jpg"
    service = SyncService(db, storage=storage)
    plugin = SimpleNamespace(
        fetch_content_image=AsyncMock(return_value=(b"\xff\xd8\xff", "image/jpeg")),
    )
    content = (
        '文字 ![图一](https://example.com/a.jpg) 继续 '
        '<img data-src="https://example.com/b.jpg" alt="图二"> 结尾'
    )

    result = await service._process_content_images(
        SimpleNamespace(id="book-1"),
        "chapter-1",
        content,
        "https://example.com/read/1.html",
        plugin,
    )

    assert result.count("/api/chapters/chapter-1/images/abc.jpg") == 2
    assert plugin.fetch_content_image.await_count == 2
    assert storage.save_chapter_image.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [0, 7])
async def test_long_album_localises_images_in_order_with_bounded_workers(tmp_path, monkeypatch, cap):
    from app.core.config import settings
    from app.services.storage import BookStorage
    from bs4 import BeautifulSoup

    storage = BookStorage(root=str(tmp_path))
    service = SyncService(_mock_db(), storage=storage)
    count = 530
    content = "\n".join(f"![{n}](/images/{n}.jpg)" for n in range(count))
    content += '\n<img src="/images/0.jpg" alt="repeat">'
    # HTML refs are processed first under a user-specified positive cap.
    monkeypatch.setattr(settings, "MAX_CONTENT_IMAGES_PER_CHAPTER", cap)
    monkeypatch.setattr(settings, "SYNC_IMAGE_CONCURRENCY", 3)
    active = peak = 0
    downloaded = []

    async def fetch(url, *, referer):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        downloaded.append(url)
        await asyncio.sleep(0)
        active -= 1
        return url.encode(), "image/jpeg"

    result = await service._process_content_images(
        SimpleNamespace(id="book"), "ch", content, "https://example.test/ch",
        SimpleNamespace(fetch_content_image=fetch),
    )
    expected = cap - 1 if cap else count
    urls = [f"https://example.test/images/{n}.jpg" for n in range(expected)]
    assert sorted(downloaded) == sorted(urls)
    assert 1 <= peak <= 3
    tags = BeautifulSoup(result, "lxml").find_all("img")
    assert [t["alt"] for t in tags] == [str(n) for n in range(expected)] + ["repeat"]
    for tag, url in zip(tags, [*urls, urls[0]]):
        assert tag["src"].startswith("/api/chapters/ch/images/")
        file = storage.chapter_image_path("book", tag["src"].rsplit("/", 1)[1])
        assert file.read_bytes() == url.encode()


@pytest.mark.asyncio
async def test_process_content_images_keeps_remote_url_when_download_fails():
    db = _mock_db()
    service = SyncService(db, storage=MagicMock())
    plugin = SimpleNamespace(
        fetch_content_image=AsyncMock(return_value=None),
    )
    content = "![图](https://example.com/a.jpg)"

    result = await service._process_content_images(
        SimpleNamespace(id="book-1"),
        "chapter-1",
        content,
        "https://example.com/read/1.html",
        plugin,
    )

    assert '<img src="https://example.com/a.jpg"' in result
    assert "/api/chapters/chapter-1/images/" not in result


@pytest.mark.asyncio
async def test_process_content_images_reports_progress_for_every_image():
    """An album chapter is the only progress a task makes for hours.

    The crawl queue's stall watchdog reads the counters this reports, so without
    them a task on its 400th image looks identical to one that stopped an hour
    ago (both online gallery kills on 2026-09-22 worked that way).
    """
    db = _mock_db()
    storage = MagicMock()
    storage.save_chapter_image.return_value = "book-1/images/abc.jpg"
    service = SyncService(db, storage=storage)
    plugin = SimpleNamespace(
        fetch_content_image=AsyncMock(return_value=(b"\xff\xd8\xff", "image/jpeg")),
    )
    content = (
        "![a](https://example.com/a.jpg) ![b](https://example.com/b.jpg) "
        "![c](https://example.com/c.jpg)"
    )
    seen: list[tuple[int, int]] = []

    async def progress_cb(handled: int, total_images: int) -> None:
        seen.append((handled, total_images))

    await service._process_content_images(
        SimpleNamespace(id="book-1"),
        "chapter-1",
        content,
        "https://example.com/read/1.html",
        plugin,
        image_progress_cb=progress_cb,
    )

    assert seen == [(1, 3), (2, 3), (3, 3)]


@pytest.mark.asyncio
async def test_fetch_chapter_with_retry_forwards_page_progress_when_supported():
    chapter = SimpleNamespace(title="Chapter", url="https://example.com/1")
    page_counts: list[int] = []

    async def report_page_progress(pages_done: int) -> None:
        page_counts.append(pages_done)

    class ProgressPlugin:
        async def fetch_chapter_content(self, chapter):
            return "plain"

        async def fetch_chapter_content_with_progress(self, chapter, progress_cb):
            await progress_cb(7)
            return "paged"

    plugin = ProgressPlugin()

    result = await SyncService._fetch_chapter_with_retry(
        plugin,
        chapter,
        progress_cb=report_page_progress,
    )

    assert result == "paged"
    assert page_counts == [7]

    fallback_plugin = SimpleNamespace(
        fetch_chapter_content=AsyncMock(return_value="plain"),
    )
    fallback = await SyncService._fetch_chapter_with_retry(
        fallback_plugin,
        chapter,
        progress_cb=report_page_progress,
    )

    assert fallback == "plain"
    fallback_plugin.fetch_chapter_content.assert_awaited_once_with(chapter)


@pytest.mark.asyncio
async def test_process_content_images_reports_progress_while_fetches_fail():
    """Grinding through a dead image host is still progress, not a hang.

    The 2026-09-22 kills both happened on sources whose image host refused every
    request: the counter has to keep moving so the watchdog can tell that apart
    from a coroutine that will never come back.
    """
    db = _mock_db()
    service = SyncService(db, storage=MagicMock())
    plugin = SimpleNamespace(
        fetch_content_image=AsyncMock(return_value=None),
    )
    content = "![a](https://example.com/a.jpg) ![b](https://example.com/b.jpg)"
    seen: list[tuple[int, int]] = []

    async def progress_cb(handled: int, total_images: int) -> None:
        seen.append((handled, total_images))

    await service._process_content_images(
        SimpleNamespace(id="book-1"),
        "chapter-1",
        content,
        "https://example.com/read/1.html",
        plugin,
        image_progress_cb=progress_cb,
    )

    assert seen == [(1, 2), (2, 2)]


@pytest.mark.asyncio
async def test_save_tags_deduplicates_duplicate_names():
    db = _mock_db()
    db.scalars = AsyncMock(return_value=[])
    service = SyncService(db)

    repo = MagicMock()
    repo.ids_for_names = AsyncMock(return_value={"r18": "t1", "xuanhuan": "t2"})
    repo.link_books = AsyncMock()

    with patch("app.services.sync.TagRepository", return_value=repo):
        await service._save_tags("book1", ["r18", "R18", "xuanhuan", "r18"])

    repo.ids_for_names.assert_awaited_once_with({"r18", "xuanhuan"})
    repo.link_books.assert_awaited_once_with([("book1", "t1"), ("book1", "t2")])


def test_sync_thread_count_caps_at_legado_max():
    from app.core.config import settings, sync_thread_count

    with patch.object(settings, "SYNC_THREAD_COUNT", 32):
        assert sync_thread_count() == 9


def test_sync_source_concurrency_means_one_worker_per_source_by_default():
    """``SYNC_WORKER_CONCURRENCY <= 0`` must mean "no global cap".

    With the old default of 3, a fourth full-site task queued behind three
    multi-hour tasks (~4h online).  Legado gives every source its own worker and
    its own ``concurrentRate`` limiter, so sources sync independently.
    """
    from app.core.config import settings, sync_source_concurrency

    with patch.object(settings, "SYNC_WORKER_CONCURRENCY", 0):
        assert sync_source_concurrency() == 0
    with patch.object(settings, "SYNC_WORKER_CONCURRENCY", -1):
        assert sync_source_concurrency() == 0
    with patch.object(settings, "SYNC_WORKER_CONCURRENCY", 5):
        assert sync_source_concurrency() == 5


@pytest.mark.asyncio
async def test_find_same_title_books_filters_normalized_title():
    db = _mock_db()
    db.scalars.return_value = MagicMock()
    db.scalars.return_value.all.return_value = [
        Book(id="a", source_id="s1", title="《剑来》"),
        Book(id="b", source_id="s2", title=" 剑来 "),
        Book(id="c", source_id="s3", title="凡人修仙传"),
    ]
    service = SyncService(db)

    result = await service._find_same_title_books(
        Book(id="x", source_id="s0", title="剑来")
    )

    assert [b.id for b in result] == ["a", "b"]
    # Called once per global book sync, so the match has to happen in SQL:
    # normalising in Python loaded the whole books table every time.
    statement = db.scalars.call_args.args[0]
    assert "regexp_replace" in str(statement)


@pytest.mark.asyncio
async def test_sync_book_rejects_empty_remote_book():
    db = _mock_db()
    db.get.return_value = _source()

    remote_book = RemoteBook(
        source_book_id="33927.html",
        title=None,
        author=None,
        description=None,
        status=None,
        chapters=[],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book

    with patch("app.services.sync.get_plugin", return_value=plugin):
        service = SyncService(db)
        with pytest.raises(ValueError, match="no usable metadata/chapters"):
            await service.sync_book("src1", "https://example.com/novel/33927.html")


def test_empty_book_error_detection():
    """``no usable metadata`` is the deterministic rule-failure class."""
    assert SyncService._is_empty_book_error(
        ValueError("Book page returned no usable metadata/chapters: https://x")
    ) is True
    assert SyncService._is_empty_book_error(ValueError("boom")) is False


@pytest.mark.asyncio
async def test_discover_and_sync_all_skips_empty_books_without_aborting():
    """wn09's ``no usable metadata`` books must not abort the task.

    The failure is deterministic (the same page parses the same way), so 10+
    such books tripped ``SYNC_MAX_CONSECUTIVE_FAILURES`` and aborted the
    whole task with a misleading anti-crawl message (30 synced / 32 failed).
    They are now filtered like ``EmptyTocError``.
    """
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = [
        RemoteShelfBook(
            source_book_id=f"{i}.html",
            title=f"Book {i}",
            author="Author",
            url=f"https://example.com/{i}.html",
        )
        for i in range(5)
    ]

    fake_settings = SimpleNamespace(
        SYNC_BOOK_CONCURRENCY=1,
        SYNC_MAX_CONSECUTIVE_FAILURES=3,
        SYNC_BOOK_CONTINUOUS=False,
    )
    empty_error = ValueError("Book page returned no usable metadata/chapters")
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.settings", fake_settings),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(side_effect=empty_error),
        ),
    ):
        result = await SyncService(db).discover_and_sync_all("src1", max_pages=1)

    assert result["books_failed"] == 0
    assert result["books_filtered"] == 5
    assert result["books_synced"] == 0
    assert all(d.get("filtered") for d in result["details"])


@pytest.mark.asyncio
async def test_sync_book_survives_expired_orm_after_rollback():
    """A ``rollback()`` mid-sync must not surface as greenlet_spawn.

    ``categorize_book`` commits (expiring ``book``/``source``), and every
    chapter failure rolls back again.  Reading the expired instances
    afterwards raised ``MissingGreenlet`` and masked the real error -- the
    "Crawl task ... stopped: greenlet_spawn has not been called" failures.
    The post-commit path now only reads snapshots and explicit queries.
    """
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()
    db.scalar = AsyncMock(return_value=None)
    db.execute = AsyncMock(
        return_value=SimpleNamespace(all=lambda: []),
    )

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id="1",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
        ],
        tags=["remote"],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book
    plugin.fetch_content_image = AsyncMock(return_value=None)
    plugin.fetch_chapter_content = AsyncMock(return_value="content")

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_metadata = MagicMock()
    service.storage.write_chapter.return_value = ("path", "hash")

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(
            service,
            "_get_or_create_author",
            AsyncMock(return_value=MagicMock(id="author-1")),
        ),
        patch.object(
            service,
            "_get_or_create_book",
            AsyncMock(
                return_value=(
                    Book(id="book-1", title="Book", author_id="author-1", is_r18=False, hidden=False),
                    True,
                )
            ),
        ),
        patch.object(
            service,
            "_persist_cover",
            AsyncMock(return_value=None),
        ),
        patch.object(
            service,
            "_book_custom_tag_names",
            AsyncMock(return_value=[]),
        ),
        patch.object(service, "_find_same_title_books", AsyncMock(return_value=[])),
        patch.object(service, "_save_tags", AsyncMock()),
    ):
        result = await service.sync_book("src1", "https://example.com/book/1")

    assert result["created_chapters"] == 1


@pytest.mark.asyncio
async def test_persist_cover_downloads_and_saves_local_file():
    db = _mock_db()
    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.save_cover.return_value = "covers/book-1.jpg"
    book = Book(id="book-1")
    plugin = SimpleNamespace(
        fetch_cover=AsyncMock(return_value=(b"\xff\xd8\xff\xe0", "image/jpeg"))
    )
    remote_book = SimpleNamespace(cover_url="https://example.com/cover.jpg")

    remote_url = await service._persist_cover(book, plugin, remote_book)

    assert remote_url == "https://example.com/cover.jpg"
    assert book.cover == "covers/book-1.jpg"
    plugin.fetch_cover.assert_awaited_once_with("https://example.com/cover.jpg")
    service.storage.save_cover.assert_called_once_with("book-1", b"\xff\xd8\xff\xe0")


@pytest.mark.asyncio
async def test_persist_cover_falls_back_to_remote_url_when_fetch_fails():
    db = _mock_db()
    service = SyncService(db)
    service.storage = MagicMock()
    book = Book(id="book-1")
    plugin = SimpleNamespace(
        fetch_cover=AsyncMock(side_effect=RuntimeError("network down"))
    )
    remote_book = SimpleNamespace(cover_url="https://example.com/cover.jpg")

    remote_url = await service._persist_cover(book, plugin, remote_book)

    assert remote_url == "https://example.com/cover.jpg"
    assert book.cover == "https://example.com/cover.jpg"


@pytest.mark.asyncio
async def test_sync_book_continues_after_failed_chapter():
    db = _mock_db()
    db.get.return_value = _source()
    db.scalar.return_value = None
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id="1",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
            RemoteChapter(
                source_chapter_id="2",
                title="Chapter 2",
                url="https://example.com/book/2.html",
                chapter_number=2,
            ),
        ],
        tags=["tag1"],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book

    async def fake_fetch_chapter(chapter):
        if chapter.chapter_number == 1:
            raise RuntimeError("network down")
        return "content-2"

    plugin.fetch_chapter_content.side_effect = fake_fetch_chapter

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_metadata = MagicMock()
    service.storage.write_chapter.return_value = ("path", "hash")

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(service, "_save_tags", AsyncMock()),
        patch.object(service, "_find_same_title_books", AsyncMock(return_value=[])),
        patch.object(service, "_book_tag_names", AsyncMock(return_value=[])),
    ):
        result = await service.sync_book("src1", "https://example.com/book/1")

    assert result["created_chapters"] == 1
    assert result["skipped_chapters"] == 0
    assert len(result["failed_chapters"]) == 1
    assert result["failed_chapters"][0]["chapter_number"] == 1
    assert "network down" in result["failed_chapters"][0]["error"]


@pytest.mark.asyncio
async def test_sync_book_loads_existing_tags_without_lazy_load():
    db = _mock_db()
    db.get.return_value = _source()
    db.scalar.return_value = None
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id="1",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
        ],
        tags=["remote"],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book
    plugin.fetch_chapter_content.return_value = "content"

    class LazyTagBook(Book):
        @property
        def tag_names(self):
            raise MissingGreenlet(
                "greenlet_spawn has not been called; can't call await_only() here"
            )

    book = LazyTagBook(
        id="book-1",
        source_id="src1",
        source_book_id="https://example.com/book/1",
        title="Book",
    )

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_metadata = MagicMock()
    service.storage.write_chapter.return_value = ("path", "hash")

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(service, "_get_or_create_author", AsyncMock(return_value=MagicMock(id="author-1"))),
        patch.object(service, "_get_or_create_book", AsyncMock(return_value=(book, True))),
        patch.object(service, "_find_same_title_books", AsyncMock(return_value=[])),
        patch.object(service, "_book_tag_names", AsyncMock(return_value=["Book", "old"])),
        patch.object(service, "_save_tags", AsyncMock()),
    ):
        result = await service.sync_book("src1", "https://example.com/book/1")

        assert result["created_chapters"] == 1
        service._save_tags.assert_awaited_once_with(
            "book-1",
            ["all-ages", "remote"],
        )


@pytest.mark.asyncio
async def test_sync_book_does_not_rewrite_other_source_tags():
    db = _mock_db()
    db.get.return_value = _source()
    db.scalar.return_value = None
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id="1",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
        ],
        tags=["remote"],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book
    plugin.fetch_chapter_content.return_value = "content"

    book = Book(
        id="book-1",
        source_id="src1",
        source_book_id="https://example.com/book/1",
        title="Book",
        is_r18=False,
    )
    other_source_book = Book(
        id="book-2",
        source_id="src2",
        source_book_id="https://example.com/book/2",
        title="Book",
        is_r18=False,
    )

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_metadata = MagicMock()
    service.storage.write_chapter.return_value = ("path", "hash")

    async def fake_book_tag_names(book_id: str) -> list[str]:
        if book_id == "book-1":
            return ["Book", "old"]
        return ["other-old"]

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(
            service,
            "_get_or_create_author",
            AsyncMock(return_value=MagicMock(id="author-1")),
        ),
        patch.object(
            service,
            "_get_or_create_book",
            AsyncMock(return_value=(book, True)),
        ),
        patch.object(
            service,
            "_find_same_title_books",
            AsyncMock(return_value=[other_source_book]),
        ),
        patch.object(service, "_book_tag_names", side_effect=fake_book_tag_names),
        patch.object(service, "_save_tags", AsyncMock()),
    ):
        result = await service.sync_book("src1", "https://example.com/book/1")

        assert result["created_chapters"] == 1
        service._save_tags.assert_awaited_once_with(
            "book-1",
            ["all-ages", "remote"],
        )


def _book_sync_fixture(remote_tags: list[str]):
    """Shared setup for the tag-merge tests below."""
    db = _mock_db()
    db.get.return_value = _source()
    db.scalar.return_value = None
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id="1",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
        ],
        tags=list(remote_tags),
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book
    book = Book(
        id="book-1",
        source_id="src1",
        source_book_id="https://example.com/book/1",
        title="Book",
    )
    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_metadata = MagicMock()
    return db, plugin, book, service


@pytest.mark.asyncio
async def test_sync_book_replaces_stale_source_tags():
    """Re-syncing drops tags left behind by an earlier, buggy extraction.

    要撸小说 books previously ended up with the site's whole category menu
    (书库/完本/武侠/…) as tags.  The next sync must replace them with what the
    source actually reports instead of unioning forever.
    """
    db, plugin, book, service = _book_sync_fixture(["玄幻奇幻"])
    stored = ["玄幻奇幻", "玄幻", "都市", "武侠", "书库", "完本", "1" * 19]
    save_tags = AsyncMock()

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(
            service,
            "_get_or_create_author",
            AsyncMock(return_value=MagicMock(id="author-1")),
        ),
        patch.object(
            service,
            "_get_or_create_book",
            AsyncMock(return_value=(book, True)),
        ),
        patch.object(service, "_find_same_title_books", AsyncMock(return_value=[])),
        patch.object(service, "_book_tag_names", AsyncMock(return_value=stored)),
        patch.object(service, "_save_tags", save_tags),
    ):
        await service.sync_book("src1", "https://example.com/book/1")

    save_tags.assert_awaited_once_with(
        "book-1",
        ["all-ages", "玄幻奇幻"],
    )


@pytest.mark.asyncio
async def test_sync_book_keeps_stored_tags_when_source_has_none():
    """A parse that yields nothing must not wipe the book's existing tags."""
    db, plugin, book, service = _book_sync_fixture([])
    save_tags = AsyncMock()

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(
            service,
            "_get_or_create_author",
            AsyncMock(return_value=MagicMock(id="author-1")),
        ),
        patch.object(
            service,
            "_get_or_create_book",
            AsyncMock(return_value=(book, True)),
        ),
        patch.object(service, "_find_same_title_books", AsyncMock(return_value=[])),
        patch.object(
            service,
            "_book_tag_names",
            AsyncMock(return_value=["玄幻奇幻", "r18"]),
        ),
        patch.object(service, "_save_tags", save_tags),
    ):
        await service.sync_book("src1", "https://example.com/book/1")

    save_tags.assert_awaited_once_with(
        "book-1",
        ["all-ages", "玄幻奇幻"],
    )


@pytest.mark.asyncio
async def test_sync_book_reports_chapter_progress():
    db = _mock_db()
    db.get.return_value = _source()
    db.scalar.return_value = None
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id="1",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
            RemoteChapter(
                source_chapter_id="2",
                title="Chapter 2",
                url="https://example.com/book/2.html",
                chapter_number=2,
            ),
        ],
        tags=["remote"],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book
    plugin.fetch_chapter_content.return_value = "content"

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_metadata = MagicMock()
    service.storage.write_chapter.return_value = ("path", "hash")
    progress_cb = AsyncMock()

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(service, "_get_or_create_author", AsyncMock(return_value=MagicMock(id="author-1"))),
        patch.object(service, "_get_or_create_book", AsyncMock(return_value=(Book(id="book-1", title="Book", author_id="author-1", is_r18=False, hidden=False), True))),
        patch.object(service, "_find_same_title_books", AsyncMock(return_value=[])),
        patch.object(service, "_book_tag_names", AsyncMock(return_value=[])),
        patch.object(service, "_save_tags", AsyncMock()),
    ):
        result = await service.sync_book(
            "src1",
            "https://example.com/book/1",
            progress_cb=progress_cb,
        )

    assert result["created_chapters"] == 2
    assert [call.args[0]["created_chapters"] for call in progress_cb.await_args_list] == [0, 0, 2]
    last = progress_cb.await_args.args[0]
    assert last["created_chapters"] == 2
    assert last["total_chapters"] == 2


@pytest.mark.asyncio
async def test_sync_book_continues_after_database_error(monkeypatch):
    from app.core.config import settings as real_settings

    # One commit per chapter reproduces the failure mode this test is about: a
    # single chapter's write failing must not abort the book.
    monkeypatch.setattr(real_settings, "SYNC_CHAPTER_COMMIT_BATCH", 1, raising=False)

    db = _mock_db()
    db.get.return_value = _source()
    db.scalar.return_value = None
    db.rollback = AsyncMock()
    commit_calls = 0

    async def fake_commit():
        nonlocal commit_calls
        commit_calls += 1
        if commit_calls == 3:
            raise SQLAlchemyError("fk")

    db.commit = AsyncMock(side_effect=fake_commit)
    db.flush = AsyncMock()
    db.add = MagicMock()

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id="1",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
            RemoteChapter(
                source_chapter_id="2",
                title="Chapter 2",
                url="https://example.com/book/2.html",
                chapter_number=2,
            ),
            RemoteChapter(
                source_chapter_id="3",
                title="Chapter 3",
                url="https://example.com/book/3.html",
                chapter_number=3,
            ),
        ],
        tags=["remote"],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book
    plugin.fetch_chapter_content.return_value = "content"

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_metadata = MagicMock()
    service.storage.write_chapter.return_value = ("path", "hash")

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(service, "_get_or_create_author", AsyncMock(return_value=MagicMock(id="author-1"))),
        patch.object(service, "_get_or_create_book", AsyncMock(return_value=(Book(id="book-1", title="Book", author_id="author-1", is_r18=False, hidden=False), True))),
        patch.object(service, "_find_same_title_books", AsyncMock(return_value=[])),
        patch.object(service, "_book_tag_names", AsyncMock(return_value=[])),
        patch.object(service, "_save_tags", AsyncMock()),
    ):
        result = await service.sync_book("src1", "https://example.com/book/1")

    assert result["created_chapters"] == 2
    assert len(result["failed_chapters"]) == 1
    assert "fk" in result["failed_chapters"][0]["error"]
    assert plugin.fetch_chapter_content.await_count == 3


@pytest.mark.asyncio
async def test_sync_book_commits_chapter_rows_in_batches(monkeypatch):
    """Chapter rows are written in batches, not with one commit each.

    A commit is a WAL fsync; a 3 000-chapter book used to spend thousands of
    them on a 4-core NAS whose disk is also serving the crawler and the search
    index.  The batch flushes only at the boundary (and once at the end).
    """
    from app.core.config import settings as real_settings

    monkeypatch.setattr(real_settings, "SYNC_CHAPTER_COMMIT_BATCH", 25, raising=False)

    db = _mock_db()
    db.get.return_value = _source()
    db.scalar.return_value = None
    db.rollback = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id=str(n),
                title=f"Chapter {n}",
                url=f"https://example.com/book/{n}.html",
                chapter_number=n,
            )
            for n in (1, 2, 3)
        ],
        tags=["remote"],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book
    plugin.fetch_chapter_content.return_value = "content"

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_metadata = MagicMock()
    service.storage.write_chapter.return_value = ("path", "hash")
    flushes: list[int] = []

    async def spy(pending_index_docs, file_batch):
        flushes.append(len(pending_index_docs))
        pending_index_docs.clear()

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(service, "_get_or_create_author", AsyncMock(return_value=MagicMock(id="author-1"))),
        patch.object(service, "_get_or_create_book", AsyncMock(return_value=(Book(id="book-1", title="Book", author_id="author-1", is_r18=False, hidden=False), True))),
        patch.object(service, "_find_same_title_books", AsyncMock(return_value=[])),
        patch.object(service, "_book_tag_names", AsyncMock(return_value=[])),
        patch.object(service, "_save_tags", AsyncMock()),
        patch.object(service, "_flush_chapter_writes", spy),
    ):
        result = await service.sync_book("src1", "https://example.com/book/1")

    assert result["created_chapters"] == 3
    # Three chapters, one batch: the batch boundary never filled, so the only
    # flush is the final one.
    assert flushes == [3]


@pytest.mark.asyncio
async def test_reconcile_chapter_ids_upgrades_legacy_numeric_ids():
    legacy1 = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="1",
    )
    legacy2 = Chapter(
        id="c2",
        book_id="book-1",
        chapter_number=2,
        source_chapter_id="2",
    )
    db = AsyncMock()
    db.scalars = AsyncMock(
        return_value=SimpleNamespace(all=lambda: [legacy1, legacy2])
    )
    db.flush = AsyncMock()
    service = SyncService(db)

    result = await service._reconcile_chapter_ids(
        "book-1",
        [
            RemoteChapter(
                source_chapter_id="https://example.com/book/1.html",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
            RemoteChapter(
                source_chapter_id="https://example.com/book/2.html",
                title="Chapter 2",
                url="https://example.com/book/2.html",
                chapter_number=2,
            ),
        ],
    )

    assert result == set()  # The upgraded rows still need their missing files.
    assert legacy1.source_chapter_id == "https://example.com/book/1.html"
    assert legacy2.source_chapter_id == "https://example.com/book/2.html"
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_commit", [True, False], ids=["rollback-tail", "commit-tail"])
async def test_whole_book_refresh_keeps_reader_ids_and_accounts_for_every_file(tmp_path, fail_commit):
    from app.services.storage import BookStorage

    storage = BookStorage(str(tmp_path))
    db = _mock_db()
    source = _source()
    source.owner_id = "reader"
    book = Book(id="book", title="Book", author_id="author", source_id=source.id,
                source_book_id="https://example.com/b", kind="novel", is_r18=False)
    chapters = []
    remote = []
    for n in range(1, 4):
        path, digest = storage.write_chapter("Author", "Book", n, str(n), f"old {n}")
        url = f"https://example.com/b/{n}"
        chapters.append(Chapter(id=f"reader-id-{n}", book_id=book.id, chapter_number=n,
                                title=str(n), source_chapter_id=url, content_path=path, hash=digest))
        remote.append(RemoteChapter(url, str(n), url, n))
    rows = {ch.id: ch for ch in chapters}
    db.get.side_effect = lambda model, key, **kwargs: source if model is Source else rows[key]
    db.scalars.side_effect = lambda query: SimpleNamespace(
        all=lambda: chapters if query.column_descriptions[0]["expr"] is Chapter else []
    )
    def commit():
        if fail_commit and list(tmp_path.rglob("*.bak")):
            raise SQLAlchemyError("transaction rejected")

    db.commit.side_effect = commit
    plugin = AsyncMock()
    plugin.fetch_book.return_value = RemoteBook(book.source_book_id, book.title, "Author",
                                                None, None, remote)
    async def fetch(chapter):
        if chapter.chapter_number == 1:
            raise ValueError("source page is empty")
        return f"new {chapter.chapter_number}"

    plugin.fetch_chapter_content.side_effect = fetch
    service = SyncService(db, storage=storage)
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service") as index,
        patch("app.services.auto_categorize.AutoCategorizationService.categorize_book", AsyncMock(return_value=[])),
        patch.object(service, "_get_or_create_author", AsyncMock(return_value=Author(id="author", name="Author"))),
        patch.object(service, "_get_or_create_book", AsyncMock(return_value=(book, False))),
        patch.object(service, "_ensure_book_row", AsyncMock(return_value=True)),
        patch.object(service, "_save_tags", AsyncMock()),
        patch.object(service, "_invalidate_chapter_analysis", AsyncMock()) as invalidate,
    ):
        result = await service.sync_book(source.id, book.source_book_id, refetch_content=True)
    assert result["created_chapters"] == (0 if fail_commit else 2)
    assert {item["chapter_number"] for item in result["failed_chapters"]} == ({1, 2, 3} if fail_commit else {1})
    assert {call.args[0] for call in invalidate.await_args_list} == {"reader-id-2", "reader-id-3"}
    assert {call.args[0]["id"] for call in index.buffer_chapter.call_args_list} == (
        set() if fail_commit else {"reader-id-2", "reader-id-3"}
    )
    db.delete.assert_not_awaited()
    assert not list(tmp_path.rglob(".novelhub-*"))
    for ch in chapters:
        version = "old" if fail_commit or ch.chapter_number == 1 else "new"
        assert storage.read_chapter(ch.content_path).strip().endswith(f"{version} {ch.chapter_number}")


@pytest.mark.asyncio
async def test_image_cache_is_shared_by_chapters_and_repairs_html(tmp_path):
    from app.services.storage import BookStorage

    storage = BookStorage(str(tmp_path))
    service = SyncService(_mock_db(), storage=storage)
    book = SimpleNamespace(id="book", kind="novel")
    data = b"\xff\xd8\xffimage"
    plugin = SimpleNamespace(fetch_content_image=AsyncMock(return_value=(data, "image/jpeg")))
    async def localise(chapter_id):
        return await service._process_content_images(
            book, chapter_id, "![](/image.jpg)", "https://reader.test/book", plugin,
        )
    first = await localise("first")
    assert await localise("second") == first.replace("/first/", "/second/")
    plugin.fetch_content_image.assert_awaited_once()
    filename = storage.find_chapter_image(book.id, "https://reader.test/image.jpg")
    cached = tmp_path / filename
    cached.write_bytes(b"<!DOCTYPE html><title>Service unavailable</title>")
    assert await localise("first") == first
    assert cached.read_bytes() == data
    assert plugin.fetch_content_image.await_count == 2


@pytest.mark.asyncio
async def test_prose_avoids_library_scan_and_keeps_contextual_mentions():
    service = SyncService(_mock_db(), storage=MagicMock())
    prose = "他读到安全验证这一节，合上书，想起出门时忘了拿钥匙。"
    service.storage.read_chapter.return_value = "#章节\n\n" + prose
    chapter = Chapter(id="row", content_path="/old.md")
    assert service._stale_chapter_reason(chapter) == ""
    assert await service._cover_wall_hits(prose, "书名") == []
    service.db.scalars.assert_not_awaited()


@pytest.mark.asyncio
async def test_url_change_reuses_only_unambiguous_chapters_and_preserves_other_files():
    old = [Chapter(id=str(n), source_chapter_id=f"https://old.test/{n}", chapter_number=n,
                   title=title, content_path=f"{n}.md") for n, title in enumerate(
                       ["开篇", "番外", "番外"], start=1)]
    remote = [RemoteChapter(f"https://new.test/{n}", title, f"https://new.test/{n}", n)
              for n, title in enumerate(["开篇", "番外"], start=1)]
    db = _mock_db()
    db.scalars.return_value = SimpleNamespace(all=lambda: old)
    service = SyncService(db, storage=MagicMock())
    service.storage.read_chapter.return_value = "#章节\n\n" + "值得留存的旧正文。" * 5
    updates = {}
    ready = await service._reconcile_chapter_ids("book", remote, refresh_rows=updates)
    assert updates == {"https://new.test/1": "1"}
    assert not ready.intersection(ch.source_chapter_id for ch in remote)
    assert old[0].source_chapter_id == "https://old.test/1"
    db.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_chapter_ids_keeps_existing_urls():
    existing = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1.html",
    )
    db = AsyncMock()
    db.scalars = AsyncMock(
        return_value=SimpleNamespace(all=lambda: [existing])
    )
    db.flush = AsyncMock()
    service = SyncService(db)

    result = await service._reconcile_chapter_ids(
        "book-1",
        [
            RemoteChapter(
                source_chapter_id="https://example.com/book/1.html",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
        ],
    )

    assert result == set()  # Existing identity, missing body.
    assert existing.source_chapter_id == "https://example.com/book/1.html"


@pytest.mark.asyncio
async def test_reconcile_chapter_ids_drops_blank_junk_and_duplicate_chapters():
    blank = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1/a.html",
        title="第一章",
        content_path="/blank/000001.md",
    )
    junk = Chapter(
        id="c2",
        book_id="book-1",
        chapter_number=2,
        source_chapter_id="https://ads.example.com/?rf=1",
        title="电子魅魔",
        content_path="/junk/000002.md",
    )
    duplicate = Chapter(
        id="c3",
        book_id="book-1",
        chapter_number=3,
        source_chapter_id="https://example.com/book/1/0.html",
        title="第二章",
        content_path="/dup/000003.md",
    )
    real = Chapter(
        id="c4",
        book_id="book-1",
        chapter_number=4,
        source_chapter_id="https://example.com/book/1/b.html",
        title="第二章",
        content_path="/real/000004.md",
    )
    remote_chapters = [
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/a.html",
            title="第一章",
            url="https://example.com/book/1/a.html",
            chapter_number=1,
        ),
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/b.html",
            title="第二章",
            url="https://example.com/book/1/b.html",
            chapter_number=2,
        ),
    ]

    db = AsyncMock()
    db.scalars = AsyncMock(
        return_value=SimpleNamespace(all=lambda: [blank, junk, duplicate, real])
    )
    db.flush = AsyncMock()
    db.delete = AsyncMock()

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.read_chapter.side_effect = lambda path: {
        "/blank/000001.md": "#第一章\n\n",
        "/junk/000002.md": "some content",
        "/dup/000003.md": "#第二章\n\n",
        "/real/000004.md": "#第二章\n\n这是一段足够长的真实正文内容，用于确认章节不会被误删。",
    }.get(path, "")

    with patch("app.services.sync.search_service.update_chapter_numbers") as reindex:
        result = await service._reconcile_chapter_ids("book-1", remote_chapters)
    reindex.assert_called_once_with([{"id": "c4", "chapter_number": 2}])
    assert result == {"https://example.com/book/1/b.html"}
    assert {call.args[0].id for call in db.delete.await_args_list} == {"c2", "c3"}

@pytest.mark.asyncio
async def test_reconcile_chapter_ids_requests_repair_for_anti_bot_text():
    # A chapter that was saved from an anti-bot/captcha page must be treated
    # as junk so a re-sync refetches the real content.
    junk = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1/a.html",
        title="第一章",
        content_path="/junk/000001.md",
    )
    real = Chapter(
        id="c2",
        book_id="book-1",
        chapter_number=2,
        source_chapter_id="https://example.com/book/1/b.html",
        title="第二章",
        content_path="/real/000002.md",
    )
    remote_chapters = [
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/a.html",
            title="第一章",
            url="https://example.com/book/1/a.html",
            chapter_number=1,
        ),
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/b.html",
            title="第二章",
            url="https://example.com/book/1/b.html",
            chapter_number=2,
        ),
    ]

    db = AsyncMock()
    db.scalars = AsyncMock(
        return_value=SimpleNamespace(all=lambda: [junk, real])
    )
    db.flush = AsyncMock()
    db.delete = AsyncMock()

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.read_chapter.side_effect = lambda path: {
        "/junk/000001.md": (
            "#第一章\n\n真实内容第一段\n系统检测到您访问异常\n"
            "输入验证码后可继续访问\n输入验证码\n每一个搬山人的付出，都值得被珍视。"
        ),
        "/real/000002.md": "#第二章\n\n这是一段足够长的真实正文内容，用于确认章节不会被误删。",
    }.get(path, "")

    result = await service._reconcile_chapter_ids("book-1", remote_chapters)

    assert result == {"https://example.com/book/1/b.html"}
    db.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_reads_each_chapter_file_once(monkeypatch):
    """A routine re-sync must not read every chapter file twice.

    The health check read the file and then ``_chapter_file_is_ours`` read it
    again to hash it.  On the live library that is 718k chapters x 2 reads per
    full-site sync, on spinning disks.  The digest now comes from the text the
    check already holds.
    """
    from app.services.storage import chapter_markdown, text_digest

    healthy = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1/a.html",
        title="第一章",
        content_path="/real/000001.md",
    )
    text = chapter_markdown("第一章", "这是一段足够长的真实正文内容，用来通过健康检查。")
    healthy.hash = text_digest(text)
    remote_chapters = [
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/a.html",
            title="第一章",
            url="https://example.com/book/1/a.html",
            chapter_number=1,
        ),
    ]

    db = AsyncMock()
    db.scalars = AsyncMock(return_value=SimpleNamespace(all=lambda: [healthy]))
    db.flush = AsyncMock()
    db.delete = AsyncMock()

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.read_chapter = MagicMock(return_value=text)

    kept = await service._reconcile_chapter_ids("book-1", remote_chapters)

    assert kept == {"https://example.com/book/1/a.html"}
    assert service.storage.read_chapter.call_count == 1
    # The digest is derived from the text already in hand, never re-read.
    assert service.storage.chapter_digest.call_count == 0


@pytest.mark.asyncio
async def test_reconcile_does_not_scan_for_prose_when_every_chapter_has_text():
    """The whole-book "has prose" scan is lazy: healthy books never run it.

    It reads chapter files, and computing it up front made *every* sync of
    *every* book pay for a scan only an image-only chapter consults.
    """
    first = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1/a.html",
        title="第一章",
        content_path="/real/000001.md",
    )
    second = Chapter(
        id="c2",
        book_id="book-1",
        chapter_number=2,
        source_chapter_id="https://example.com/book/1/b.html",
        title="第二章",
        content_path="/real/000002.md",
    )
    remote_chapters = [
        RemoteChapter(
            source_chapter_id=f"https://example.com/book/1/{letter}.html",
            title=f"第{index}章",
            url=f"https://example.com/book/1/{letter}.html",
            chapter_number=index,
        )
        for index, letter in ((1, "a"), (2, "b"))
    ]
    bodies = {
        "/real/000001.md": "#第一章\n\n这是一段足够长的真实正文内容，用来通过健康检查。",
        "/real/000002.md": "#第二章\n\n这也是足够长的真实正文内容，同样通过健康检查。",
    }

    db = AsyncMock()
    db.scalars = AsyncMock(
        return_value=SimpleNamespace(all=lambda: [first, second])
    )
    db.flush = AsyncMock()
    db.delete = AsyncMock()

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.read_chapter = MagicMock(side_effect=lambda path: bodies[path])
    prose_scan = MagicMock(wraps=service._chapter_body_has_prose)
    service._chapter_body_has_prose = prose_scan

    kept = await service._reconcile_chapter_ids("book-1", remote_chapters)

    assert len(kept) == 2
    assert prose_scan.call_count == 0
    # One read per chapter: the health check hands its text to the digest check
    # instead of letting it read the file again.
    assert service.storage.read_chapter.call_count == 2


@pytest.mark.asyncio
async def test_reconcile_computes_the_prose_verdict_once_when_one_chapter_is_image_only():
    """The "does this book have prose" scan is memoised.

    It reads every chapter file, so a book with many gallery pages must pay for
    the verdict once, not once per chapter.
    """
    prose = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1/a.html",
        title="第一章",
        content_path="/real/000001.md",
    )
    gallery = Chapter(
        id="c2",
        book_id="book-1",
        chapter_number=2,
        source_chapter_id="https://example.com/book/1/b.html",
        title="第二章",
        content_path="/real/000002.md",
    )
    remote_chapters = [
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/a.html",
            title="第一章",
            url="https://example.com/book/1/a.html",
            chapter_number=1,
        ),
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/b.html",
            title="第二章",
            url="https://example.com/book/1/b.html",
            chapter_number=2,
        ),
    ]
    bodies = {
        "/real/000001.md": "#第一章\n\n这是一段足够长的真实正文内容，用来通过健康检查。",
        "/real/000002.md": "#第二章\n\n<img src=\"/api/chapters/c2/images/1.jpg\">",
    }

    db = AsyncMock()
    db.scalars = AsyncMock(
        return_value=SimpleNamespace(all=lambda: [prose, gallery])
    )
    db.flush = AsyncMock()
    db.delete = AsyncMock()

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.read_chapter = MagicMock(side_effect=lambda path: bodies[path])
    prose_scan = MagicMock(wraps=service._chapter_body_has_prose)
    service._chapter_body_has_prose = prose_scan

    kept = await service._reconcile_chapter_ids("book-1", remote_chapters)

    # An image-only page in a book whose other chapters hold prose is the old
    # junk page: it is dropped for a refetch (codex-handoff 58) ...
    assert kept == {"https://example.com/book/1/a.html"}
    # ... and the whole-book verdict it needed was computed exactly once.
    assert prose_scan.call_count == 1


@pytest.mark.asyncio
async def test_flush_chapter_writes_commits_before_indexing():
    """Documents reach the engine only after the rows that describe them.

    A search hit for a chapter the database does not have is a 404 in the
    reader, so the batch commit has to happen first; a failure propagates and
    the caller drops the documents.
    """
    order: list[str] = []
    db = AsyncMock()

    async def _commit() -> None:
        order.append("commit")

    db.commit = _commit
    service = SyncService(db)

    docs = [{"id": "c1"}, {"id": "c2"}]
    with patch(
        "app.services.sync.search_service.buffer_chapter",
        side_effect=lambda doc: order.append(f"index:{doc['id']}"),
    ), patch("app.services.sync.asyncio.to_thread", side_effect=_run_now):
        await service._flush_chapter_writes(docs)

    assert order == ["commit", "index:c1", "index:c2"]
    assert docs == []


@pytest.mark.asyncio
async def test_flush_chapter_writes_survives_an_indexing_failure():
    """A search-engine hiccup must not fail a book that is already saved.

    The rows are committed and the chapter files are on disk, so the index can
    catch up later; the older per-chapter ``buffer_chapter`` call landed in the
    chapter-failure handler *after* its commit, which reported a saved chapter
    as failed.
    """
    db = AsyncMock()
    service = SyncService(db)
    docs = [{"id": "c1"}, {"id": "c2"}]

    with patch(
        "app.services.sync.search_service.buffer_chapter",
        side_effect=RuntimeError("meili down"),
    ), patch("app.services.sync.asyncio.to_thread", side_effect=_run_now):
        await service._flush_chapter_writes(docs)

    assert db.commit.await_count == 1
    assert docs == []


@pytest.mark.asyncio
async def test_flush_chapter_writes_propagates_a_failed_commit():
    db = AsyncMock()
    db.commit = AsyncMock(side_effect=SQLAlchemyError("boom"))
    service = SyncService(db)
    docs = [{"id": "c1"}]

    with pytest.raises(SQLAlchemyError):
        await service._flush_chapter_writes(docs)

    # The caller clears these; what matters here is that nothing was indexed.
    assert service.db.commit.await_count == 1


async def _run_now(func, *args, **kwargs):
    """``asyncio.to_thread`` stand-in that runs inline (tests only)."""
    return func(*args, **kwargs)


@pytest.mark.asyncio
async def test_reconcile_chapter_ids_refetch_keeps_healthy_rows():
    """An explicit repair re-downloads chapters that look perfectly healthy.

    Stored text can be wrong in ways no check can see from the file alone --
    written by an older build from a page that was not the chapter, say -- so
    ``refetch_content`` has to refresh every chapter of the remote TOC, not only
    the ones that fail a health check.
    """
    healthy = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1/a.html",
        title="第一章",
        content_path="/real/000001.md",
    )
    remote_chapters = [
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/a.html",
            title="第一章",
            url="https://example.com/book/1/a.html",
            chapter_number=1,
        ),
    ]

    def _service() -> tuple[SyncService, AsyncMock]:
        db = AsyncMock()
        db.scalars = AsyncMock(
            return_value=SimpleNamespace(all=lambda: [healthy])
        )
        db.flush = AsyncMock()
        db.delete = AsyncMock()
        service = SyncService(db)
        service.storage = MagicMock()
        service.storage.read_chapter.return_value = (
            "#第一章\n\n这是一段足够长的真实正文内容，用于确认章节不会被误删。"
        )
        return service, db

    service, db = _service()
    kept = await service._reconcile_chapter_ids("book-1", remote_chapters)
    assert kept == {"https://example.com/book/1/a.html"}
    assert db.delete.await_count == 0

    service, db = _service()
    dropped = await service._reconcile_chapter_ids(
        "book-1",
        remote_chapters,
        refetch_content=True,
    )
    assert dropped == set()
    db.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconcile_chapter_ids_keeps_references_until_refresh():
    """A stale chapter cannot be deleted while a reader points at it.

    Re-syncing a book drops chapters that were saved from an anti-bot page so
    they can be fetched again.  When the user had read one of them, the
    ``reading_progress`` foreign key made the delete fail and the whole book
    sync with it (``ForeignKeyViolationError`` on 绅士漫画).
    """
    stale = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1/a.html",
        title="第一章",
        content_path="/stale/000001.md",
    )
    remote_chapters = [
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/a.html",
            title="第一章",
            url="https://example.com/book/1/a.html",
            chapter_number=1,
        ),
    ]
    db = AsyncMock()
    db.scalars = AsyncMock(return_value=SimpleNamespace(all=lambda: [stale]))
    db.flush = AsyncMock()
    db.delete = AsyncMock()

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.read_chapter.return_value = "#第一章\n\n"

    result = await service._reconcile_chapter_ids("book-1", remote_chapters)

    assert result == set()
    db.delete.assert_not_awaited()
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_chapter_has_real_content_rejects_anti_bot_text():
    db = AsyncMock()
    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.read_chapter.return_value = (
        "#第一章\n\n真实内容第一段\n输入验证码后可继续访问\n输入验证码"
    )
    chapter = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1/a.html",
        title="第一章",
        content_path="/x/000001.md",
    )
    assert service._chapter_has_real_content(chapter) is False

    service.storage.read_chapter.return_value = (
        "#第二章\n\n这是一段足够长的真实正文内容，用于确认章节不会被误删。"
    )
    assert service._chapter_has_real_content(chapter) is True


@pytest.mark.asyncio
async def test_image_only_chapter_is_real_content_but_bare_url_is_not():
    service = SyncService(AsyncMock())
    service.storage = MagicMock()
    chapter = Chapter(
        id="c-manga",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/photos-view-id-1.html",
        title="全话阅读",
        content_path="/x/000001.md",
    )

    service.storage.read_chapter.return_value = (
        "#全话阅读\n\n"
        "![](https://img.example/data/1/002.jpg?verify=2)\n"
        "![](https://img.example/data/1/003.jpg?verify=3)"
    )
    assert service._chapter_has_real_content(chapter) is True

    service.storage.read_chapter.return_value = (
        "#全话阅读\n\n"
        "https://img.example/data/1/002.jpg?verify=2"
    )
    assert service._chapter_has_real_content(chapter) is False


def test_image_only_chapter_is_junk_only_in_a_book_that_has_prose():
    """A gallery page is content in a comic, junk in a prose book.

    御宅屋 chapters were stored as a single ad/cover image plus a caption while
    every other chapter of those books was prose -- the page had answered
    without its body.  The same shape is a normal manga chapter, so the verdict
    depends on the book, not on the chapter alone.
    """
    service = SyncService(AsyncMock())
    service.storage = MagicMock()
    service.storage.read_chapter.return_value = (
        "#（01）\n\n![](https://img.example/static/search.png)"
    )
    chapter = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://yswhub.cc/read/65332/6972399.html",
        title="（01）",
        content_path="/x/000001.md",
    )

    assert service._stale_chapter_reason(chapter) == ""
    assert service._stale_chapter_reason(chapter, book_has_prose=True) == "image-only"


@pytest.mark.asyncio
async def test_reconcile_repairs_image_only_chapters_of_a_prose_book():
    prose = Chapter(
        id="c1",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1/a.html",
        title="第一章",
        content_path="/prose/000001.md",
    )
    gallery = Chapter(
        id="c2",
        book_id="book-1",
        chapter_number=2,
        source_chapter_id="https://example.com/book/1/b.html",
        title="第二章",
        content_path="/junk/000002.md",
    )
    remote_chapters = [
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/a.html",
            title="第一章",
            url="https://example.com/book/1/a.html",
            chapter_number=1,
        ),
        RemoteChapter(
            source_chapter_id="https://example.com/book/1/b.html",
            title="第二章",
            url="https://example.com/book/1/b.html",
            chapter_number=2,
        ),
    ]

    db = AsyncMock()
    db.scalars = AsyncMock(
        return_value=SimpleNamespace(all=lambda: [prose, gallery])
    )
    db.flush = AsyncMock()
    db.delete = AsyncMock()

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.read_chapter.side_effect = lambda path: {
        "/prose/000001.md": "#第一章\n\n这是一段足够长的真实正文内容，用于确认章节不会被误删。",
        "/junk/000002.md": "#第二章\n\n![](https://img.example/static/search.png)",
    }.get(path, "")

    repair_ids = set()
    kept = await service._reconcile_chapter_ids("book-1", remote_chapters, repair_ids=repair_ids)

    assert kept == {"https://example.com/book/1/a.html"}
    assert repair_ids == {gallery.source_chapter_id}
    db.delete.assert_not_awaited()



@pytest.mark.asyncio
async def test_chapter_without_storage_path_is_not_healthy():
    service = SyncService(AsyncMock())
    chapter = Chapter(
        id="c-empty",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1/a.html",
        title="第一章",
        content_path=None,
    )

    assert service._chapter_has_real_content(chapter) is False


@pytest.mark.asyncio
async def test_truncated_gallery_chapter_is_refetched():
    """A 12-image album chapter is the old cap, not a real end of the album."""
    service = SyncService(AsyncMock())
    service.storage = MagicMock()
    chapter = Chapter(
        id="c-manga",
        book_id="book-1",
        chapter_number=1,
        source_chapter_id="https://example.com/photos-view-id-1.html",
        title="全话阅读",
        content_path="/x/000001.md",
    )
    twelve = "#全话阅读\n\n" + "\n".join(
        f"![](https://img.example/data/1/{n:05d}.jpg?verify={n})"
        for n in range(2, 14)
    )

    service.storage.read_chapter.return_value = twelve
    assert service._is_truncated_gallery(chapter, gallery_size=12) is True

    # Not stale when the source declares no manifest page for this book...
    assert service._is_truncated_gallery(chapter, gallery_size=0) is False
    # ...or once the chapter holds more images than that manifest page.
    service.storage.read_chapter.return_value = twelve + (
        "\n![](https://img.example/data/1/00014.jpg?verify=14)"
    )
    assert service._is_truncated_gallery(chapter, gallery_size=12) is False
    # Text chapters are never treated as truncated albums.
    service.storage.read_chapter.return_value = "#第一章\n\n正文内容" + twelve
    assert service._is_truncated_gallery(chapter, gallery_size=12) is False


@pytest.mark.asyncio
async def test_ensure_book_row_restores_missing_book():
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    db.add = MagicMock()
    db.commit = AsyncMock()
    service = SyncService(db)

    ok = await service._ensure_book_row(
        "book-1",
        {
            "source_id": "src1",
            "author_id": "author-1",
            "source_book_id": "https://example.com/book/1",
            "title": "Book",
            "description": None,
            "status": None,
            "is_r18": False,
        },
    )

    assert ok is True
    db.add.assert_called_once()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_ensure_book_row_keeps_existing_book():
    db = AsyncMock()
    db.scalar = AsyncMock(return_value="book-1")
    db.add = MagicMock()
    db.commit = AsyncMock()
    service = SyncService(db)

    ok = await service._ensure_book_row("book-1", {"title": "Book"})

    assert ok is True
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_resync_chapter_updates_existing_row():
    chapter = Chapter(
        id="c1",
        book_id="b1",
        chapter_number=1,
        source_chapter_id="https://example.com/book/1.html",
        title="Chapter 1",
        content_path="/old/000001.md",
        hash="old-hash",
    )
    book = Book(
        id="b1",
        source_id="src1",
        source_book_id="https://example.com/book/1",
        title="Book",
        author_id="a1",
    )
    book.author = SimpleNamespace(name="Author")
    source = _source()
    db = _mock_db()
    db.get = AsyncMock(side_effect=[chapter, book, source])
    db.scalar = AsyncMock(return_value=None)
    db.commit = AsyncMock()

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id="https://example.com/book/1.html",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
        ],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book
    plugin.fetch_chapter_content.return_value = "new content"

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_chapter.return_value = ("/new/000001.md", "new-hash")

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service") as search_mock,
    ):
        result = await service.resync_chapter("c1")

    assert result["updated"] is True
    assert chapter.content_path == "/new/000001.md"
    assert chapter.hash == "new-hash"
    assert chapter.source_chapter_id == "https://example.com/book/1.html"
    search_mock.index_chapter.assert_called_once()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_resync_chapter_matches_legacy_id_by_number():
    chapter = Chapter(
        id="c1",
        book_id="b1",
        chapter_number=7,
        source_chapter_id="7",
        title="Chapter 7",
        content_path="/old/000007.md",
        hash="old-hash",
    )
    book = Book(
        id="b1",
        source_id="src1",
        source_book_id="https://example.com/book/1",
        title="Book",
        author_id="a1",
    )
    book.author = SimpleNamespace(name="Author")
    source = _source()
    db = _mock_db()
    db.get = AsyncMock(side_effect=[chapter, book, source])
    db.scalar = AsyncMock(return_value=None)
    db.commit = AsyncMock()

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id="https://example.com/book/7.html",
                title="Chapter 7",
                url="https://example.com/book/7.html",
                chapter_number=7,
            ),
        ],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book
    plugin.fetch_chapter_content.return_value = "fixed content"

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_chapter.return_value = ("/new/000007.md", "new-hash")

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
    ):
        result = await service.resync_chapter("c1")

    assert result["updated"] is True
    assert chapter.source_chapter_id == "https://example.com/book/7.html"
    assert chapter.content_path == "/new/000007.md"
    assert chapter.hash == "new-hash"


@pytest.mark.asyncio
async def test_sync_bookshelf_rolls_back_and_continues_after_failure():
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.fetch_bookshelf.return_value = [
        RemoteShelfBook(
            source_book_id="book-1.html",
            title="Book 1",
            author="Author",
            url="https://example.com/novel/book-1.html",
        ),
        RemoteShelfBook(
            source_book_id="book-2.html",
            title="Book 2",
            author="Author",
            url="https://example.com/novel/book-2.html",
        ),
    ]
    plugin.set_cookie = MagicMock()

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.load_source_cookie", AsyncMock(return_value="plain-cookie")),
        patch("app.services.sync.safe_decrypt_cookie", return_value="cookie"),
    ):
        service = SyncService(db)
        with patch.object(
            service,
            "sync_book",
            side_effect=[
                RuntimeError("boom"),
                {"book_id": "book-2", "created_chapters": 1, "skipped_chapters": 0},
            ],
        ) as sync_book_mock:
            result = await service.sync_bookshelf("src1")

    assert sync_book_mock.await_count == 2
    assert db.rollback.await_count == 1
    assert result["results"][0]["status"] == "failed"
    assert result["results"][1] == {
        "book_id": "book-2",
        "status": "ok",
        "created_chapters": 1,
        "skipped_chapters": 0,
        "failed_chapters": [],
    }


@pytest.mark.asyncio
async def test_sync_bookshelf_skips_non_http_urls():
    db = _mock_db()
    db.get.return_value = _source()

    plugin = AsyncMock()
    plugin.fetch_bookshelf.return_value = [
        RemoteShelfBook(
            source_book_id="javascript:;",
            title="排行",
            author="Unknown",
            url="javascript:;",
        ),
        RemoteShelfBook(
            source_book_id="book-2.html",
            title="Book 2",
            author="Author",
            url="https://example.com/novel/book-2.html",
        ),
    ]
    plugin.set_cookie = MagicMock()

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.load_source_cookie", AsyncMock(return_value="plain-cookie")),
        patch("app.services.sync.safe_decrypt_cookie", return_value="cookie"),
    ):
        service = SyncService(db)
        with patch.object(
            service,
            "sync_book",
            return_value={"book_id": "book-2", "created_chapters": 1, "skipped_chapters": 0},
        ) as sync_book_mock:
            result = await service.sync_bookshelf("src1")

    assert sync_book_mock.await_count == 1
    assert result["results"][0]["status"] == "skipped"
    assert result["results"][0]["error"] == "Unsupported URL"
    assert result["results"][1]["status"] == "ok"


@pytest.mark.asyncio
async def test_discover_and_sync_all_dedupes_and_stops_on_empty():
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.side_effect = [
        [
            RemoteShelfBook(
                source_book_id="a.html",
                title="A",
                author="Author",
                url="https://example.com/a.html",
            ),
            RemoteShelfBook(
                source_book_id="b.html",
                title="B",
                author="Author",
                url="https://example.com/b.html",
            ),
        ],
        [
            RemoteShelfBook(
                source_book_id="b.html",
                title="B",
                author="Author",
                url="https://example.com/b.html",
            ),
            RemoteShelfBook(
                source_book_id="c.html",
                title="C",
                author="Author",
                url="https://example.com/c.html",
            ),
        ],
        [],
    ]

    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=_mock_db())
    session.__aexit__ = AsyncMock(return_value=False)
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.SessionLocal", return_value=session),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(return_value={"book_id": "x", "created_chapters": 2, "skipped_chapters": 1}),
        ) as sync_book_mock,
    ):
        service = SyncService(db)
        result = await service.discover_and_sync_all("src1", max_pages=10)

    assert sync_book_mock.await_count == 3
    assert result["pages_checked"] == 2
    assert result["books_found"] == 3
    assert result["books_synced"] == 3
    assert result["chapters_created"] == 6
    assert result["chapters_skipped"] == 3


@pytest.mark.asyncio
async def test_discover_and_sync_all_empty_catalog_with_known_books_is_retryable():
    """An empty catalog for a source that already has books is a hiccup.

    要撸小说 answered every category page with HTTP 200 and nothing to parse
    right after the proxy dropped connections; the retry attempt then failed
    the task with the misleading "书源未返回可同步的书籍" message.
    """
    db = _mock_db()
    db.get.return_value = _source()
    # Only "does this source already have books?" reaches ``db.scalar`` now --
    # the stored Cookie is read by ``load_source_cookie`` on its own session.
    db.scalar.return_value = "book-id"

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = []

    with patch("app.services.sync.get_plugin", return_value=plugin):
        with pytest.raises(RuntimeError) as excinfo:
            await SyncService(db).discover_and_sync_all("src1", max_pages=10)

    assert "网络" in str(excinfo.value)
    from app.services.crawl_runner import _is_transient_task_error

    assert _is_transient_task_error(excinfo.value) is True


@pytest.mark.asyncio
async def test_discover_and_sync_all_empty_catalog_without_books_still_fails():
    """A brand new source with an empty catalog keeps the actionable error."""
    db = _mock_db()
    db.get.return_value = _source()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = []

    with patch("app.services.sync.get_plugin", return_value=plugin):
        with pytest.raises(ValueError, match="未返回可同步的书籍"):
            await SyncService(db).discover_and_sync_all("src1", max_pages=10)


@pytest.mark.asyncio
async def test_discover_and_sync_all_keeps_books_when_a_later_page_breaks():
    """A catalog page that breaks mid-run must not discard the work already done.

    Icu (hq555) synced 244 books over nine hours, then its JS explore rule
    answered nothing on the next page (the site started demanding verification)
    and the whole task was reported as "该书的发现规则是 Legado JS 脚本…当前环境
    无法执行" -- although the same script had just worked 244 times.  The books
    were in the library while the task said failed, which is what the user saw.
    """
    from app.crawler.base import RemoteShelfBook

    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.side_effect = [
        [
            RemoteShelfBook(
                source_book_id="a.html", title="A", author="Author",
                url="https://example.com/a.html",
            ),
            RemoteShelfBook(
                source_book_id="b.html", title="B", author="Author",
                url="https://example.com/b.html",
            ),
        ],
        RuntimeError(
            "该书源的发现规则是 Legado JS 脚本（<js>/@js:），当前环境无法执行"
        ),
    ]

    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=_mock_db())
    session.__aexit__ = AsyncMock(return_value=False)
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.SessionLocal", return_value=session),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(return_value={"book_id": "x", "created_chapters": 2, "skipped_chapters": 1}),
        ),
    ):
        result = await SyncService(db).discover_and_sync_all("src1", max_pages=10)

    assert result["books_synced"] == 2
    assert result["chapters_created"] == 4
    assert "第 2 页" in result["discovery_error"]
    # The run is over; reporting it as unfinished would re-queue it forever.
    assert result["done"] is True


@pytest.mark.asyncio
async def test_discover_and_sync_all_first_page_break_with_library_is_retryable():
    """A first-page failure must not be reported as a completed empty sync."""
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.side_effect = RuntimeError("ConnectError")

    with patch("app.services.sync.get_plugin", return_value=plugin):
        with pytest.raises(RuntimeError, match="ConnectError") as excinfo:
            await SyncService(db).discover_and_sync_all("src1", max_pages=10)

    from app.services.crawl_runner import _is_transient_task_error

    assert _is_transient_task_error(excinfo.value) is True


@pytest.mark.asyncio
async def test_discover_and_sync_all_first_page_break_without_library_still_fails():
    """A brand new source whose first page never answers keeps failing loudly."""
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.side_effect = RuntimeError("该书源的发现规则是 ...")

    with patch("app.services.sync.get_plugin", return_value=plugin):
        with pytest.raises(RuntimeError, match="发现规则"):
            await SyncService(db).discover_and_sync_all("src1", max_pages=10)


@pytest.mark.asyncio
async def test_js_explore_that_returns_nothing_no_longer_claims_it_cannot_run():
    """The JS rule runs; an empty result means the site, not the environment.

    The old message ("当前环境无法执行") sent the user looking for a different
    source, while the actual cause was the site asking for verification after
    hundreds of successful pages.
    """
    source = _source()
    source.config = {"exploreUrl": "<js>return '';</js>"}
    db = _mock_db()
    db.get.return_value = source
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = []

    with patch("app.services.sync.get_plugin", return_value=plugin):
        with pytest.raises(ValueError, match="发现规则是 Legado JS 脚本") as excinfo:
            await SyncService(db).discover_and_sync_all("src1", max_pages=10)

    assert "当前环境无法执行" not in str(excinfo.value)
    assert "人机验证" in str(excinfo.value)


@pytest.mark.asyncio
async def test_discover_and_sync_all_resume_past_page_budget_completes():
    """Resuming past ``max_pages`` is "already done", not "no books"."""
    db = _mock_db()
    db.get.return_value = _source()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = []

    with patch("app.services.sync.get_plugin", return_value=plugin):
        result = await SyncService(db).discover_and_sync_all(
            "src1",
            max_pages=3,
            start_page=4,
        )

    assert result["done"] is True
    assert result["books_found"] == 0
    assert result["next_page"] == 4
    plugin.discover_books.assert_not_awaited()


@pytest.mark.asyncio
async def test_discover_and_sync_all_counts_filtered_books_without_failure():
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()
    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = [
        RemoteShelfBook(
            source_book_id="bl.html",
            title="Filtered",
            author="Author",
            url="https://example.com/bl.html",
            tags=["BL"],
        )
    ]

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(return_value={
                "filtered": True,
                "filter_type": "tag",
                "filter_value": "BL",
                "title": "Filtered",
                "author": "Author",
            }),
        ),
    ):
        result = await SyncService(db).discover_and_sync_all(
            "src1",
            max_pages=1,
            exclude_tags=["BL"],
        )

    assert result["books_filtered"] == 1
    assert result["books_synced"] == 0
    assert result["books_failed"] == 0


@pytest.mark.asyncio
async def test_discover_and_sync_all_skips_empty_toc_books_instead_of_aborting():
    """A stale source TOC must not abort a whole full-site run.

    御宅屋 (yswhub.cc) has books with no chapters at all; counting each of them
    as a failure tripped ``SYNC_MAX_CONSECUTIVE_FAILURES`` and killed the task.
    They are reported as filtered/skipped with the reason instead.
    """
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = [
        RemoteShelfBook(
            source_book_id=f"{i}.html",
            title=f"Book {i}",
            author="Author",
            url=f"https://example.com/{i}.html",
        )
        for i in range(4)
    ]

    fake_settings = SimpleNamespace(
        SYNC_BOOK_CONCURRENCY=1,
        SYNC_MAX_CONSECUTIVE_FAILURES=2,
        SYNC_BOOK_CONTINUOUS=False,
    )
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.settings", fake_settings),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(side_effect=EmptyTocError("书源目录规则已失效：目录页没有章节")),
        ),
    ):
        result = await SyncService(db).discover_and_sync_all("src1", max_pages=1)

    assert result["books_filtered"] == 4
    assert result["books_failed"] == 0
    assert result["books_synced"] == 0
    assert all(detail.get("filtered") for detail in result["details"])
    assert all(detail.get("filter_type") == "目录" for detail in result["details"])


@pytest.mark.asyncio
async def test_discover_and_sync_all_unlimited_continues_until_empty():
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.side_effect = [
        [
            RemoteShelfBook(
                source_book_id="1.html",
                title="1",
                author="Author",
                url="https://example.com/1.html",
            )
        ],
        [
            RemoteShelfBook(
                source_book_id="2.html",
                title="2",
                author="Author",
                url="https://example.com/2.html",
            )
        ],
        [
            RemoteShelfBook(
                source_book_id="3.html",
                title="3",
                author="Author",
                url="https://example.com/3.html",
            )
        ],
        [
            RemoteShelfBook(
                source_book_id="4.html",
                title="4",
                author="Author",
                url="https://example.com/4.html",
            )
        ],
        [],
    ]

    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=_mock_db())
    session.__aexit__ = AsyncMock(return_value=False)
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.SessionLocal", return_value=session),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(return_value={"book_id": "x", "created_chapters": 1, "skipped_chapters": 0}),
        ) as sync_book_mock,
    ):
        service = SyncService(db)
        result = await service.discover_and_sync_all("src1", max_pages=0)

    assert sync_book_mock.await_count == 4
    assert result["pages_checked"] == 4
    assert result["books_found"] == 4
    assert result["next_page"] == 5


@pytest.mark.asyncio
async def test_discover_and_sync_all_aborts_after_too_many_consecutive_failures():
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = [
        RemoteShelfBook(
            source_book_id=f"{i}.html",
            title=f"Book {i}",
            author="Author",
            url=f"https://example.com/{i}.html",
        )
        for i in range(3)
    ]

    fake_settings = SimpleNamespace(
        SYNC_BOOK_CONCURRENCY=1,
        SYNC_MAX_CONSECUTIVE_FAILURES=3,
        SYNC_BOOK_CONTINUOUS=False,
    )
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.settings", fake_settings),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(side_effect=ValueError("boom")),
        ),
    ):
        with pytest.raises(ValueError, match="连续失败超过"):
            await SyncService(db).discover_and_sync_all("src1", max_pages=1)


@pytest.mark.asyncio
async def test_discover_and_sync_all_transient_failures_stay_retryable():
    """A burst of Cloudflare 5xx pages is a site hiccup, not a captcha gate.

    Counting them as "consecutive failures" aborted a healthy run with a
    misleading anti-crawl message; the task now ends with a transient error so
    the crawl task retries it later instead.
    """
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = [
        RemoteShelfBook(
            source_book_id=f"{i}.html",
            title=f"Book {i}",
            author="Author",
            url=f"https://example.com/{i}.html",
        )
        for i in range(4)
    ]

    fake_settings = SimpleNamespace(
        SYNC_BOOK_CONCURRENCY=1,
        SYNC_MAX_CONSECUTIVE_FAILURES=3,
        SYNC_BOOK_CONTINUOUS=False,
    )
    upstream_error = RuntimeError(
        "Upstream server returned a transient 5xx error page "
        "(Cloudflare/520 etc.): https://example.com/1.html"
    )
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.settings", fake_settings),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(side_effect=upstream_error),
        ),
    ):
        with pytest.raises(RuntimeError, match="网络错误"):
            await SyncService(db).discover_and_sync_all("src1", max_pages=1)


@pytest.mark.asyncio
async def test_discover_and_sync_all_page_batch_requeues():
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.side_effect = [
        [
            RemoteShelfBook(
                source_book_id="1.html",
                title="1",
                author="Author",
                url="https://example.com/1.html",
            ),
            RemoteShelfBook(
                source_book_id="2.html",
                title="2",
                author="Author",
                url="https://example.com/2.html",
            ),
        ],
        [
            RemoteShelfBook(
                source_book_id="3.html",
                title="3",
                author="Author",
                url="https://example.com/3.html",
            ),
        ],
    ]

    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=_mock_db())
    session.__aexit__ = AsyncMock(return_value=False)
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.SessionLocal", return_value=session),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(return_value={"book_id": "x", "created_chapters": 1, "skipped_chapters": 0}),
        ),
    ):
        service = SyncService(db)
        result = await service.discover_and_sync_all(
            "src1",
            max_pages=10,
            page_batch_size=1,
        )

    assert result["pages_checked"] == 1
    assert result["books_found"] == 2
    assert result["done"] is False
    assert result["next_page"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [None, SyncPaused, asyncio.CancelledError])
async def test_crawl_page_drains_committed_documents_on_exit(stop):
    from app.services.search import SearchService

    db = _mock_db()
    db.get.return_value = _source()
    engine = SearchService()
    engine._ensured.update({"books", "chapters"})
    engine.client = MagicMock()
    engine.client.index.return_value.get_documents.return_value.results = []
    plugin = AsyncMock()
    plugin.discover_books.return_value = [
        RemoteShelfBook(source_book_id=str(i), title=str(i), author="A", url=f"https://example.com/{i}")
        for i in range(20)
    ]
    parent = SyncService(db)
    batches = []
    page_owner = asyncio.current_task()

    async def save_one(worker, source_id, url, **kwargs):
        key = url.rsplit("/", 1)[1]
        batch = worker._index_batch
        batches.append(batch)
        doc = dict(id=key, title=key, author="A", source_id=source_id, is_r18=False,
                   tags=["推理"], category_names=[], kind="novel")
        await batch.book(doc)
        await worker._flush_chapter_writes([dict(id=key, book_id=key, title="一", content="正文")])
        await batch.reconcile(doc)
        if key == "2":
            if stop is asyncio.CancelledError:
                page_owner.cancel()
                await asyncio.Event().wait()
            if stop:
                raise stop()
        return {"book_id": key, "created_chapters": 1, "skipped_chapters": 0}

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.SessionLocal", return_value=AsyncMock()),
        patch("app.services.sync.search_service", engine),
        patch.object(SyncService, "sync_book", save_one),
        patch.object(engine, "_add_documents") as submit,
    ):
        if stop:
            with pytest.raises(stop):
                await parent.discover_and_sync_all("src1", max_pages=1, book_concurrency=1)
        else:
            result = await parent.discover_and_sync_all("src1", max_pages=1, book_concurrency=3)
            assert result["books_synced"] == 20
    assert parent._index_batch is None
    assert len(set(batches)) == 1
    assert submit.call_count == 2
    assert [c.args[0] for c in submit.call_args_list] == ["books", "chapters"]
    books, chapters = [c.args[1] for c in submit.call_args_list]
    expected = {str(i) for i in range(3 if stop else 20)}
    assert {doc["id"] for doc in books} == {doc["id"] for doc in chapters} == expected
    assert all(doc["title_grams"] == ["一"] for doc in chapters)
    engine.client.index.return_value.get_documents.assert_called_once()


@pytest.mark.asyncio
async def test_catalog_batches_are_bounded_and_rollback_never_leaks_to_search():
    from app.services.crawl_index import CrawlIndexBatch

    search = MagicMock(CHAPTER_BUFFER_SIZE=3, BOOK_BUFFER_SIZE=100)
    batch = CrawlIndexBatch(search)
    db = _mock_db()
    service = SyncService(db, index_batch=batch)
    db.commit.side_effect = SQLAlchemyError("rollback")
    with pytest.raises(SQLAlchemyError):
        await service._flush_chapter_writes([{"id": "rolled-back"}])
    db.commit.side_effect = None
    await service._flush_chapter_writes([{"id": "0", "title": "旧"}])
    await service._flush_chapter_writes([{"id": str(i), "title": "新"} for i in range(7)])
    await batch.flush()
    await batch.close()
    blocks = [call.args[0] for call in search.index_chapters.call_args_list]
    assert [len(block) for block in blocks] == [3, 3, 1]
    assert [doc["id"] for block in blocks for doc in block] == [str(i) for i in range(7)]
    assert blocks[0][0]["title"] == "新"


@pytest.mark.asyncio
async def test_crawl_timer_submits_even_without_another_book_and_retries(monkeypatch):
    from app.services.crawl_index import CrawlIndexBatch

    monkeypatch.setattr(CrawlIndexBatch, "FLUSH_INTERVAL", 0.01)
    search = MagicMock(CHAPTER_BUFFER_SIZE=100, BOOK_BUFFER_SIZE=500)
    search.index_books.side_effect = [OSError("busy"), None]
    batch = CrawlIndexBatch(search)
    try:
        await batch.book({"id": "b"})
        async with asyncio.timeout(3):
            while search.index_books.call_count < 2:
                await asyncio.sleep(0.01)
    finally:
        await batch.close()
    assert [c.args[0] for c in search.index_books.call_args_list] == [[{"id": "b"}]] * 2


@pytest.mark.asyncio
async def test_queued_serial_book_has_a_separate_session_from_task_progress():
    db = _mock_db()
    db.get.return_value = _source()
    book_db = _mock_db()
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=book_db)
    session.__aexit__ = AsyncMock(return_value=False)
    plugin = AsyncMock()
    plugin.discover_books.return_value = [
        RemoteShelfBook(source_book_id="a", title="A", author="Author",
                        url="https://example.com/a")
    ]

    async def sync_book(service, source_id, url, **kwargs):
        assert service.db is book_db
        return {"book_id": "a", "created_chapters": 1, "skipped_chapters": 0}

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.SessionLocal", return_value=session),
        patch.object(SyncService, "sync_book", sync_book),
    ):
        result = await SyncService(db).discover_and_sync_all("src1", max_pages=1, book_concurrency=1)

    assert result["books_synced"] == 1
    session.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_discover_and_sync_all_starts_next_book_when_one_slot_frees():
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = [
        RemoteShelfBook(
            source_book_id="a.html",
            title="A",
            author="Author",
            url="https://example.com/a.html",
        ),
        RemoteShelfBook(
            source_book_id="b.html",
            title="B",
            author="Author",
            url="https://example.com/b.html",
        ),
        RemoteShelfBook(
            source_book_id="c.html",
            title="C",
            author="Author",
            url="https://example.com/c.html",
        ),
        RemoteShelfBook(
            source_book_id="d.html",
            title="D",
            author="Author",
            url="https://example.com/d.html",
        ),
    ]

    release_slow = asyncio.Event()
    fourth_started = asyncio.Event()
    starts: list[str] = []

    async def fake_sync_book(source_id: str, url: str, **kwargs):
        starts.append(url)
        if url.endswith("a.html"):
            await release_slow.wait()
        if url.endswith("d.html"):
            fourth_started.set()
        return {"book_id": url, "created_chapters": 1, "skipped_chapters": 0}

    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=_mock_db())
    session.__aexit__ = AsyncMock(return_value=False)
    from app.core.config import settings
    with (
        patch.object(settings, "SYNC_BOOK_CONTINUOUS", True),
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.SessionLocal", return_value=session),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(side_effect=fake_sync_book),
        ),
    ):
        service = SyncService(db)
        discover_task = asyncio.create_task(
            service.discover_and_sync_all("src1", max_pages=1)
        )
        await asyncio.wait_for(fourth_started.wait(), timeout=2)
        assert set(starts[:3]) == {
            "https://example.com/a.html",
            "https://example.com/b.html",
            "https://example.com/c.html",
        }
        assert starts[-1] == "https://example.com/d.html"
        release_slow.set()
        result = await asyncio.wait_for(discover_task, timeout=2)

    assert result["books_synced"] == 4


@pytest.mark.asyncio
async def test_discover_and_sync_all_batch_waits_for_full_batch_by_default():
    db = _mock_db()
    db.get.return_value = _source()
    db.rollback = AsyncMock()

    plugin = AsyncMock()
    plugin.set_cookie = MagicMock()
    plugin.discover_books.return_value = [
        RemoteShelfBook(
            source_book_id="a.html",
            title="A",
            author="Author",
            url="https://example.com/a.html",
        ),
        RemoteShelfBook(
            source_book_id="b.html",
            title="B",
            author="Author",
            url="https://example.com/b.html",
        ),
        RemoteShelfBook(
            source_book_id="c.html",
            title="C",
            author="Author",
            url="https://example.com/c.html",
        ),
        RemoteShelfBook(
            source_book_id="d.html",
            title="D",
            author="Author",
            url="https://example.com/d.html",
        ),
    ]

    release_slow = asyncio.Event()
    b_done = asyncio.Event()
    c_done = asyncio.Event()
    fourth_started = asyncio.Event()
    starts: list[str] = []

    async def fake_sync_book(source_id: str, url: str, **kwargs):
        starts.append(url)
        if url.endswith("a.html"):
            await release_slow.wait()
        elif url.endswith("b.html"):
            b_done.set()
        elif url.endswith("c.html"):
            c_done.set()
        elif url.endswith("d.html"):
            fourth_started.set()
        return {"book_id": url, "created_chapters": 1, "skipped_chapters": 0}

    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=_mock_db())
    session.__aexit__ = AsyncMock(return_value=False)
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.SessionLocal", return_value=session),
        patch.object(
            SyncService,
            "sync_book",
            AsyncMock(side_effect=fake_sync_book),
        ),
    ):
        service = SyncService(db)
        discover_task = asyncio.create_task(
            service.discover_and_sync_all("src1", max_pages=1)
        )
        await asyncio.wait_for(
            asyncio.gather(b_done.wait(), c_done.wait()),
            timeout=2,
        )
        await asyncio.sleep(0.05)
        assert "https://example.com/d.html" not in starts
        release_slow.set()
        await asyncio.wait_for(fourth_started.wait(), timeout=2)
        result = await asyncio.wait_for(discover_task, timeout=2)

    assert result["books_synced"] == 4
    assert len(starts) == 4


@pytest.mark.asyncio
async def test_sync_book_checkpoint_stops_before_next_chapter():
    db = _mock_db()
    db.get.return_value = _source()
    db.scalar.return_value = None
    db.rollback = AsyncMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.add = MagicMock()

    remote_book = RemoteBook(
        source_book_id="https://example.com/book/1",
        title="Book",
        author="Author",
        description=None,
        status=None,
        chapters=[
            RemoteChapter(
                source_chapter_id="1",
                title="Chapter 1",
                url="https://example.com/book/1.html",
                chapter_number=1,
            ),
            RemoteChapter(
                source_chapter_id="2",
                title="Chapter 2",
                url="https://example.com/book/2.html",
                chapter_number=2,
            ),
        ],
        tags=[],
    )
    plugin = AsyncMock()
    plugin.fetch_book.return_value = remote_book
    plugin.fetch_chapter_content.side_effect = ["content-1", "content-2"]

    service = SyncService(db)
    service.storage = MagicMock()
    service.storage.write_metadata = MagicMock()
    service.storage.write_chapter.return_value = ("path", "hash")

    checkpoint_calls = 0

    async def checkpoint() -> None:
        nonlocal checkpoint_calls
        checkpoint_calls += 1
        if checkpoint_calls >= 3:
            raise SyncPaused("paused")

    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(service, "_save_tags", AsyncMock()),
        patch.object(service, "_find_same_title_books", AsyncMock(return_value=[])),
        patch.object(service, "_book_tag_names", AsyncMock(return_value=[])),
    ):
        with pytest.raises(SyncPaused):
            await service.sync_book(
                "src1",
                "https://example.com/book/1",
                checkpoint_cb=checkpoint,
            )

    assert checkpoint_calls >= 3


@pytest.mark.asyncio
async def test_checkpoint_for_rate_limit_replays_only_unfinished_books():
    import time
    from app.core.transient import UpstreamBackoff

    db = _mock_db()
    db.get.return_value = _source()
    plugin = AsyncMock()
    page = [RemoteShelfBook(str(i), f"Book {i}", "Author", f"https://books.test/{i}")
            for i in range(3)]
    plugin.discover_books.return_value = page
    service = SyncService(db)
    saved = MagicMock()
    ok = {"book_id": "book", "created_chapters": 4}
    wait = UpstreamBackoff(429, "https://books.test", time.monotonic() + 300)
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.sync_book_concurrency", return_value=1),
        patch.object(service, "sync_book", AsyncMock(side_effect=[ok, wait, ok, ok])) as fetch,
    ):
        with pytest.raises(UpstreamBackoff):
            await service.discover_and_sync_all("src1", max_pages=1, backoff_cb=saved)
        snapshot, finished = saved.call_args.args
        assert (snapshot["books_found"], snapshot["books_synced"], snapshot["chapters_created"]) == (1, 1, 4)
        assert finished == [page[0].url]
        plugin.discover_books.return_value = list(reversed(page))
        resumed = await service.discover_and_sync_all("src1", max_pages=1,
                                                      start_page=snapshot["next_page"],
                                                      completed_page_urls=finished)
    assert resumed["books_found"] == resumed["books_synced"] == 2
    assert [call.args[1] for call in fetch.await_args_list] == [
        page[0].url, page[1].url, page[2].url, page[1].url,
    ]


@pytest.mark.asyncio
async def test_later_catalog_timeout_resumes_at_empty_last_page():
    import httpx

    db = _mock_db()
    db.get.return_value = _source()
    plugin = AsyncMock()
    plugin.discover_books.side_effect = [
        [RemoteShelfBook("1", "One", "Author", "https://books.test/one")],
        httpx.ReadTimeout(""), [],
    ]
    service = SyncService(db)
    saved = MagicMock()
    with patch("app.services.sync.get_plugin", return_value=plugin):
        with pytest.raises(httpx.ReadTimeout):
            await service.discover_and_sync_all("src1", sync=False, backoff_cb=saved)
        snapshot, completed = saved.call_args.args
        assert (snapshot["next_page"], snapshot["books_found"], completed) == (2, 1, [])
        result = await service.discover_and_sync_all("src1", sync=False, start_page=2)
    assert result["done"] and result["books_found"] == 0
    assert [call.kwargs["page"] for call in plugin.discover_books.await_args_list] == [1, 2, 2]


@pytest.mark.asyncio
async def test_chapter_retry_ignores_deterministic_failures_and_exhausted_http_budget():
    from app.core.transient import UpstreamStatusError
    for error in (ValueError("stale selector"), UpstreamStatusError(523, "https://books.test")):
        plugin = AsyncMock()
        plugin.fetch_chapter_content.side_effect = error
        with pytest.raises(type(error)):
            await SyncService._fetch_chapter_with_retry(plugin, object())
        plugin.fetch_chapter_content.assert_awaited_once()

@pytest.mark.asyncio
async def test_long_book_bounds_chapter_tasks_and_resets_block_streak_on_success():
    db = _mock_db()
    db.get.return_value = _source()
    db.add = MagicMock()
    chapters = [RemoteChapter(str(n), f"chapter {n}", f"https://long.test/{n}", n)
                for n in range(1, 101)]
    plugin = AsyncMock()
    plugin.fetch_book.return_value = RemoteBook("long", "Long", "Author", "", "", chapters)
    baseline = asyncio.all_tasks()
    task_counts = []

    async def fetch(chapter):
        task_counts.append(len(asyncio.all_tasks() - baseline))
        if chapter.chapter_number % 3 == 0:
            raise RuntimeError("Site returned an anti-bot/captcha page")
        return "正常章节正文"

    plugin.fetch_chapter_content.side_effect = fetch
    service = SyncService(db, storage=MagicMock())
    service.storage.write_chapter.return_value = ("saved", "hash")
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service"),
        patch("app.services.auto_categorize.AutoCategorizationService"),
        patch.object(service, "_save_tags", AsyncMock()),
        patch.object(service, "_chapter_concurrency", return_value=1),
        patch.object(service, "_find_same_title_books", AsyncMock(return_value=[])),
        patch.object(service, "_book_tag_names", AsyncMock(return_value=[])),
    ):
        result = await service.sync_book("src1", "https://long.test/book")
    assert max(task_counts) == 1
    assert result["created_chapters"] == 67
    assert len(result["failed_chapters"]) == 33

@pytest.mark.asyncio
async def test_manual_sync_exposes_retry_after_to_the_reader(client, monkeypatch):
    import time
    from app.core.database import get_db
    from app.core.transient import UpstreamBackoff
    from app.main import app
    from app.services.auth import require_admin

    error = UpstreamBackoff(429, "https://books.test", time.monotonic() + 240)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: _mock_db())
    monkeypatch.setitem(app.dependency_overrides, require_admin, lambda: None)
    monkeypatch.setattr(SyncService, "resync_book", AsyncMock(side_effect=error))
    response = await client.post("/api/books/book-1/sync")
    assert response.status_code == 429
    assert 239 <= int(response.headers["retry-after"]) <= 240
    assert "暂缓请求" in response.json()["detail"]
