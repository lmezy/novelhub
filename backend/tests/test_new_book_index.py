"""Latency-sensitive paths must still batch, respect commit boundaries and retain the full text."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from app.services.crawl_index import CrawlIndexBatch
from app.services.search import SearchService
from app.services.search_ngrams import chapter_gram_fields, field_grams


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


def engine(backlog=0):
    search = MagicMock(CHAPTER_BUFFER_SIZE=100, BOOK_BUFFER_SIZE=500)
    search.engine_backlog.return_value = backlog
    return search


@pytest.mark.asyncio
async def test_new_titles_and_later_first_chapters_do_not_wait_for_page_end():
    search = engine()
    batch = CrawlIndexBatch(search)
    try:
        await batch.book({"id": "older"}, previous={"id": "older"})
        for i in range(15):
            await batch.book({"id": str(i)}, is_new=True)
        await batch.book({"id": "0", "title": "修订"})
        await wait_until(lambda: search.index_books.called)
        search.index_books.assert_called_once()
        books = search.index_books.call_args.args[0]
        assert [doc["id"] for doc in books] == [str(i) for i in range(15)]
        assert books[0]["title"] == "修订"
        chapters = [{"id": str(i), "book_id": str(i)} for i in range(15)]
        await batch.chapters(chapters)
        await wait_until(lambda: search.index_chapters.called)
        search.index_chapters.assert_called_once_with(chapters)
        await batch.chapters([{"id": "later", "book_id": "0"}])
        assert not batch._fresh
    finally:
        await batch.close()
    assert search.index_chapters.call_count == 2
    assert search.index_books.call_count == 2
    assert search.index_books.call_args.args[0] == [{"id": "older"}]
    assert search.index_books.call_args.kwargs["unchanged"] == {"older"}


@pytest.mark.asyncio
@pytest.mark.parametrize("backlog", [16184, None, OSError("offline")])
async def test_busy_or_unavailable_queue_keeps_one_batch_until_close(backlog):
    search = engine(backlog)
    if isinstance(backlog, Exception):
        search.engine_backlog.side_effect = backlog
    batch = CrawlIndexBatch(search)
    try:
        await batch.book({"id": "new"}, is_new=True)
        await batch.chapters([{"id": "one", "book_id": "new"}])
        await wait_until(lambda: search.engine_backlog.called)
        await batch.book({"id": "next"}, is_new=True)
        search.index_books.assert_not_called()
        search.index_chapters.assert_not_called()
    finally:
        await batch.close()
    search.index_books.assert_called_once()
    assert [doc["id"] for doc in search.index_books.call_args.args[0]] == ["new", "next"]
    search.index_chapters.assert_called_once()


@pytest.mark.asyncio
async def test_full_chapter_batch_cannot_overtake_its_new_book():
    search = engine()
    search.CHAPTER_BUFFER_SIZE = 3
    batch = CrawlIndexBatch(search)
    try:
        await batch.book({"id": "b"}, is_new=True)
        await batch.chapters([{"id": str(i), "book_id": "b"} for i in range(7)])
    finally:
        await batch.close()
    assert [call[0] for call in search.method_calls if call[0].startswith("index_")] == [
        "index_books", "index_chapters", "index_chapters", "index_chapters",
    ]
    assert [len(c.args[0]) for c in search.index_chapters.call_args_list] == [3, 3, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("index", ["books", "chapters"])
async def test_failed_early_write_still_gets_page_exit_attempt(index):
    search = engine()
    failed = getattr(search, f"index_{index}")
    failed.side_effect = [OSError(), OSError(), None]
    batch = CrawlIndexBatch(search)
    book = {"id": "new"}
    chapter = {"id": "first", "book_id": "new"}
    try:
        await batch.book(book, is_new=True)
        await batch.chapters([chapter])
        await wait_until(lambda: failed.call_count == 2)
    finally:
        await batch.close()
    expected = book if index == "books" else chapter
    assert [call.args[0] for call in failed.call_args_list] == [[expected]] * 3


def test_chapter_grams_follow_field_values_and_are_computed_once_per_batch():
    search = SearchService()
    search._ensured.add("chapters")
    docs = [
        dict(id=str(i), title=f"第{i}章", book_id="a", book_title="初稿" if i < 2 else "定稿",
             book_author="林", owner_id="u", is_public=False, content="未删减的正文" * 100)
        for i in range(4)
    ]
    with (
        patch("app.services.search_ngrams.field_grams", wraps=field_grams) as grams,
        patch.object(search, "_add_documents") as submit,
    ):
        search.index_chapters(docs)
    assert grams.call_count == len(docs) + 3
    assert submit.call_args.args[1] == [{**doc, **chapter_gram_fields(doc)} for doc in docs]
    assert all("title_grams" not in doc for doc in docs)
