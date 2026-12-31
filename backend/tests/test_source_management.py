from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes.sources import update_source
from app.schemas.source import SourceUpdate
from app.models import Book, BookTag, Source, Tag


@pytest.mark.asyncio
async def test_update_source_changes_metadata_and_book_r18(session_factory):
    admin = SimpleNamespace(id="admin", role="admin")
    async with session_factory() as db:
        db.add(Source(id="s", name="旧源", enabled=True, owner_id="reader"))
        db.add(Book(id="b", source_id="s", title="山海", owner_id="reader", is_public=True,
                    all_ages_confirmed=True))
        db.add(Book(id="other", source_id="other", title="未修改"))
        db.add_all([Tag(id="t", name="都市"), Tag(id="rating", name="all-ages")])
        db.add_all([BookTag(book_id="b", tag_id=key) for key in ("t", "rating")])
        await db.commit()
        with patch("app.api.routes.sources.search_service.sync_book_metadata") as refresh:
            source = await update_source(
                "s", SourceUpdate(name="新源", enabled=False, is_r18=True, scope="personal"), admin, db,
            )
            refresh.assert_awaited_once_with(db, ["b"])
        assert source.name == "新源" and not source.enabled and source.is_r18
        assert source.owner_id == "reader"
    async with session_factory() as db:
        book = await db.get(Book, "b")
        assert book.owner_id == "reader" and book.is_r18
        assert not book.is_public and not book.all_ages_confirmed
        assert set(book.tag_names) == {"都市", "r18"}
        assert not (await db.get(Book, "other")).is_r18
        with patch("app.api.routes.sources.search_service.sync_book_metadata"):
            await update_source("s", SourceUpdate(is_r18=False), admin, db)
    async with session_factory() as db:
        assert set((await db.get(Book, "b")).tag_names) == {"都市", "all-ages"}


@pytest.mark.asyncio
async def test_update_source_sets_and_clears_the_sync_interval():
    source = SimpleNamespace(
        id="src-1",
        name="搬山人",
        owner_id=None,
        url="https://www.banshanren.com",
        plugin_name="yuedu",
        enabled=True,
        is_r18=False,
        config={"bookSourceUrl": "https://www.banshanren.com"},
        sync_interval_seconds=None,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=source)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    admin = SimpleNamespace(id="u1", role="admin")

    await update_source("src-1", SourceUpdate(sync_interval_seconds=60), admin, db)
    assert source.sync_interval_seconds == 60

    # An explicit null clears it back to "use the source's own rate".
    await update_source("src-1", SourceUpdate(sync_interval_seconds=None), admin, db)
    assert source.sync_interval_seconds is None

    # Omitting the field must not touch a stored value.
    source.sync_interval_seconds = 30
    await update_source("src-1", SourceUpdate(name="改名"), admin, db)
    assert source.sync_interval_seconds == 30


def test_source_interval_schema_bounds():
    from pydantic import ValidationError

    assert SourceUpdate(sync_interval_seconds=0).sync_interval_seconds == 0
    assert SourceUpdate(sync_interval_seconds=3600).sync_interval_seconds == 3600
    for bad in (-1, 3601):
        with pytest.raises(ValidationError):
            SourceUpdate(sync_interval_seconds=bad)


@pytest.mark.asyncio
async def test_update_source_404_when_missing():
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)

    with pytest.raises(HTTPException) as exc_info:
        await update_source(
            "missing",
            SourceUpdate(name="X"),
            SimpleNamespace(id="u1", role="admin"),
            db,
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_update_source_changes_scope_owner_in_place(session_factory):
    admin = SimpleNamespace(id="u1", role="admin")
    async with session_factory() as db:
        db.add(Source(id="s", name="私有源", owner_id="u1", show_contributor=True))
        db.add(Book(id="b", title="山海", source_id="s", owner_id="u1"))
        await db.commit()
        with patch("app.api.routes.sources.search_service.sync_book_metadata") as refresh:
            source = await update_source("s", SourceUpdate(scope="global"), admin, db)
            assert source.owner_id is None and source.show_contributor
            assert (await db.get(Book, "b")).owner_id is None
            await update_source("s", SourceUpdate(scope="personal"), admin, db)
            assert (await db.get(Book, "b")).owner_id == "u1"
            assert refresh.await_count == 2


@pytest.mark.asyncio
async def test_invalid_or_null_scope_cannot_transfer_a_source(session_factory):
    admin = SimpleNamespace(id="u1", role="admin")
    async with session_factory() as db:
        db.add(Source(id="s", name="全局", owner_id=None))
        await db.commit()
        source = await update_source("s", SourceUpdate(scope=None), admin, db)
        assert source.owner_id is None
        with pytest.raises(HTTPException) as exc:
            await update_source("s", SourceUpdate(scope="other"), admin, db)
        assert exc.value.status_code == 400 and source.owner_id is None


@pytest.mark.asyncio
async def test_update_source_nonadmin_cannot_make_global():
    source = SimpleNamespace(
        id="user:u1:yuedu:hash",
        name="My Source",
        url="https://example.com",
        plugin_name="yuedu",
        enabled=True,
        is_r18=False,
        config={},
        owner_id="u1",
        show_contributor=True,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=source)

    with pytest.raises(HTTPException) as exc_info:
        await update_source(
            "user:u1:yuedu:hash",
            SourceUpdate(scope="global"),
            SimpleNamespace(id="u1", role="user"),
            db,
        )

    assert exc_info.value.status_code == 403
