"""Progress plumbing for the novel/comic re-classification.

Same shape as the search-index rebuild: the state lives in a JSON file inside
the storage volume rather than in a module global, because the endpoint that
answers the progress poll may be served by a *different* uvicorn worker (the
NAS runs ``--workers 2``) and a global would answer "not running" half the time.

Re-classification reads several chapters of every book, so on a 46 000-book
library it is minutes of work -- long enough to outlive a gateway timeout and
long enough that "did it finish?" is a real question.
"""

import asyncio
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from app.core.config import settings
from app.services import job_progress

STATE_FILE = ".reclassify-progress.json"
#: A run publishes at most this often (phase changes ignore the throttle).
PUBLISH_THROTTLE_SECONDS = 0.5
#: A "running" state whose heartbeat is older than this means the process died.
STALE_SECONDS = 600


def state_path() -> Path:
    return Path(settings.STORAGE_PATH) / STATE_FILE


def empty_progress() -> dict[str, Any]:
    return job_progress.initial(books_total=0, books_done=0, updated=0, scanned=0, percent=0.0, result=None)


def read_progress() -> dict[str, Any]:
    return job_progress.read(
        state_path(), empty_progress(), stale_after=STALE_SECONDS,
        stale_message="上一次识别没有正常结束（进程/容器重启过）。可以直接重新点「重新识别」。",
    )


def write_progress(update: dict[str, Any]) -> dict[str, Any]:
    return job_progress.update_progress(
        state_path(), read_progress(), update, counter="books", label="reclassify progress", cap_percent=True,
    )


def progress_callback() -> Callable[[dict[str, Any]], None]:
    """A throttled writer for ``reclassify_books(progress=...)``."""
    return job_progress.throttled_writer(write_progress, PUBLISH_THROTTLE_SECONDS)


def should_stop() -> bool:
    return bool(read_progress().get("cancel_requested"))


#: Strong references to in-flight runs: ``asyncio`` keeps only weak ones.
_TASKS: set[asyncio.Task] = set()


def start(*, scan_content: bool, source_id: str | None, force: bool) -> dict[str, Any]:
    """Kick off a background run and return the initial progress.

    Returns the progress of the *already running* run when one is in flight, so
    two clicks cannot start two runs over the same books.
    """
    return job_progress.start(
        read_progress, write_progress, lambda: _run(scan_content, source_id, force), _TASKS,
        message="已开始，正在统计书目…", books_total=0, updated=0, scanned=0,
    )


def cancel() -> dict[str, Any]:
    """Ask the running re-classification to stop at its next chunk boundary."""
    return job_progress.cancel(read_progress(), write_progress)


async def run_reclassify(
    db,
    *,
    scan_content: bool,
    source_id: str | None,
    force: bool,
    progress=None,
    should_stop=None,
) -> dict[str, Any]:
    """Reclassify, then refresh just the search documents whose kind moved.

    Shared by the blocking endpoint and the background runner so both report
    the same numbers.
    """
    from app.services.book_kind import reclassify_books
    from app.services.search import search_service

    result = await reclassify_books(
        db,
        scan_content=scan_content,
        source_id=source_id,
        force=force,
        progress=progress,
        should_stop=should_stop,
    )
    changed = result.pop("changed_book_ids", [])
    try:
        # Only the books whose kind actually moved need touching in the index,
        # otherwise a re-classified comic keeps showing up in novel results.
        result["index"] = await search_service.sync_book_kinds(book_ids=changed)
    except Exception as exc:
        # The DB side already succeeded; report the index problem instead of
        # failing the whole request.
        result["index"] = {"error": str(exc)}
    return result


async def _run(scan_content: bool, source_id: str | None, force: bool) -> None:
    """Run to completion in the background, publishing progress and failures."""
    from app.core.database import SessionLocal

    publish = progress_callback()
    try:
        async with SessionLocal() as db:
            result = await run_reclassify(
                db,
                scan_content=scan_content,
                source_id=source_id,
                force=force,
                progress=publish,
                should_stop=should_stop,
            )
    except Exception as exc:
        logger.exception("Book kind re-classification failed")
        write_progress(job_progress.finished(
            "failed", f"识别失败：{exc}", error=str(exc) or type(exc).__name__, force=True,
        ))
        return

    updated = result.get("updated", 0)
    if result.get("cancelled"):
        write_progress(job_progress.finished(
            "cancelled", f"识别已取消（已改的 {updated} 本保留）", updated=updated, force=True,
        ))
        return

    books = result.get("books", 0)
    write_progress(job_progress.finished(
        "done",
        f"完成：共 {books} 本，小说 {result.get('novels', 0)} 本 / 漫画 {result.get('comics', 0)} 本，"
        f"本次修正 {updated} 本",
        books_done=books, updated=updated, scanned=result.get("scanned", 0),
        percent=100.0, result=result, force=True,
    ))
    logger.info(
        "Book kind re-classification finished: {} books, {} changed",
        books, updated,
    )
