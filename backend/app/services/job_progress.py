"""Persist progress across workers. Each job owns its counters and locking policy."""

import asyncio
import json
import os
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from loguru import logger

from app.core.clock import naive_now


def initial(**fields) -> dict[str, Any]:
    return {
        "running": False,
        "phase": "idle",
        "started_at": None,
        "updated_at": None,
        "finished_at": None,
        "message": "",
        "error": None,
        "cancel_requested": False,
        **fields,
    }


def read(path: Path, defaults: dict, *, stale_after: float | None = None, stale_message: str = "") -> dict:
    """Only restore known fields. Heartbeats are private to the on-disk state."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return defaults
    if not isinstance(raw, dict):
        return defaults
    state = {key: raw.get(key, value) for key, value in defaults.items()}
    if stale_after is not None and state["running"]:
        try:
            heartbeat = float(raw.get("heartbeat") or 0)
        except (TypeError, ValueError):
            heartbeat = 0.0
        if time.time() - heartbeat > stale_after:
            state.update(running=False, phase="stale", error=stale_message)
    return state


def save(path: Path, state: dict, label: str) -> dict:
    """Publish atomically. A failed progress update must not abort the job."""
    state["updated_at"] = naive_now().isoformat(timespec="seconds")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as exc:
        logger.debug("Could not write {}: {}", label, exc)
    return state


def update_progress(path: Path, current: dict, update: dict, *, counter: str, label: str,
                    cap_percent: bool = False) -> dict:
    current.update(update)
    current["heartbeat"] = time.time()
    total = int(current.get(f"{counter}_total") or 0)
    done = int(current.get(f"{counter}_done") or 0)
    percent = 100.0 * done / total if total else 0.0
    current["percent"] = round(min(100.0, percent) if cap_percent else percent, 1)
    return save(path, current, label)


def start(
    read_state: Callable[[], dict], write_state: Callable[[dict], dict],
    run: Callable[[], Coroutine], tasks: set[asyncio.Task], *, message: str, **counters,
) -> dict:
    """Start once and hold the task until completion. Each job resets its own counters."""
    current = read_state()
    if current.get("running"):
        return current
    write_state(initial(
        running=True, phase="starting", started_at=naive_now().isoformat(timespec="seconds"),
        books_done=0, percent=0.0, result=None, message=message, **counters,
    ))
    task = asyncio.create_task(run())
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return read_state()


def cancel(current: dict, write_state: Callable[[dict], dict]) -> dict:
    if not current.get("running"):
        return current
    return write_state({"cancel_requested": True, "message": "已请求取消，等当前批次写完就停…"})


def throttled_writer(
    write_state: Callable[[dict], dict], interval: float, *, copy_update: bool = False,
) -> Callable[[dict], None]:
    last_write = 0.0

    def publish(update: dict) -> None:
        nonlocal last_write
        if copy_update:
            update = update.copy()
        forced = update.pop("force", False)
        now = time.time()
        if not forced and now - last_write < interval:
            return
        last_write = now
        write_state(update)

    return publish


def finished(phase: str, message: str, **fields) -> dict:
    return {
        "running": False, "phase": phase, "finished_at": naive_now().isoformat(timespec="seconds"),
        "message": message, **fields,
    }
