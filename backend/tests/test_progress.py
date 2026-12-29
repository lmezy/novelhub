"""Tests for reading progress endpoints."""

from datetime import datetime

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace

from fastapi import HTTPException

from app.api.routes.progress import get_progress
from app.schemas.progress import ReadingProgressOut


def _user(user_id="u1"):
    return SimpleNamespace(id=user_id, role="user")


def _admin(user_id="u1"):
    return SimpleNamespace(id=user_id, role="super_admin")


def _progress(**overrides):
    data = {
        "id": "p1",
        "user_id": "u1",
        "book_id": "book-1",
        "chapter_id": "ch-5",
        "position": 42,
        "updated_at": None,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.mark.asyncio
async def test_get_progress_returns_saved_progress_for_current_user():
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id="book-1"))
    saved = _progress()
    db.scalar = AsyncMock(return_value=saved)

    with patch("app.api.routes.progress.ensure_book_visible", return_value=True):
        result = await get_progress("book-1", _user(), db)

    assert result is saved


@pytest.mark.asyncio
async def test_get_progress_returns_none_when_no_progress():
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id="book-1"))
    db.scalar = AsyncMock(return_value=None)

    with patch("app.api.routes.progress.ensure_book_visible", return_value=True):
        result = await get_progress("book-1", _user(), db)

    assert result is None


@pytest.mark.asyncio
async def test_get_progress_404_when_book_not_visible():
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id="book-1"))

    with patch("app.api.routes.progress.ensure_book_visible", return_value=False):
        with pytest.raises(HTTPException) as exc_info:
            await get_progress("book-1", _user(), db)

    assert exc_info.value.status_code == 404
    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_progress_queries_current_user_and_book():
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id="book-1"))
    db.scalar = AsyncMock(return_value=None)

    with patch("app.api.routes.progress.ensure_book_visible", return_value=True):
        await get_progress("book-1", _user("u1"), db)

    stmt = db.scalar.call_args.args[0]
    assert "book_id" in str(stmt)
    assert "user_id" in str(stmt)


@pytest.mark.asyncio
async def test_get_progress_requires_auth(client):
    resp = await client.get("/api/progress/book-1")
    assert resp.status_code == 401


def test_progress_out_accepts_a_cleared_chapter_pointer():
    """``chapter_id`` is ``ON DELETE SET NULL``, so it really can be NULL.

    Re-syncing a book deletes its stale chapters and clears the progress pointer
    (migration 0031).  While the response model declared ``chapter_id: str``,
    every ``GET /api/progress`` for a user holding such a row answered 500
    ("Input should be a valid string") -- the home page's 继续阅读 list.
    """
    from app.schemas.progress import ReadingProgressOut

    payload = ReadingProgressOut(
        id="p1", user_id="u1", book_id="book-1", chapter_id=None,
        position=42, updated_at=datetime(2026, 9, 19, 10, 0, 0),
    )

    assert payload.chapter_id is None


@pytest.mark.asyncio
async def test_list_progress_serializes_a_cleared_chapter_pointer():
    """The endpoint must render a NULL pointer, not fail response validation."""
    from datetime import datetime

    from app.api.routes.progress import list_progress
    from app.models import ReadingProgress

    row = ReadingProgress(
        id="p1", user_id="u1", book_id="book-1", chapter_id=None, position=42,
    )
    row.updated_at = datetime(2026, 9, 19, 10, 0, 0)
    db = AsyncMock()
    from app.models import Book
    book = Book(id="book-1", title="山风", cover="local.jpg")
    db.execute.return_value = [(row, book, None, None, None, None, None, 12)]

    result = await list_progress("u1", _admin(), db)

    assert ReadingProgressOut.model_validate(result[0]).chapter_id is None
    assert result[0].book_title == "山风"
    assert result[0].cover == "/api/books/book-1/cover"
    assert result[0].latest_chapter_number == 12
    db.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_recent_reads_use_one_query_scoped_to_visible_books():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.api.routes.progress import list_progress
    from app.models import Author, Book, Chapter, ReadingProgress

    engine = create_engine("sqlite://")
    for model in (Author, Book, Chapter, ReadingProgress):
        model.__table__.create(engine)
    with Session(engine) as session:
        session.add_all([
            Author(id="a", name="云舟"),
            Book(id="b", title="山风", author_id="a"),
            Book(id="other", title="别人的书", owner_id="u2"),
            Book(id="hidden", title="下架的书", hidden=True),
            Book(id="stale", title="旧进度"),
            Chapter(id="c1", book_id="b", title="初雪", chapter_number=1, hash="digest"),
            Chapter(id="c2", book_id="b", title="归途", chapter_number=2),
            Chapter(id="c3", book_id="other", title="不可见", chapter_number=3),
            ReadingProgress(id="p1", user_id="u1", book_id="b", chapter_id="c1", position=33),
            ReadingProgress(id="p2", user_id="u1", book_id="other", chapter_id="c3"),
            ReadingProgress(id="p3", user_id="u1", book_id="hidden"),
            ReadingProgress(id="p4", user_id="u1", book_id="stale", chapter_id="c3"),
        ])
        session.commit()
        db = AsyncMock()
        db.execute.side_effect = session.execute
        recent = {item.book_id: item for item in await list_progress("u1", _user(), db)}
        db.execute.assert_awaited_once()
        assert set(recent) == {"b", "stale"}
        assert recent["b"].author_name == "云舟"
        assert recent["b"].chapter_title == "初雪"
        assert recent["b"].chapter_hash == "digest"
        assert recent["b"].chapter_number == 1 and recent["b"].latest_chapter_number == 2
        assert recent["stale"].chapter_id is None and recent["stale"].chapter_title is None


@pytest.mark.asyncio
async def test_favorites_include_older_progress_without_per_book_lookups(session_factory):
    from sqlalchemy import event

    from app.api.routes.books import list_favorite_books
    from app.api.routes.progress import list_progress
    from app.models import Book, BookFavorite, Chapter, ReadingProgress

    async with session_factory() as db:
        for n in range(22):
            db.add_all([
                Book(id=f"b{n}", title=f"山风 {n}"),
                BookFavorite(id=f"f{n}", user_id="u1", book_id=f"b{n}"),
                Chapter(id=f"c{n}", book_id=f"b{n}", chapter_number=2, title="初雪", hash="v2"),
                ReadingProgress(id=f"p{n}", user_id="u1", book_id=f"b{n}", chapter_id=f"c{n}",
                                position=35, updated_at=datetime(2026, 1, n + 1)),
            ])
        db.add_all([
            Chapter(id="last", book_id="b0", chapter_number=8),
            Book(id="other", title="私有", owner_id="u2"),
            Book(id="hidden", title="已隐藏", hidden=True),
            Book(id="stale", title="章节已更换"),
            Book(id="new", title="新书", kind="comic"),
            ReadingProgress(id="wrong", user_id="u1", book_id="stale", chapter_id="c1"),
            ReadingProgress(id="other", user_id="u2", book_id="b0", chapter_id="last", position=80),
        ])
        for key in ("other", "hidden", "stale", "new"):
            db.add(BookFavorite(id=key, user_id="u1", book_id=key))
        await db.commit()
        assert "b0" not in {p.book_id for p in await list_progress("u1", _user(), db)}
        statements = []
        event.listen(db.bind.sync_engine, "before_cursor_execute",
                     lambda conn, cursor, sql, *args: statements.append(sql))
        books = {b.id: b for b in await list_favorite_books(kind=None, user=_user(), db=db)}
        assert len(statements) <= 6
        assert len(books) == 24 and "hidden" not in books and "other" not in books
        assert books["stale"].progress is None and books["new"].progress is None
        progress = books["b0"].progress
        assert (progress.chapter_id, progress.position, progress.chapter_title) == ("c0", 35, "初雪")
        assert (progress.chapter_number, progress.latest_chapter_number, progress.chapter_hash) == (2, 8, "v2")
        comics = await list_favorite_books(kind="comic", user=_user(), db=db)
        assert [b.id for b in comics] == ["new"]
