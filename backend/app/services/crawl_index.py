"""Coalesce the committed writes of one catalog page, including parallel books."""

import asyncio
from typing import TYPE_CHECKING

from loguru import logger

from app.services.search_index import same_book_document

if TYPE_CHECKING:
    from app.services.search import SearchService


class CrawlIndexBatch:
    # A slow fetch of the next book must not hold the previous book hostage.
    FLUSH_INTERVAL = 30

    def __init__(self, search: "SearchService"):
        self.search = search
        self._books: dict[str, dict] = {}
        self._unchanged: set[str] = set()
        self._chapters: dict[str, dict] = {}
        self._reconcile: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._closed = asyncio.Event()
        self._worker = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while not self._closed.is_set():
            try:
                await asyncio.wait_for(self._closed.wait(), timeout=self.FLUSH_INTERVAL)
            except TimeoutError:
                await self.flush()
        await self.flush()

    async def close(self) -> None:
        """Called after the page's last producer exits, including cancellation."""
        self._closed.set()
        await asyncio.shield(self._worker)

    async def book(self, doc: dict, *, previous: dict | None = None) -> None:
        async with self._lock:
            key = doc["id"]
            # Comparing only to Meilisearch can lose a change back to an old
            # title while the intermediate title is still in its task queue.
            if key not in self._books and previous and same_book_document(previous, doc):
                self._unchanged.add(key)
            else:
                self._unchanged.discard(key)
            self._books[key] = doc
            if len(self._books) >= self.search.BOOK_BUFFER_SIZE:
                await self._flush()

    async def chapters(self, docs: list[dict]) -> None:
        async with self._lock:
            for doc in docs:
                self._chapters[doc["id"]] = doc
                if len(self._chapters) >= self.search.CHAPTER_BUFFER_SIZE:
                    await self._send(self.search.index_chapters, self._chapters)

    async def reconcile(self, doc: dict) -> None:
        async with self._lock:
            self._reconcile[doc["id"]] = doc
            if len(self._reconcile) >= self.search.BOOK_BUFFER_SIZE:
                await self._flush()

    @staticmethod
    async def _send(write, pending: dict[str, dict], **kwargs) -> None:
        if not pending:
            return
        docs = list(pending.values())
        # Retrying a committed batch by document ID is idempotent. A failure
        # of one index must still let the other document types through.
        for attempt in range(2):
            try:
                await asyncio.to_thread(write, docs, **kwargs)
                break
            except Exception as exc:
                if attempt:
                    logger.warning("Could not submit {} documents to {}: {}", len(docs), write, exc)
                else:
                    await asyncio.sleep(0.5)
        pending.clear()

    async def _flush(self) -> None:
        await self._send(self.search.index_books, self._books, unchanged=self._unchanged)
        self._unchanged = set()
        await self._send(self.search.index_chapters, self._chapters)
        await self._send(self.search.reconcile_books, self._reconcile)

    async def flush(self) -> None:
        async with self._lock:
            await self._flush()
