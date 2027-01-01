"""Exercise the indexing transaction with real chapter files and a local HTTP transport."""

import asyncio
import json
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models import Book, Chapter, ChapterEmbedding
from app.services.ai_client import AIError, LLMClient
from app.services.ai_config import AIConfig
from app.services.rag import RAGService


CONFIG = AIConfig(
    provider="custom", embedding_base_url="http://127.0.0.1:1/v1",
    embedding_model="local", embedding_api_key="local-key",
)


async def seed(session_factory, tmp_path, passages):
    async with session_factory() as db:
        db.add(Book(id="b", title="渡口"))
        for number, text in enumerate(passages, 1):
            path = tmp_path / f"{number}.md"
            path.write_text(f"# 第{number}章\n\n{text}", encoding="utf-8")
            db.add(Chapter(id=str(number), book_id="b", chapter_number=number, content_path=str(path)))
        db.add(ChapterEmbedding(
            id="old", book_id="b", chapter_id="1", content="旧版", embedding=[-1.0],
        ))
        await db.commit()


@pytest.mark.asyncio
async def test_rag_reuses_connections_preserves_positions_and_caps_work(session_factory, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "RAG_EMBED_CONCURRENCY", 2)
    monkeypatch.setattr(settings, "RAG_EMBED_BATCH_SIZE", 2)
    texts = ["涛声", "初晴", "涛声", "潮起", "潮起", "灯火", "渡船", "范围外"]
    await seed(session_factory, tmp_path, texts)
    calls = []
    second = asyncio.Event()

    async def handler(request):
        assert request.headers["authorization"] == "Bearer local-key"
        group = json.loads(request.content)["input"]
        calls.append(group)
        if len(calls) == 1:
            await asyncio.wait_for(second.wait(), timeout=2)
        else:
            second.set()
        return httpx.Response(200, json={"data": [
            {"index": i, "embedding": [float(texts.index(text)), 1.0]}
            for i, text in reversed(list(enumerate(group)))
        ]})

    transport = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with patch.object(LLMClient, "_client", return_value=transport) as opened:
        async with session_factory() as db:
            result = await RAGService(db, CONFIG).index_book("b", force=True, max_chunks=7)
    assert result["indexed_chapters"] == result["chunks"] == 7 and result["truncated"]
    assert calls == [["涛声", "初晴"], ["潮起"], ["灯火", "渡船"]]
    opened.assert_called_once()
    assert transport.is_closed
    async with session_factory() as db:
        rows = list(await db.scalars(select(ChapterEmbedding).order_by(ChapterEmbedding.chapter_id)))
        assert len(rows) == 7
        for i, row in enumerate(rows):
            assert (row.chapter_id, row.chunk_index, row.content) == (str(i + 1), 0, texts[i])
            assert row.embedding == [float(texts.index(texts[i])), 1.0]
            assert row.embedding_space == CONFIG.embedding_space


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_rag_failure_drains_other_requests_and_keeps_old_rows(session_factory, tmp_path, monkeypatch, cancel):
    monkeypatch.setattr(settings, "RAG_EMBED_CONCURRENCY", 2)
    monkeypatch.setattr(settings, "RAG_EMBED_BATCH_SIZE", 1)
    await seed(session_factory, tmp_path, ["第一", "第二", "第三", "第四", "不要请求"])
    waiting = asyncio.Event()
    drained = asyncio.Event()
    calls = []

    async def handler(request):
        text, = json.loads(request.content)["input"]
        calls.append(text)
        if text == "第三":
            await waiting.wait()
            if cancel:
                await asyncio.Event().wait()
            return httpx.Response(400, text="bad input")
        if text == "第四":
            waiting.set()
            try:
                await asyncio.Event().wait()
            finally:
                drained.set()
        return httpx.Response(200, json={"data": [{"embedding": [1.0]}]})

    transport = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with patch.object(LLMClient, "_client", return_value=transport):
        async with session_factory() as db, asyncio.timeout(4):
            task = asyncio.create_task(RAGService(db, CONFIG).index_book("b", force=True))
            await waiting.wait()
            if cancel:
                task.cancel()
            with pytest.raises(asyncio.CancelledError if cancel else AIError):
                await task
            assert drained.is_set() and transport.is_closed
            assert calls == ["第一", "第二", "第三", "第四"]
            # A later commit by the caller must not publish the successful first window.
            await db.commit()
    async with session_factory() as db:
        rows = list(await db.scalars(select(ChapterEmbedding)))
        assert [(row.id, row.content, row.embedding) for row in rows] == [("old", "旧版", [-1.0])]


@pytest.mark.asyncio
async def test_no_readable_prose_preserves_existing_index_without_opening_http(session_factory, tmp_path):
    await seed(session_factory, tmp_path, ["", "![插图](/cover.png)"])
    with patch.object(LLMClient, "_client") as opened:
        async with session_factory() as db:
            assert (await RAGService(db, CONFIG).index_book("b", force=True))["skipped"]
            assert await db.get(ChapterEmbedding, "old") is not None
    opened.assert_not_called()



@pytest.mark.asyncio
async def test_rate_limit_serializes_the_remaining_requests_for_this_book(monkeypatch):
    monkeypatch.setattr("app.services.ai_client.RETRY_BACKOFF_SECONDS", (0.0,))
    requests = active = peak = 0

    async def handler(request):
        nonlocal requests, active, peak
        requests += 1
        if requests == 1:
            return httpx.Response(429, text="slow down")
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.005)
        active -= 1
        return httpx.Response(200, json={"data": [{"embedding": [1.0]}]})

    client = LLMClient(CONFIG)
    transport = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with patch.object(client, "_client", return_value=transport):
        async with client.embedding_session():
            assert await client.embed(["第一"]) == [[1.0]]
            await asyncio.gather(*(client.embed([word]) for word in ("第二", "第三", "第四")))
    assert requests == 5 and peak == 1
    assert transport.is_closed and client._embedding_gate is None
