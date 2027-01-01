import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services import library_jobs, rag_jobs, reclassify_progress, search_index


@pytest.mark.parametrize("jobs", [rag_jobs, library_jobs])
def test_job_state_recovers_and_ignores_unknown_fields(jobs, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    path = jobs.state_path()
    for content in ["{", "null", "[]"]:
        path.write_text(content, encoding="utf-8")
        assert jobs.read_state() == jobs.empty_state()
    saved = jobs._write(dict(message="已写入", queue=None, recent_errors=1, obsolete=True))
    state = jobs.read_state()
    assert state == dict(jobs.empty_state(), message="已写入", updated_at=saved["updated_at"])
    assert not path.with_suffix(".tmp").exists()


@pytest.mark.parametrize("rebuild", [True, False])
def test_heartbeat_and_percent_are_specific_to_the_task(rebuild, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    if rebuild:
        write = search_index.write_rebuild_progress
        read = search_index.read_rebuild_progress
        path = search_index.rebuild_state_path()
        counts = dict(documents_done=5, documents_total=4)
    else:
        write = reclassify_progress.write_progress
        read = reclassify_progress.read_progress
        path = reclassify_progress.state_path()
        counts = dict(books_done=5, books_total=4)
    initial = write(dict(running=True, heartbeat=1, **counts))
    assert initial["heartbeat"] > 1
    assert initial["percent"] == (125.0 if rebuild else 100.0)
    write(dict(message="继续"))
    current = read()
    assert current["running"] and current["message"] == "继续"
    assert "heartbeat" not in current
    path.write_text(json.dumps(dict(initial, heartbeat="invalid")), encoding="utf-8")
    stale = read()
    assert stale["phase"] == "stale" and not stale["running"]
    assert ("重建索引" if rebuild else "重新识别") in stale["error"]


@pytest.mark.parametrize("rebuild", [False, True])
def test_progress_throttle_cancellation_and_expiry(rebuild, tmp_path, monkeypatch):
    storage = tmp_path / "data"
    monkeypatch.setattr(settings, "STORAGE_PATH", str(storage))
    clock = 10000.0
    monkeypatch.setattr("time.time", lambda: clock)
    if rebuild:
        service = search_index.SearchIndexMixin()
        publish = service.rebuild_progress_callback()
        read, cancel = search_index.read_rebuild_progress, service.cancel_rebuild
    else:
        publish = reclassify_progress.progress_callback()
        read, cancel = reclassify_progress.read_progress, reclassify_progress.cancel
    assert cancel() == read()
    assert not storage.exists()
    publish(dict(running=True, phase="running", message="a"))
    clock += 0.6
    publish(dict(message="b"))
    assert read()["message"] == ("a" if rebuild else "b")
    forced = dict(message="c", force=True)
    publish(forced)
    assert ("force" in forced) == rebuild
    assert read()["message"] == "c"
    assert cancel()["cancel_requested"] and read()["running"]
    clock += 650
    assert read()["running"] == rebuild
    clock += 300
    assert read()["phase"] == "stale"


@pytest.mark.asyncio
async def test_reclassification_starts_once_and_publishes_cancelled_result(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    ready = asyncio.Event()
    resume = asyncio.Event()

    async def run(db, *, progress, should_stop, **options):
        assert options == dict(scan_content=True, source_id="s", force=False)
        progress(dict(books_total=4, books_done=2, force=True))
        ready.set()
        await resume.wait()
        assert should_stop()
        return dict(cancelled=True, updated=1)

    service = AsyncMock(side_effect=run)
    monkeypatch.setattr(reclassify_progress, "run_reclassify", service)
    options = dict(scan_content=True, source_id="s", force=False)
    first = reclassify_progress.start(**options)
    assert first["running"] and first["phase"] == "starting"
    await asyncio.wait_for(ready.wait(), timeout=5)
    assert reclassify_progress.start(**options)["percent"] == 50.0
    assert reclassify_progress.cancel()["cancel_requested"]
    resume.set()
    await asyncio.gather(*reclassify_progress._TASKS)
    service.assert_awaited_once()
    state = reclassify_progress.read_progress()
    assert state["phase"] == "cancelled" and not state["running"]
    assert state["updated"] == 1 and state["finished_at"]
