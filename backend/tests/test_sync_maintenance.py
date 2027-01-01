"""Regression tests for follow-up syncs using local fixtures only."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import event, select

from app.api.routes.source_changes import review_change
from app.crawler.base import RemoteBook, RemoteChapter, RemoteShelfBook
from app.models import Book, BookCustomTag, BookFavorite, BookTag, CustomTag, Source, SourceChange, Tag, User
from app.schemas.source_change import SourceChangeReview
from app.services.storage import BookRef, BookStorage
from app.services.sync import SyncService


URL = "https://example.test/books/"
ITEMS = [RemoteShelfBook(str(n), f"书{n}", "林海", URL + str(n), tags=["科幻"]) for n in (1, 2)]


@pytest.mark.asyncio
async def test_single_page_discovery_reports_one_outcome_per_book_and_continues():
    db = AsyncMock()
    db.get.return_value = Source(id="source", enabled=True, plugin_name="yuedu")
    service = SyncService(db)
    plugin = SimpleNamespace(discover_books=AsyncMock(return_value=ITEMS))
    service.sync_book = AsyncMock(side_effect=[
        ValueError("无法读取目录"), {"book_id": "2", "title": "第二本", "author": "山风"},
    ])
    with (
        patch("app.services.sync.load_source_cookie", AsyncMock(return_value=None)),
        patch.object(service, "_source_plugin", return_value=plugin),
    ):
        result = await service.discover_and_sync("source")
    assert (result["books_found"], result["books_synced"]) == (2, 1)
    failed, ok = result["details"]
    assert not failed["synced"] and "无法读取目录" in failed["error"]
    assert ok["synced"] and ok["author"] == "山风" and ok["title"] == "第二本"
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_shelf_rollback_does_not_lose_owner_or_next_listing(session_factory):
    async with session_factory() as db:
        db.add(Source(id="source", name="源", enabled=True, plugin_name="yuedu", owner_id="u"))
        db.add(Book(id="2", title="第二本", owner_id="u"))
        await db.commit()
        service = SyncService(db)
        plugin = SimpleNamespace(fetch_bookshelf=AsyncMock(return_value=ITEMS), set_cookie=MagicMock())
        service.sync_book = AsyncMock(side_effect=[ValueError("目录为空"), {"book_id": "2"}])
        with (
            patch("app.services.sync.load_source_cookie", AsyncMock(return_value="fixture")),
            patch("app.services.sync.safe_decrypt_cookie", return_value="fixture"),
            patch.object(service, "_source_plugin", return_value=plugin),
        ):
            result = await service.sync_bookshelf("source")
        assert [r["status"] for r in result["results"]] == ["failed", "ok"]
        assert await db.scalar(select(BookFavorite.user_id).where(BookFavorite.book_id == "2")) == "u"
        assert service.sync_book.await_args.kwargs == {"discovery_author": "林海", "discovery_tags": ["科幻"]}


@pytest.mark.asyncio
async def test_unchanged_source_tags_are_read_once_and_never_rewritten(session_factory):
    async with session_factory() as db:
        db.add(Book(id="b", title="星海"))
        await db.commit()
        queries = []
        event.listen(db.bind.sync_engine, "before_cursor_execute",
                     lambda conn, cur, sql, *args: queries.append(sql.split()[0]))
        service = SyncService(db)
        names = ["科幻", "太空", "旅行", "未来", "机甲", "BL", "bl", "all-ages"]
        await service._save_tags("b", names)
        await db.commit()
        assert len(queries) <= 5
        queries.clear()
        await service._save_tags("b", names[::-1])
        assert queries == ["SELECT"]
        await service._save_tags("b", ["科幻", "bl", "BL", "星际"])
        await db.commit()
        assert set(await service._book_tag_names("b")) == {"科幻", "bl", "星际"}
        assert await db.scalar(select(Tag.id).where(Tag.name == "旅行"))
        await service._save_tags("b", [])
        assert not await db.scalar(select(BookTag.book_id).where(BookTag.book_id == "b"))


@pytest.mark.asyncio
async def test_cover_reuse_checks_url_identity_and_file_and_retains_last_good_copy(tmp_path):
    storage = BookStorage(str(tmp_path / "books"))
    service = SyncService(AsyncMock(), storage)
    ref = BookRef("book", "source", "1")
    book = Book(id="book", title="远山", source_id="source", source_book_id="1")
    remote = SimpleNamespace(cover_url=URL + "one.jpg", title="远山", author="江南")
    original = b"\xff\xd8\xff\xe0" + b"original"
    plugin = SimpleNamespace(fetch_cover=AsyncMock(return_value=(original, "image/jpeg")))

    async def sync_cover():
        url = await service._persist_cover(book, plugin, remote, author="江南", title="远山")
        storage.write_metadata("江南", "远山", {"book_id": "book", "cover_url": url, "cover": book.cover}, ref)

    await sync_cover()
    await sync_cover()
    plugin.fetch_cover.assert_awaited_once_with(remote.cover_url)
    cover = tmp_path / book.cover
    remote.cover_url = URL + "two.jpg"
    plugin.fetch_cover.return_value = (b"<html>rate limit</html>", "text/html")
    await sync_cover()
    assert cover.read_bytes() == original and tmp_path / book.cover == cover
    plugin.fetch_cover.return_value = (b"Too many requests", "image/jpeg")
    await sync_cover()
    assert cover.read_bytes() == original
    plugin.fetch_cover.side_effect = TimeoutError()
    await sync_cover()
    assert cover.read_bytes() == original and tmp_path / book.cover == cover
    plugin.fetch_cover.side_effect = None
    updated = b"\xff\xd8\xff\xe0" + b"updated"
    plugin.fetch_cover.return_value = (updated, "image/jpeg")
    await sync_cover()
    assert cover.read_bytes() == updated
    cover.unlink()
    await sync_cover()
    assert cover.read_bytes() == updated
    cover.write_bytes(b"not a picture")
    await sync_cover()
    assert cover.read_bytes() == updated
    assert plugin.fetch_cover.await_count == 7
    await service._persist_cover(book, plugin, remote, author="江南", title="远山", force=True)
    assert plugin.fetch_cover.await_count == 8


@pytest.mark.asyncio
async def test_cover_download_can_use_long_urls_and_options_without_exposing_headers(tmp_path):
    service = SyncService(AsyncMock(), BookStorage(str(tmp_path / "books")))
    book = Book(id="book", title="远山", source_id="source", source_book_id="1")
    url = URL + "img.jpg?v=" + "a" * 280
    request = url + ',{"headers": {"Referer": "https://example.test/book/1"}}'
    remote = SimpleNamespace(cover_url=request)
    plugin = SimpleNamespace(fetch_cover=AsyncMock(return_value=None))
    assert await service._persist_cover(book, plugin, remote) is None
    plugin.fetch_cover.assert_awaited_once_with(request)
    assert book.cover is None
    plugin.fetch_cover.return_value = (b"\xff\xd8\xff\xe0content", "image/jpeg")
    assert await service._persist_cover(book, plugin, remote) == url
    assert book.cover == "covers/book.jpg"
    remote.cover_url = URL + 'short.jpg,{"headers":{"X-Source":"example"}}'
    plugin.fetch_cover.return_value = None
    other = Book(id="other", title="近海")
    assert await service._persist_cover(other, plugin, remote) is None
    assert other.cover is None


@pytest.mark.asyncio
async def test_listing_cover_is_saved_reused_and_replaced_only_by_valid_detail_image(session_factory, tmp_path):
    storage = BookStorage(str(tmp_path / "books"))
    url = URL + "8"
    shelf = RemoteShelfBook("8", "远山", "林海", url, tags=["推理"], cover_url=url + "/list.jpg")
    chapter = RemoteChapter(url + "/1", "第一章", url + "/1", 1)
    remote = RemoteBook(url, "远山", "编辑账号", None, None, [chapter], author_is_fallback=True)
    plugin = SimpleNamespace(
        discover_books=AsyncMock(return_value=[shelf]), fetch_book=AsyncMock(return_value=remote),
        fetch_cover=AsyncMock(return_value=(b"\xff\xd8\xff\xe0listing", "image/jpeg")),
        fetch_chapter_content=AsyncMock(return_value="走过许多青山，终于看见了大海。" * 80),
    )
    async with session_factory() as db:
        db.add(Source(id="source", name="源", enabled=True, plugin_name="yuedu", owner_id="u", config={}))
        await db.commit()
    with (
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.load_source_cookie", AsyncMock(return_value=None)),
        patch("app.services.sync.search_service"),
        patch("app.services.sync.refresh_search_kinds", AsyncMock()),
    ):
        async with session_factory() as db:
            result = await SyncService(db, storage).discover_and_sync("source")
            assert result["books_synced"] == 1
            book = await db.scalar(select(Book))
            assert book.author_name == "林海" and set(book.tag_names) == {"推理", "all-ages"}
            book_id, path = book.id, tmp_path / book.cover
            assert path.read_bytes().endswith(b"listing")
            plugin.fetch_cover.assert_awaited_once_with(shelf.cover_url)
        async with session_factory() as db:
            await SyncService(db, storage).sync_book("source", url)
            meta = storage.read_metadata(storage.book_dir("林海", "远山", BookRef(book_id, "source", url)))
            assert meta["cover_url"] == shelf.cover_url
            assert meta["tags"] == ["推理"] and meta["author"] == "林海"
        async with session_factory() as db:
            await SyncService(db, storage).discover_and_sync("source")
            plugin.fetch_cover.assert_awaited_once()
        detail_url = url + "/detail.jpg"
        plugin.fetch_book.return_value = RemoteBook(url, "远山", "林海", None, None, [chapter], cover_url=detail_url)
        for image in (b"<html>Error</html>", b"\xff\xd8\xff\xe0detail"):
            plugin.fetch_cover.return_value = (image, "image/jpeg")
            async with session_factory() as db:
                await SyncService(db, storage).discover_and_sync("source")
                plugin.fetch_cover.assert_awaited_with(detail_url)
                assert path.read_bytes().endswith(b"listing" if image.startswith(b"<") else b"detail")
        plugin.fetch_chapter_content.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [1, 2])
async def test_full_catalog_passes_each_books_metadata_to_its_own_worker(concurrency):
    db = AsyncMock()
    db.get.return_value = Source(id="src", enabled=True, plugin_name="yuedu", config={})
    books = [RemoteShelfBook(str(n), f"小说{n}", f"作家{n}", URL + str(n),
                             tags=[f"标签{n}"], cover_url=URL + f"{n}.jpg") for n in (1, 2)]
    plugin = SimpleNamespace(discover_books=AsyncMock(return_value=books))
    with (
        patch("app.services.sync.load_source_cookie", AsyncMock(return_value=None)),
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.SessionLocal", return_value=AsyncMock()),
        patch.object(SyncService, "sync_book", AsyncMock(return_value={"book_id": "b"})) as sync,
    ):
        await SyncService(db).discover_and_sync_all("src", max_pages=1, book_concurrency=concurrency)
    results = {call.args[1]: call.kwargs for call in sync.await_args_list}
    for book in books:
        fields = results[book.url]
        assert fields["discovery_cover_url"] == book.cover_url
        assert fields["discovery_author"] == book.author
        assert fields["discovery_tags"] == book.tags


@pytest.mark.asyncio
async def test_resync_to_restricted_ends_existing_all_ages_publication(session_factory):
    async with session_factory() as db:
        db.add(Book(id="b", source_id="s", source_book_id="1", title="远山", owner_id="u",
                    all_ages_confirmed=True, is_public=True))
        await db.commit()
        detail = SimpleNamespace(source_book_id="1", description=None, status="completed")
        book, created = await SyncService(db)._get_or_create_book("s", "林", detail, is_r18=True, owner_id="u")
        assert not created and book.is_r18 and not book.all_ages_confirmed and not book.is_public


@pytest.mark.asyncio
async def test_review_does_not_reclassify_books_renamed_or_made_private(session_factory):
    async with session_factory() as db:
        admin = User(id="admin", username="admin", password_hash="fixture", role="admin")
        db.add(admin)
        db.add(Source(id="source", name="源", enabled=True))
        db.add(Book(id="a", title="另一部书", source_id="source", source_book_id="1"))
        db.add(Book(id="b", title="远山", owner_id="admin", source_id="source", source_book_id="2"))
        db.add(SourceChange(id="change", action="confirm_r18", user_id="admin", source_id="source",
                            source_data={"title": "远山", "book_ids": ["a", "b"]}))
        await db.commit()
        with patch("app.services.book_rating.search_service") as search:
            await review_change("change", SourceChangeReview(action="approve"), admin, db)
            search.index_book.assert_not_called()
        assert (await db.get(Book, "a")).is_r18 is False
        assert (await db.get(Book, "b")).is_r18 is False


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_global_rating_review_preserves_originals_and_updates_indexes(session_factory, tmp_path, action):
    storage = BookStorage(str(tmp_path))
    async with session_factory() as db:
        # PostgreSQL's four-argument function is used to compare normalized titles.
        connection = await db.connection()
        await connection.run_sync(lambda conn: conn.connection.create_function(
            "regexp_replace", 4, lambda text, pattern, replacement, _: re.sub(pattern, replacement, text),
        ))
        db.add(User(id="admin", username="admin", password_hash="fixture", role="admin"))
        db.add_all([Source(id=key, name=key, enabled=True, plugin_name="yuedu", config={})
                    for key in ("source", "other")])
        db.add_all([
            Book(id="a", title="《远山》", source_id="source", source_book_id="1", is_r18=False),
            Book(id="b", title="远山", source_id="other", source_book_id="2", is_r18=True),
            Book(id="c", title="远山", source_id="other", source_book_id="3", owner_id="admin"),
            Book(id="d", title="远山", source_id="other", source_book_id="4", hidden=True),
        ])
        db.add(CustomTag(id="mine", name="待读", owner_id="admin"))
        db.add(BookCustomTag(book_id="a", custom_tag_id="mine", user_id="admin"))
        await db.commit()
        await SyncService(db)._save_tags("b", ["r18", "历史"])
        await db.commit()

    chapter = RemoteChapter(URL + "1/1", "第一章", URL + "1/1", 1)
    detail = RemoteBook("1", "《远山》", "江南", None, None, [chapter], tags=["推理"])
    plugin = SimpleNamespace(fetch_book=AsyncMock(return_value=detail),
                             fetch_chapter_content=AsyncMock(return_value="远处的山峦在雨中若隐若现。" * 100))

    async def sync():
        async with session_factory() as db:
            return await SyncService(db, storage).sync_book("source", URL + "1")

    with (
        patch("app.services.sync.load_source_cookie", AsyncMock(return_value=None)),
        patch("app.services.sync.get_plugin", return_value=plugin),
        patch("app.services.sync.search_service") as search,
        patch("app.services.sync.refresh_search_kinds", AsyncMock()),
        patch("app.services.book_rating.search_service") as review_index,
    ):
        assert (await sync())["created_chapters"] == 1
        doc = search.index_book.call_args.args[0]
        assert doc["is_r18"] is True and set(doc["tags"]) == {"r18", "推理", "待读"}
        assert search.buffer_chapter.call_args.args[0]["is_r18"] is True
        assert (await sync())["skipped_chapters"] == 1
        assert search.reconcile_chapter_labels.call_args.kwargs["is_r18"] is True
        async with session_factory() as db:
            change = (await db.scalars(select(SourceChange))).one()
            assert change.status == "pending" and change.user_id == "admin"
            assert change.source_data["original_r18"] == {"a": False, "b": True}
            assert change.source_data["book_ids"] == ["a", "b"]
            assert (await db.get(Book, "a")).is_r18 is True
            review_index.reset_mock()
            await review_change(change.id, SourceChangeReview(action=action), await db.get(User, "admin"), db)
        expected = action == "approve"
        docs = {c.args[0]["id"]: c.args[0] for c in review_index.index_book.call_args_list}
        assert set(docs) == {"a", "b"}
        assert docs["a"]["is_r18"] is expected
        assert set(docs["a"]["tags"]) == {"推理", "待读", "r18" if expected else "all-ages"}
        assert set(docs["b"]["tags"]) == {"历史", "r18"}
        assert {c.args[0]: c.kwargs["is_r18"] for c in review_index.reconcile_chapter_labels.call_args_list} == {
            "a": expected, "b": True,
        }
        await sync()
        async with session_factory() as db:
            assert (await db.scalars(select(SourceChange))).one().status == ("approved" if expected else "rejected")
            book = await db.get(Book, "a")
            assert book.is_r18 is expected
            assert set(book.tag_names) == {"推理", "r18" if expected else "all-ages"}
            assert (await db.get(Book, "c")).is_r18 is False
            assert (await db.get(Book, "d")).is_r18 is False
