from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.main import app
from app.models import Book, Chapter
from app.services.manual_import import ManualImportService
from app.services.auth import require_admin
from app.services.storage import BookStorage


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["disk", "database"])
async def test_manual_import_failure_does_not_leave_empty_books_files_or_search_hits(session_factory, tmp_path, failure):
    storage = BookStorage(str(tmp_path))
    original = storage.write_chapter

    def write(*args, **kwargs):
        if failure == "disk" and args[2] == 2:
            raise OSError("disk full")
        return original(*args, **kwargs)

    async with session_factory() as db:
        if failure == "database":
            db.commit = AsyncMock(side_effect=RuntimeError("commit failed"))
        with (
            patch.object(storage, "write_chapter", side_effect=write),
            patch("app.services.manual_import.search_service") as search,
            pytest.raises((OSError, RuntimeError)),
        ):
            await ManualImportService(db, storage).import_book(
                "山海", "林", "简介", "ongoing", ["推理"],
                [{"title": f"第{i}章", "content": "正文"} for i in (1, 2)],
            )
        search.index_book.assert_not_called()
        search.index_chapters.assert_not_called()
    async with session_factory() as db:
        assert await db.scalar(select(Book.id)) is None
        assert await db.scalar(select(Chapter.id)) is None
    assert not list(tmp_path.rglob("*.md")) and not list(tmp_path.rglob("metadata.json"))


@pytest.mark.asyncio
async def test_import_indexes_committed_batches_even_if_classification_fails(session_factory, tmp_path):
    storage = BookStorage(str(tmp_path))
    async with session_factory() as db:
        with (
            patch("app.services.manual_import.search_service") as search,
            patch("app.services.auto_categorize.AutoCategorizationService.categorize_book",
                  AsyncMock(side_effect=RuntimeError("category unavailable"))),
        ):
            search.content_index_limit.return_value = 4
            search.index_chapters.side_effect = [None, RuntimeError("index offline")]
            result = await ManualImportService(db, storage).import_book(
                "远山", "林", "山间的故事", "ongoing", ["推理", "推理"],
                [{"title": f"第{i}章", "content": "这是一段正文"} for i in range(1, 102)],
            )
        assert result["created_chapters"] == 101 and result["index_error"] is True
        assert [len(c.args[0]) for c in search.index_chapters.call_args_list] == [100, 1]
        last = search.index_chapters.call_args.args[0][0]
        assert last["chapter_number"] == 101 and last["content"] == "这是一段"
    async with session_factory() as db:
        book = await db.get(Book, result["book_id"])
        assert set(book.tag_names) == {"推理", "all-ages"}
        rows = (await db.scalars(select(Chapter).where(Chapter.book_id == book.id))).all()
        assert len(rows) == 101
        assert "这是一段正文" in storage.read_chapter(rows[0].content_path)


@pytest.mark.asyncio
async def test_manual_import_creates_book_and_chapters():
    db = AsyncMock()
    db.scalar.return_value = None
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add = MagicMock()

    storage = MagicMock()
    storage.write_metadata.return_value = MagicMock()
    storage.write_chapter.return_value = ("/tmp/book/000001.md", "hash-1")

    with (
        patch("app.services.manual_import.search_service") as search_mock,
        patch(
            "app.services.auto_categorize.AutoCategorizationService.categorize_book",
            new=AsyncMock(),
        ) as categorize_mock,
    ):
        service = ManualImportService(db, storage=storage)
        result = await service.import_book(
            title="测试书",
            author="作者",
            description="简介",
            status="ongoing",
            tags=["都市"],
            chapters=[
                {"title": "第一章", "content": "正文内容"},
            ],
        )

    assert result["created_chapters"] == 1
    assert result["book_id"]
    storage.write_metadata.assert_called_once()
    storage.write_chapter.assert_called_once()
    search_mock.index_book.assert_called_once()
    search_mock.index_chapters.assert_called_once()
    categorize_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_manual_import_detects_r18_from_chapter_content():
    db = AsyncMock()
    db.scalar.return_value = None
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add = MagicMock()

    storage = MagicMock()
    storage.write_metadata.return_value = MagicMock()
    storage.write_chapter.return_value = ("/tmp/book/000001.md", "hash-1")

    with (
        patch("app.services.manual_import.search_service") as search_mock,
        patch(
            "app.services.auto_categorize.AutoCategorizationService.categorize_book",
            new=AsyncMock(),
        ) as _categorize_mock,
    ):
        service = ManualImportService(db, storage=storage)
        result = await service.import_book(
            title="测试书",
            author="作者",
            description="",
            status="ongoing",
            tags=[],
            chapters=[
                {"title": "第一章", "content": "正文包含色情内容"},
            ],
        )

    assert result["is_r18"] is True
    assert search_mock.index_book.call_args.args[0]["is_r18"] is True


@pytest.mark.asyncio
async def test_manual_import_all_ages_override_ignores_r18_content():
    db = AsyncMock()
    db.scalar.return_value = None
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add = MagicMock()

    storage = MagicMock()
    storage.write_metadata.return_value = MagicMock()
    storage.write_chapter.return_value = ("/tmp/book/000001.md", "hash-1")

    with (
        patch("app.services.manual_import.search_service") as search_mock,
        patch(
            "app.services.auto_categorize.AutoCategorizationService.categorize_book",
            new=AsyncMock(),
        ),
    ):
        service = ManualImportService(db, storage=storage)
        result = await service.import_book(
            title="测试书",
            author="作者",
            description="",
            status="ongoing",
            tags=[],
            chapters=[
                {"title": "第一章", "content": "正文包含色情内容"},
            ],
            is_r18=False,
        )

    assert result["is_r18"] is False
    assert "all-ages" in result["tags"]
    assert search_mock.index_book.call_args.args[0]["is_r18"] is False


@pytest.mark.asyncio
async def test_manual_import_r18_override_marks_clean_text():
    db = AsyncMock()
    db.scalar.return_value = None
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.add = MagicMock()

    storage = MagicMock()
    storage.write_metadata.return_value = MagicMock()
    storage.write_chapter.return_value = ("/tmp/book/000001.md", "hash-1")

    with (
        patch("app.services.manual_import.search_service") as search_mock,
        patch(
            "app.services.auto_categorize.AutoCategorizationService.categorize_book",
            new=AsyncMock(),
        ),
    ):
        service = ManualImportService(db, storage=storage)
        result = await service.import_book(
            title="测试书",
            author="作者",
            description="",
            status="ongoing",
            tags=[],
            chapters=[
                {"title": "第一章", "content": "干净的正文内容"},
            ],
            is_r18=True,
        )

    assert result["is_r18"] is True
    assert "r18" in result["tags"]
    assert search_mock.index_book.call_args.args[0]["is_r18"] is True


@pytest.mark.asyncio
async def test_manual_analyze_endpoint_returns_r18_and_tags(client):
    app.dependency_overrides[require_admin] = lambda: None
    try:
        resp = await client.post(
            "/api/books/manual/analyze",
            json={
                "text": "书名：测试书\n作者：作者A\n第一章 开始\n都市修仙色情内容\n",
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert body["title"] == "测试书"
    assert body["is_r18"] is True
    assert "都市" in body["tags"]
