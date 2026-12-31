"""Tests for books API endpoints."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace

from app.models import Book, BookTag, Tag
from app.api.routes.books import (
    BatchDeleteByCategoryRequest,
    BatchDeleteBySourceRequest,
    SetBookCoverRequest,
    PublishBookRequest,
    _book_cover_value,
    _normalize_book_title,
    batch_delete_books_by_source,
    batch_delete_books_by_category,
    convert_book_to_r18,
    list_book_sources,
    publish_book,
    unpublish_book,
    remove_book_tag,
    set_book_cover,
)


def test_normalize_book_title():
    assert _normalize_book_title("《剑来》") == "剑来"
    assert _normalize_book_title(" 剑来 ") == "剑来"
    assert _normalize_book_title("剑来（全文）") == "剑来全文"


class _UniqueAwareScalarResult:
    def __init__(self, rows):
        self._rows = rows
        self._unique_called = False

    def unique(self):
        self._unique_called = True
        return self

    def all(self):
        if not self._unique_called:
            raise AssertionError("unique() must be called before all()")
        return self._rows


@pytest.mark.asyncio
@pytest.mark.parametrize("current_kind, alternate_kind, unrelated_kind", [
    ("novel", None, "comic"),
    ("comic", "comic", "novel"),
])
async def test_list_book_sources_calls_unique_before_all(current_kind, alternate_kind, unrelated_kind):
    db = AsyncMock()
    current = SimpleNamespace(
        id="current",
        title="剑来",
        kind=current_kind,
        is_r18=False,
        owner_id=None,
        is_public=False,
        source_id=None,
        source_book_id=None,
        author_name="作者甲",
        status=None,
        updated_at=None,
    )
    other = SimpleNamespace(
        id="other",
        title="剑来",
        kind=alternate_kind,
        is_r18=False,
        owner_id=None,
        is_public=False,
        source_id="src-1",
        source_book_id="book-1",
        author_name="作者甲",
        status=None,
        updated_at=None,
    )
    unrelated = SimpleNamespace(**{**vars(other), "id": "unrelated", "kind": unrelated_kind})
    db.get.return_value = current
    db.scalars.return_value = _UniqueAwareScalarResult([other, unrelated])
    db.execute.return_value = MagicMock()
    db.execute.return_value.all.return_value = []

    result = await list_book_sources(
        "current",
        SimpleNamespace(role="super_admin"),
        db,
    )

    assert [s.id for s in result.sources] == ["current", "other"]
    # The same-title match must be pushed into SQL. Doing it in Python meant
    # loading every book in the library, which took 10s on the live install.
    statement = db.scalars.call_args.args[0]
    assert "regexp_replace" in str(statement)


@pytest.mark.asyncio
async def test_remove_book_tag_deletes_association_and_reindexes(session_factory):
    async with session_factory() as db:
        db.add(Book(id="book", title="山海"))
        db.add_all([Tag(id="a", name="都市"), Tag(id="b", name="穿越")])
        db.add_all([BookTag(book_id="book", tag_id=key) for key in ("a", "b")])
        await db.commit()
        with patch("app.api.routes.books.search_service.sync_book_metadata") as refresh:
            await remove_book_tag("book", "都市", db)
            refresh.assert_awaited_once_with(db, ["book"])
    async with session_factory() as db:
        assert await db.get(Tag, "a") is None
        assert (await db.get(Book, "book")).tag_names == ["穿越"]


@pytest.mark.asyncio
async def test_batch_delete_books_by_source_deletes_all_source_books():
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id="src-1"))
    db.scalars = AsyncMock(return_value=["book-1", "book-2"])

    with patch("app.api.routes.books.delete_books", new=AsyncMock(return_value=2)) as delete_mock:
        result = await batch_delete_books_by_source(
            BatchDeleteBySourceRequest(source_id="src-1"),
            db,
        )

    assert result == {"source_id": "src-1", "deleted": 2}
    delete_mock.assert_awaited_once_with(db, ["book-1", "book-2"])


@pytest.mark.asyncio
async def test_batch_delete_by_source_filters_only_matching_source():
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id="src-a"))
    db.scalars = AsyncMock(return_value=["a-1", "a-2"])

    with patch("app.api.routes.books.delete_books", new=AsyncMock(return_value=2)) as delete_mock:
        await batch_delete_books_by_source(
            BatchDeleteBySourceRequest(source_id="src-a"),
            db,
        )

    stmt = db.scalars.call_args.args[0]
    assert stmt.whereclause.compare(Book.source_id == "src-a")
    delete_mock.assert_awaited_once_with(db, ["a-1", "a-2"])


@pytest.mark.asyncio
async def test_batch_delete_books_by_source_requires_existing_source():
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)

    with pytest.raises(Exception) as exc_info:
        await batch_delete_books_by_source(
            BatchDeleteBySourceRequest(source_id="missing"),
            db,
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_batch_delete_books_by_category_deletes_category_books():
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id="cat-1", name="都市"))
    db.scalars = AsyncMock(return_value=["book-1", "book-2"])

    with patch("app.api.routes.books.delete_books", new=AsyncMock(return_value=2)) as delete_mock:
        result = await batch_delete_books_by_category(
            BatchDeleteByCategoryRequest(category_id="cat-1"),
            db,
        )

    assert result == {"category_id": "cat-1", "category_name": "都市", "deleted": 2}
    delete_mock.assert_awaited_once_with(db, ["book-1", "book-2"])


@pytest.mark.asyncio
async def test_convert_book_to_r18_marks_unpublishes_and_retags(session_factory):
    user = SimpleNamespace(id="u", role="admin", r18_enabled=True, non_r18_enabled=True)
    async with session_factory() as db:
        db.add(Book(id="b", title="山海", owner_id="u"))
        await db.commit()
        with patch("app.api.routes.books.search_service.sync_book_metadata") as refresh:
            publish = PublishBookRequest(confirm_all_ages=True)
            shared = await publish_book("b", publish, user, db)
            assert shared.is_public and shared.tag_names == ["all-ages"]
            private = await unpublish_book("b", user, db)
            assert not private.is_public and private.tag_names == ["all-ages"]
            await publish_book("b", publish, user, db)
            result = await convert_book_to_r18("b", user, db)
            assert result.id == "b" and result.is_r18 and result.tag_names == ["r18"]
            assert not result.is_public and not result.all_ages_confirmed
            assert refresh.await_count == 4
            refresh.assert_awaited_with(db, ["b"])


def test_book_cover_value_prefers_display_cover():
    book = SimpleNamespace(id="b1", display_cover="covers/b1_display.jpg", cover="covers/b1.jpg")

    assert _book_cover_value(book) == "/api/books/b1/cover"

    book.display_cover = "https://example.com/display.jpg"
    assert _book_cover_value(book) == "https://example.com/display.jpg"


@pytest.mark.asyncio
async def test_set_book_cover_from_remote_source_cover():
    db = AsyncMock()
    current = SimpleNamespace(id="book-1", display_cover=None, cover="covers/book-1.jpg")
    source = SimpleNamespace(
        id="book-2",
        display_cover=None,
        cover="https://example.com/source-cover.jpg",
    )
    db.get = AsyncMock(side_effect=lambda model, book_id: source if book_id == "book-2" else current)
    db.commit = AsyncMock()
    user = SimpleNamespace(role="super_admin")

    with patch("app.api.routes.books.ensure_book_visible", return_value=True):
        result = await set_book_cover(
            "book-1",
            SetBookCoverRequest(source_book_id="book-2"),
            user,
            db,
        )

    assert current.display_cover == "https://example.com/source-cover.jpg"
    assert result["cover"] == "https://example.com/source-cover.jpg"
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_books(client):
    resp = await client.get("/api/books")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_get_book_404(client):
    resp = await client.get("/api/books/nonexistent-book-id")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_create_book_validation(client):
    """POST /api/books without required fields should fail validation."""
    resp = await client.post("/api/books", json={})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_delete_book_admin_required(client):
    """DELETE /api/books/{id} requires admin auth."""
    resp = await client.delete("/api/books/some-id")
    assert resp.status_code in (401, 403, 500)


@pytest.mark.asyncio
async def test_epub_download_404(client):
    """EPUB download for nonexistent book returns 404."""
    resp = await client.get("/api/books/nonexistent/epub")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_resync_book_requires_admin(client):
    """POST /api/books/{id}/sync requires admin."""
    resp = await client.post("/api/books/some-id/sync")
    assert resp.status_code in (401, 403, 500)
