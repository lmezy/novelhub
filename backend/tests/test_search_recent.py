from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.api.routes import search as routes
from app.models import Author, Book
from app.services.search import SearchService


@pytest.fixture
def engine(monkeypatch):
    service = SearchService()
    service.client = MagicMock()
    service._ensured.update({"books", "chapters"})
    service.client.get_tasks.return_value = {"total": 0, "results": []}
    service._scan_condition = MagicMock(return_value=[])
    service.gram_narrowed_filters = MagicMock(return_value=None)
    monkeypatch.setattr(routes, "search_service", service)
    return service


async def query(db, value, *, field="title", mode="fuzzy", **options):
    reader = SimpleNamespace(id="reader", role="user", non_r18_enabled=True, r18_enabled=False)
    payload = routes.AdvancedSearchRequest(
        conditions=[{"field": field, "value": value, "mode": mode}], **options,
    )
    return await routes.advanced_search(payload, user=reader, db=db)


@pytest.mark.asyncio
async def test_fresh_import_appears_even_after_a_cached_zero_hit(engine, session_factory):
    async with session_factory() as db:
        assert (await query(db, "西记")).total == 0
        db.add_all([
            Author(id="a", name="Wu_100%"),
            Book(id="b", title="西游记", author_id="a", cover="covers/b.jpg"),
        ])
        await db.commit()
        found = await query(db, "西记")
        assert found.total == 1
        assert found.hits[0]["title"] == "西游记"
        assert found.hits[0]["author"] == "Wu_100%"
        assert found.hits[0]["cover"] == "/api/books/b/cover"
        assert engine._scan_condition.call_count == 1
        assert (await query(db, "西记", mode="exact")).total == 0
        assert (await query(db, "记西")).total == 1
        assert (await query(db, "wu_100%", field="author", mode="exact")).total == 1
        assert (await query(db, "wu_1%", field="author", mode="exact")).total == 0
        assert engine.client.get_tasks.call_count == 1


@pytest.mark.asyncio
async def test_merge_before_paging_uses_queue_age_and_current_visibility(engine, session_factory):
    stamp = datetime.now(timezone.utc) - timedelta(hours=28)
    engine.client.get_tasks.return_value = {
        "total": 12908, "results": [{"enqueuedAt": stamp.isoformat()}],
    }
    engine._scan_condition.return_value = [(21025, "existing", "")]
    async with session_factory() as db:
        for key, attrs in {
            "existing": {}, "mine": {"owner_id": "reader"},
            "public": {"owner_id": "else", "is_public": True},
            "private": {"owner_id": "else"}, "hidden": {"hidden": True},
            "restricted": {"is_r18": True}, "comic": {"kind": "comic"},
            "other": {"source_id": "other"},
        }.items():
            db.add(Book(id=key, title="远山" if key == "mine" else "远山小记",
                        updated_at=stamp.replace(tzinfo=None) + timedelta(hours=3),
                        **{"source_id": "src", **attrs}))
        await db.commit()
        pages = [
            await query(db, "远山", kind="novel", source_id="src", offset=i, limit=1)
            for i in range(3)
        ]
        assert [page.total for page in pages] == [3, 3, 3]
        assert [page.hits[0]["id"] for page in pages] == ["mine", "existing", "public"]
        assert engine._scan_condition.return_value == [(21025, "existing", "")]
        assert engine.client.get_tasks.call_args.args[0]["reverse"] == "true"
        # Once the oldest task is gone the cached pre-commit ranking must expire.
        engine._book_probe_expires = 0
        engine.client.get_tasks.return_value = {"total": 0, "results": []}
        engine._scan_condition.return_value = [(22020, "mine", "")]
        page = await query(db, "远山", kind="novel", source_id="src", limit=1)
        assert page.hits[0]["id"] == "mine"
        assert engine._scan_condition.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["title", "author"])
async def test_stale_scope_and_deleted_hits_do_not_take_up_page_slots(field, engine, session_factory):
    old = datetime.now() - timedelta(days=60)
    ranked_ids = ["deleted", "private", "hidden", "restricted", "comic", "moved", "renamed", "ok"]
    # Force more than one batch, including a batch with no eligible books.
    cached = [(90000 - i, key, "") for i, key in enumerate(
        [*(f"missing-{n}" for n in range(5200)), *ranked_ids]
    )]
    engine._scan_condition.return_value = cached
    async with session_factory() as db:
        db.add_all([Author(id="a", name="海风"), Author(id="b", name="旧友")])
        for key, overrides in {
            "private": {"owner_id": "someone"}, "hidden": {"hidden": True},
            "restricted": {"is_r18": True}, "comic": {"kind": "comic"},
            "moved": {"source_id": "other"}, "renamed": {"title": "旧友", "author_id": "b"},
            "ok": {}, "fresh": {"updated_at": datetime.now()},
        }.items():
            attrs = dict(title="海风", author_id="a", source_id="src", updated_at=old)
            db.add(Book(id=key, **{**attrs, **overrides}))
        await db.commit()
        opts = dict(field=field, kind="novel", source_id="src", limit=1)
        pages = [await query(db, "海风", offset=i, **opts) for i in range(2)]
        assert [page.total for page in pages] == [2, 2]
        assert [page.hits[0]["id"] for page in pages] == ["ok", "fresh"]
        assert len(cached) == 5208
        assert engine._scan_condition.call_count == 1


@pytest.mark.asyncio
async def test_hidden_last_cached_hit_leaves_an_empty_result(engine, session_factory):
    engine._scan_condition.return_value = [(1000100, "old", "")]
    async with session_factory() as db:
        db.add(Book(id="old", title="青山", hidden=True))
        await db.commit()
        page = await query(db, "青山", mode="exact")
        assert page.total == 0 and not page.hits


@pytest.mark.asyncio
async def test_changed_book_loses_the_old_title_before_paging(engine, session_factory):
    engine._scan_condition.return_value = [(1000500, "edited", "")]
    async with session_factory() as db:
        db.add_all([Book(id="edited", title="星河"), Book(id="new", title="云间来信")])
        await db.commit()
        page = await query(db, "云间", mode="exact", limit=1)
        assert page.total == 1
        assert page.hits[0]["id"] == "new"


@pytest.mark.asyncio
async def test_queue_probe_failure_does_not_hide_older_pending_books(engine, session_factory):
    engine.client.get_tasks.side_effect = OSError("temporary error")
    async with session_factory() as db:
        db.add(Book(id="b", title="风起", updated_at=datetime.now() - timedelta(days=4)))
        await db.commit()
        assert (await query(db, "风起")).total == 1


def test_index_stats_separate_queues_and_restore_sdk_timezone(engine):
    stamp = datetime(2026, 12, 30, 12)
    engine.client.get_tasks.side_effect = [
        SimpleNamespace(total=100, results=[SimpleNamespace(enqueued_at=stamp)]),
        {"total": 0, "results": []},
    ]
    engine.client.get_index.return_value.updated_at = stamp
    result = engine.get_index_stats()
    assert result["books"]["pending_tasks"] == 100
    assert result["books"]["oldest_enqueued_at"] == stamp.replace(tzinfo=timezone.utc)
    assert result["books"]["last_update"] == stamp.replace(tzinfo=timezone.utc)
    assert result["chapters"]["pending_tasks"] == 0
    assert result["chapters"]["oldest_enqueued_at"] is None
    assert [c.args[0]["indexUids"] for c in engine.client.get_tasks.call_args_list] == ["books", "chapters"]


def test_startup_skips_identical_settings_but_preserves_searchable_order(engine):
    index = engine.client.index.return_value
    engine._ensured.clear()
    index.get_settings.return_value = {
        "filterableAttributes": list(reversed(engine.filterable_attributes("books"))),
        "searchableAttributes": list(engine.SEARCHABLE_BOOKS),
        "pagination": {"maxTotalHits": engine.max_total_hits()},
    }
    engine._ensure_index("books")
    index.update_filterable_attributes.assert_not_called()
    index.update_searchable_attributes.assert_not_called()
    index.update_pagination_settings.assert_not_called()
    engine._ensured.clear()
    index.get_settings.return_value["searchableAttributes"].reverse()
    engine._ensure_index("books")
    index.update_searchable_attributes.assert_called_once_with(engine.SEARCHABLE_BOOKS)
