"""Coalesce the committed writes of one catalog page, including parallel books."""

import asyncio
from math import inf
from typing import TYPE_CHECKING

from loguru import logger

from app.services.search_index import same_book_document

if TYPE_CHECKING:
    from app.services.search import SearchService


class CrawlIndexBatch:
    # A slow fetch of the next book must not hold the previous book hostage.
    FLUSH_INTERVAL = 30
    # Publish fresh titles and first committed chapters in short bursts.
    # When Meilisearch falls behind, keep the normal page-sized batches.
    NEW_BOOK_DELAY = 0.075
    BUSY_RECHECK = 5

    def __init__(self, search: "SearchService"):
        self.search = search
        self._books: dict[str, dict] = {}
        self._unchanged: set[str] = set()
        self._chapters: dict[str, dict] = {}
        self._reconcile: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._fresh: set[str] = set()
        self._wake = asyncio.Event()
        self._closed = False
        self._early = inf
        self._worker = asyncio.create_task(self._run())

    def _expedite(self) -> None:
        # A continuous stream of new books must not push the deadline back.
        if self._early == inf:
            self._early = asyncio.get_running_loop().time() + self.NEW_BOOK_DELAY
            self._wake.set()

    async def _run(self) -> None:
        now = asyncio.get_running_loop().time
        regular = now() + self.FLUSH_INTERVAL
        while not self._closed:
            delay = min(regular, self._early) - now()
            if delay > 0:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), delay)
                except TimeoutError:
                    pass
            elif now() >= regular:
                await self.flush()
                regular = now() + self.FLUSH_INTERVAL
            else:
                # Probe outside the write lock. A slow engine must not stall
                # producers or turn a queue of small writes into more of them.
                try:
                    backlog = await asyncio.wait_for(
                        asyncio.to_thread(self.search.engine_backlog, timeout=1), timeout=1,
                    )
                except Exception as exc:
                    logger.debug("Could not check index queue for new books: {}", exc)
                    backlog = None
                if not isinstance(backlog, int) or backlog > 2:
                    self._early = now() + self.BUSY_RECHECK
                    continue
                async with self._lock:
                    self._early = inf
                    await self._send_fresh_books()
                    if any(doc.get("book_id") in self._fresh for doc in self._chapters.values()):
                        await self._send_chapters(early=True)
        await self.flush()

    async def close(self) -> None:
        """Called after the page's last producer exits, including cancellation."""
        self._closed = True
        self._wake.set()
        await asyncio.shield(self._worker)

    async def book(self, doc: dict, *, previous: dict | None = None, is_new: bool = False) -> None:
        async with self._lock:
            key = doc["id"]
            # Comparing only to Meilisearch can lose a change back to an old
            # title while the intermediate title is still in its task queue.
            if key not in self._books and previous and same_book_document(previous, doc):
                self._unchanged.add(key)
            else:
                self._unchanged.discard(key)
            self._books[key] = doc
            if is_new:
                self._fresh.add(key)
                self._expedite()
            if len(self._books) >= self.search.BOOK_BUFFER_SIZE:
                await self._flush()

    async def chapters(self, docs: list[dict]) -> None:
        async with self._lock:
            for doc in docs:
                self._chapters[doc["id"]] = doc
                if doc.get("book_id") in self._fresh:
                    self._expedite()
                if len(self._chapters) >= self.search.CHAPTER_BUFFER_SIZE:
                    # A large novel can fill the buffer before the timer fires.
                    await self._send_fresh_books()
                    await self._send_chapters()

    async def _send_fresh_books(self) -> None:
        keys = [key for key in self._books if key in self._fresh]
        if keys and await self._send(self.search.index_books, {k: self._books[k] for k in keys}):
            # On failure or cancellation leave the originals for the page flush.
            for key in keys:
                del self._books[key]
                self._unchanged.discard(key)

    async def _send_chapters(self, *, early: bool = False) -> None:
        # A full batch supersedes any pending early wake-up. Only an early
        # attempt can keep a failed batch without exceeding the size limit.
        self._early = inf
        owners = {doc.get("book_id") for doc in self._chapters.values()}
        sent = await self._send(self.search.index_chapters, self._chapters, retain_on_error=early)
        if sent or not early:
            self._fresh.difference_update(owners)

    async def reconcile(self, doc: dict) -> None:
        async with self._lock:
            self._reconcile[doc["id"]] = doc
            if len(self._reconcile) >= self.search.BOOK_BUFFER_SIZE:
                await self._flush()

    @staticmethod
    async def _send(write, pending: dict[str, dict], *, retain_on_error=False, **kwargs) -> bool:
        if not pending:
            return True
        docs = list(pending.values())
        # Retrying a committed batch by document ID is idempotent. A failure
        # of one index must still let the other document types through.
        for attempt in range(2):
            try:
                await asyncio.to_thread(write, docs, **kwargs)
                pending.clear()
                return True
            except Exception as exc:
                if attempt:
                    logger.warning("Could not submit {} documents to {}: {}", len(docs), write, exc)
                else:
                    await asyncio.sleep(0.5)
        if not retain_on_error:
            pending.clear()
        return False

    async def _flush(self) -> None:
        self._early = inf
        await self._send(self.search.index_books, self._books, unchanged=self._unchanged)
        self._unchanged = set()
        await self._send_chapters()
        await self._send(self.search.reconcile_books, self._reconcile)

    async def flush(self) -> None:
        async with self._lock:
            await self._flush()
