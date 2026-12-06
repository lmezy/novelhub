"""Regressions for the joined-eager ``Book.tags`` load.

``Book.tags`` is ``lazy="joined"``, so SQLAlchemy refuses to consume the Result
of ``select(Book)`` unless ``.unique()`` was called:

    InvalidRequestError: The unique() method must be invoked on this Result...

``/rag/library/search`` only reached that query when at least one profile
segment matched -- an empty library returned ``{"items": []}`` happily -- so the
endpoint 500ed for exactly the users who had built a library profile.  The same
omission sat in ``RAGService.list_indexed_books`` (the admin "indexed books"
list).

These tests drive a real (in-memory) ORM session, because the regression lives
in how the Result is consumed: a mocked session accepts any code shape and
proves nothing.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.routes import rag as rag_routes
from app.core.database import get_db
from app.main import app
from app.models import Book, BookTag, Chapter, ChapterEmbedding, Tag
from app.services import book_profiles, discovery, discovery_ai, rag_jobs
from app.services.ai_client import AIError, LLMResult
from app.services.auth import get_current_user, require_admin
from app.services.rag import RAGService


async def _seed_books(Session, *books) -> None:
    async with Session() as session:
        session.add_all(list(books))
        await session.commit()


def _patch_library_search(monkeypatch, session_factory, hits, *, vector=None, chat_enabled=False):
    class _Cfg:
        embeddings_supported = True
        configured = chat_enabled
        context_chars = 24000
        timeout = 120
        effective_embedding_model = "bge-m3"
        embedding_space = "test-space"

    async def _fake_config(db):
        return _Cfg()

    async def _fake_seed_profile(db, book_id, *, model, space):
        assert model == "bge-m3"
        return (vector if vector is not None else [0.01] * 1024), []

    async def _fake_similar(db, vector, *, model, space, user, limit=20, exclude_book_id=None, seen=(), exhaustive=False):
        assert model == "bge-m3"
        return [row for row in hits if row["book_id"] != exclude_book_id and row["book_id"] not in seen]

    async def _override_db():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(rag_routes, "get_ai_config", _fake_config)
    monkeypatch.setattr(book_profiles, "seed_profile", _fake_seed_profile)
    monkeypatch.setattr(book_profiles, "similar_books", _fake_similar)

    user = SimpleNamespace(
        id="u1", role="user", non_r18_enabled=True, r18_enabled=False
    )
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: user


async def _post_library_search(book_id: str | None, top_k: int = 12, query: str = "", **options):
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(
                "/api/rag/library/search",
                json={"book_id": book_id, "top_k": top_k, "query": query, **options},
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_library_search_returns_hits_for_books_with_tag_collections(
    monkeypatch, session_factory
):
    await _seed_books(
        session_factory,
        Tag(id="t1", name="都市"),
        Tag(id="t2", name="悬疑"),
        Book(id="seed", title="原书", is_public=True),
        Book(
            id="b1",
            title="深巷有雨",
            is_public=True,
            is_r18=False,
            tags=[BookTag(book_id="b1", tag_id="t1"), BookTag(book_id="b1", tag_id="t2")],
        ),
    )
    _patch_library_search(
        monkeypatch,
        session_factory,
        [
            {"book_id": "b1", "segment": 0, "similarity": 0.91, "excerpt": "雨夜的巷口"},
            {"book_id": "b1", "segment": 2, "similarity": 0.72, "excerpt": "旧伞下的约定"},
        ],
    )

    response = await _post_library_search("seed")

    assert response.status_code == 200, response.text
    payload = response.json()
    # Two matching segments of one book collapse into a single card.
    assert [item["book_id"] for item in payload["items"]] == ["b1"]
    assert payload["items"][0]["title"] == "深巷有雨"
    assert payload["items"][0]["similarity"] == 0.91
    assert payload["items"][0]["excerpt"] == "雨夜的巷口"


@pytest.mark.asyncio
async def test_library_search_drops_hidden_hits(monkeypatch, session_factory):
    """The same query must still filter invisible books out of the results."""
    await _seed_books(
        session_factory,
        Book(id="b2", title="隐藏的书", is_public=True, is_r18=False, hidden=True),
        Book(id="seed", title="原书", is_public=True),
    )
    _patch_library_search(
        monkeypatch,
        session_factory,
        [{"book_id": "b2", "segment": 0, "similarity": 0.9, "excerpt": "x"}],
    )

    response = await _post_library_search("seed")

    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


@pytest.mark.asyncio
async def test_library_search_requires_a_visible_seed_book(monkeypatch, session_factory):
    await _seed_books(session_factory, Book(id="hidden", title="已隔离", hidden=True))
    _patch_library_search(monkeypatch, session_factory, [])
    lookup = AsyncMock()
    monkeypatch.setattr(book_profiles, "seed_profile", lookup)

    response = await _post_library_search("hidden", query="雨夜")
    assert response.status_code == 404
    lookup.assert_not_awaited()


def _axis(index):
    vector = [0.0] * book_profiles.EMBEDDING_DIMS
    vector[index] = 1.0
    return vector


@pytest.mark.asyncio
async def test_fulltext_pages_group_chapters_before_limit_and_continue_past_100(monkeypatch, session_factory):
    docs = [dict(id=f"c{i}", book_id=f"b{i}", title=f"章{i}", _rankingScore=.8) for i in range(131)]
    await _seed_books(session_factory, *(Book(id=h["book_id"], title=h["title"]) for h in docs))
    local = discovery.search_service
    monkeypatch.setattr(local, "_ensure_index", lambda name: None)
    def index(name):
        def search(q, options):
            if name == local.INDEX_BOOKS:
                return {"hits": []}
            assert options["distinct"] == "book_id"
            start = options["offset"]
            return {"hits": docs[start:start + options["limit"]]}
        return SimpleNamespace(search=search)
    monkeypatch.setattr(local.client, "index", index)
    monkeypatch.setattr(local, "discovery_excerpts", lambda q, books: {c: q for c in books})
    seen = set()
    for page in range(6):
        _patch_library_search(monkeypatch, session_factory, [])
        response = await _post_library_search(None, 24, "雪", page=page, keyword_only=True)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["has_more"] == (page < 5)
        books = {item["book_id"] for item in data["items"]}
        assert not books & seen
        seen.update(books)
    assert len(seen) == len(docs)


@pytest.mark.asyncio
async def test_more_profiles_reuses_anchor_keeps_unverified_candidates(monkeypatch, session_factory):
    books = [Book(id=f"b{i}", title=str(i)) for i in range(53)]
    await _seed_books(session_factory, *books)
    rows = [dict(book_id=b.id, excerpt=b.title, similarity=.8) for b in books]
    intent = discovery_ai.SearchIntent(scene="雪山", avoid="")
    interpret = AsyncMock(return_value=intent)
    embed = AsyncMock(return_value=[_axis(0), _axis(1)])
    monkeypatch.setattr(discovery, "_embed", embed)
    monkeypatch.setattr(discovery_ai, "interpret", interpret)
    monkeypatch.setattr(discovery_ai, "verify", AsyncMock(return_value=[]))
    token, seen = None, []
    for page in range(3):
        _patch_library_search(monkeypatch, session_factory, rows, chat_enabled=True)
        response = await _post_library_search(None, 24, "暴雪", page=page, use_ai=True, seen_books=seen, anchor_token=token)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["has_more"] == (page < 2)
        assert data["ai_status"] == "verified" and all(not row["quote"] for row in data["items"])
        token = data["anchor_token"]
        seen.extend(row["book_id"] for row in data["items"])
    assert len(seen) == len(set(seen)) == 53
    embed.assert_awaited_once()
    interpret.assert_awaited_once()


@pytest.mark.asyncio
async def test_ai_focus_finds_evidence_before_top_k(monkeypatch, session_factory):
    query = "想看被抓的人靠挑拨守卫脱身，别靠武力。"
    scene = "囚徒离间看守，趁乱逃走"
    quote = "他故意让两名守卫互相猜疑，趁争吵逃离。"
    await _seed_books(session_factory, Book(id="seed", title="原书", is_public=True),
                      Book(id="wrong", title="冲突", is_public=True),
                      Book(id="right", title="逃脱", is_public=True, description=quote),
                      Book(id="hidden", title="隔离", hidden=True))
    _patch_library_search(monkeypatch, session_factory, [
        {"book_id": "hidden", "similarity": .98, "excerpt": "这段正文不可以发送"},
        {"book_id": "wrong", "similarity": .95, "excerpt": "两名守卫挑拨囚徒相互争斗。"},
        {"book_id": "right", "similarity": .70, "excerpt": "狱门打开。"},
    ], vector=_axis(2), chat_enabled=True)
    embed = AsyncMock(return_value=[_axis(0), _axis(1)])
    monkeypatch.setattr(discovery, "_embed", embed)
    recall = AsyncMock(wraps=book_profiles.similar_books)
    monkeypatch.setattr(book_profiles, "similar_books", recall)
    chat = AsyncMock(side_effect=[
        LLMResult(json.dumps({"scene": scene, "avoid": "依靠武力"})),
        LLMResult(json.dumps({"matches": [
            {"id": 77, "quote": quote}, {"id": 1, "quote": quote},
            {"id": 2, "quote": quote}, {"id": 2, "quote": quote},
        ]})),
    ])
    monkeypatch.setattr(discovery_ai, "LLMClient", lambda cfg: SimpleNamespace(chat=chat))
    response = await _post_library_search("seed", 1, query, use_ai=True)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["ai_status"] == "verified" and data["intent"]["scene"] == scene
    assert embed.await_args.args[1] == [query, scene]
    vector = recall.await_args.args[1]
    assert vector[1] > vector[2] > 0 and vector[0] > 0
    verification = json.loads(chat.await_args.args[0][1]["content"])
    assert verification["request"] == query and verification["intent"]["avoid"] == "依靠武力"
    assert len(verification["candidates"]) == 2 and "这段正文不可以发送" not in str(verification)
    assert [(r["book_id"], r["quote"], r["quote_source"]) for r in data["items"]] == [
        ("right", quote, "description")]


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_enabled,replies,status,expected_hits", [
    (False, [], "unconfigured", 1),
    (True, [AIError("offline")], "interpret_failed", 1),
    (True, ["garbled"], "interpret_failed", 1),
    (True, ['{"scene":"逃脱","avoid":""}', "garbled"], "verify_failed", 1),
    (True, ['{"scene":"逃脱","avoid":""}', '{"matches":[{"id":1,"quote":"虚构的引文"}]}'], "verify_failed", 1),
    (True, ['{"scene":"逃脱","avoid":""}', '{"matches":[]}'], "verified", 0),
])
async def test_ai_search_distinguishes_no_match_from_failure(
        monkeypatch, session_factory, chat_enabled, replies, status, expected_hits):
    await _seed_books(session_factory, Book(id="book", title="书", is_public=True))
    _patch_library_search(monkeypatch, session_factory, [
        {"book_id": "book", "similarity": .71, "excerpt": "侦探正在调查案件。"}
    ], chat_enabled=chat_enabled)
    chat = AsyncMock(side_effect=[LLMResult(r) if isinstance(r, str) else r for r in replies])
    monkeypatch.setattr(discovery_ai, "LLMClient", lambda cfg: SimpleNamespace(chat=chat))
    embed = AsyncMock(side_effect=lambda cfg, texts: [_axis(0) for _ in texts])
    monkeypatch.setattr(discovery, "_embed", embed)
    response = await _post_library_search(None, query="如何脱困", use_ai=True)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["ai_status"] == status and len(data["items"]) == expected_hits
    assert chat.await_count == len(replies)
    if status in {"unconfigured", "interpret_failed"}:
        assert embed.await_args.args[1] == ["如何脱困"]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_ai,supported,with_seed", [
    (False, True, False), (False, True, True), (True, False, True), (True, True, False),
])
async def test_keyword_search_survives_unavailable_providers(monkeypatch, session_factory, use_ai, supported, with_seed):
    await _seed_books(session_factory, Book(id="seed", title="原书", description="运送药品"),
                      Book(id="book", title="孤岛"), Book(id="hidden", title="隔离", hidden=True),
                      Book(id="comic", title="漫画", kind="comic"))
    _patch_library_search(monkeypatch, session_factory, [])
    config = AsyncMock(return_value=SimpleNamespace(embeddings_supported=supported, configured=False))
    monkeypatch.setattr(rag_routes, "get_ai_config", config)
    embed = AsyncMock(side_effect=AIError("provider offline"))
    monkeypatch.setattr(discovery, "_embed", embed)
    monkeypatch.setattr(discovery_ai, "interpret", AsyncMock(side_effect=AssertionError("unexpected AI call")))
    index = Mock()
    local = discovery.search_service
    monkeypatch.setattr(local, "_ensure_index", lambda name: None)
    monkeypatch.setattr(local.client, "index", index)
    metadata = [{"id": key, "_rankingScore": .7} for key in ("hidden", "comic", "book")]
    chapter = {"id": "c1", "book_id": "book", "title": "风雪", "_rankingScore": .9}
    hits = [dict(chapter, id="hidden-chapter", book_id="hidden"), chapter]
    cropped = dict(chapter, _formatted={"content": "暴雪封住了孤岛"})
    index.return_value.search.side_effect = [{"hits": metadata}, {"hits": hits}, {"hits": [cropped]}]
    response = await _post_library_search("seed" if with_seed else None, query="暴雪", use_ai=use_ai)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["search_mode"] == "keyword"
    assert data["ai_status"] == ("local_fallback" if use_ai else "off")
    assert [(item["book_id"], item["excerpt"]) for item in data["items"]] == [("book", "暴雪封住了孤岛")]
    assert embed.await_count == int(use_ai and supported)
    if not use_ai:
        config.assert_not_awaited()
    _, recall, hydrate = index.return_value.search.call_args_list
    text, options = recall.args
    assert "attributesToCrop" not in options
    assert hydrate.args[1]["filter"] == 'id IN ["c1"]'
    assert "excerpts;dur=" in response.headers["server-timing"]
    assert text.startswith("暴雪") and ("运送药品" in text) == with_seed
    assert "is_r18 = false" in options["filter"][0]
    assert ('book_id != "seed"' in options["filter"]) == with_seed


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["interpret", "embed", "verify"])
async def test_slow_discovery_provider_falls_back(monkeypatch, session_factory, stage):
    _patch_library_search(monkeypatch, session_factory, [
        {"book_id": "book", "similarity": .8, "excerpt": "绕道过桥"}
    ], chat_enabled=True)
    await _seed_books(session_factory, Book(id="book", title="书", is_public=True))
    never = asyncio.Event()
    async def chat(messages, **kwargs):
        if stage == "interpret" or (stage == "verify" and "candidates" in messages[-1]["content"]):
            await never.wait()
        return LLMResult('{"scene":"过桥","avoid":""}')

    async def embed(texts, *, batch_size, retries):
        assert retries == 0
        if stage == "embed":
            await never.wait()
        return [_axis(0) for _ in texts]

    client = SimpleNamespace(chat=chat, embed=embed)
    monkeypatch.setattr(discovery_ai, "LLMClient", lambda cfg: client)
    monkeypatch.setattr(discovery, "LLMClient", lambda cfg: client)
    monkeypatch.setattr(discovery_ai, "INTERPRET_TIMEOUT", .02)
    monkeypatch.setattr(discovery_ai, "VERIFY_TIMEOUT", .02)
    monkeypatch.setattr(discovery, "EMBED_TIMEOUT", .02)
    monkeypatch.setattr(discovery, "keyword_search", AsyncMock(return_value=[]))
    response = await asyncio.wait_for(_post_library_search(None, query="过桥", use_ai=True), timeout=2)
    assert response.status_code == 200, response.text
    expected = {"interpret": "interpret_failed", "embed": "local_fallback", "verify": "verify_failed"}
    assert response.json()["ai_status"] == expected[stage]


@pytest.mark.asyncio
async def test_seed_with_ai_off_never_reembeds_legacy_passages(monkeypatch, session_factory):
    await _seed_books(session_factory, Book(id="seed", title="原书"),
                      Chapter(id="c", book_id="seed", chapter_number=1),
                      ChapterEmbedding(id="e", book_id="seed", chapter_id="c", chunk_index=0,
                                       content="只有旧索引", embedding=_axis(0)))
    _patch_library_search(monkeypatch, session_factory, [], vector=[])
    monkeypatch.setattr(discovery, "_embed", AsyncMock(side_effect=AssertionError("unexpected embedding")))
    fallback = AsyncMock(return_value=[])
    monkeypatch.setattr(discovery, "keyword_search", fallback)
    response = await _post_library_search("seed", use_ai=False)
    assert response.status_code == 200, response.text
    assert response.json()["search_mode"] == "keyword"
    fallback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_book", [True, False])
async def test_rerank_before_top_k_uses_chapter_evidence(monkeypatch, session_factory, with_book):
    seed, winner, baseline = ("seed", "late", "baseline")
    scene = "暴雪封住隧道，运送药品的小队改道穿过冰湖。"
    await _seed_books(session_factory,
        *(Book(id=i, title=i, is_public=True) for i in (seed, winner, baseline)),
        Chapter(id="c", book_id=winner, chapter_number=9, title="渡湖"),
        ChapterEmbedding(id="e", book_id=winner, chapter_id="c", chunk_index=0,
                         content=scene, embedding=_axis(0), embedding_space="test-space"))
    _patch_library_search(monkeypatch, session_factory, [
        {"book_id": baseline, "similarity": 0.74, "excerpt": "酒馆"},
        {"book_id": winner, "similarity": 0.70, "excerpt": "大雪"},
    ], vector=_axis(0))
    embed = AsyncMock(return_value=[_axis(1 if with_book else 0)])
    monkeypatch.setattr(discovery, "_embed", embed)
    # With both inputs, the scene vector is orthogonal to the source book.
    # Dropping the book anchor would leave the profile-only title in first place.
    response = await _post_library_search(seed if with_book else None, 1, "钟楼的秘密")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source_title"] == (seed if with_book else None)
    assert [row["book_id"] for row in data["items"]] == [winner]
    assert data["items"][0]["chapter_title"] == "渡湖"
    assert data["items"][0]["excerpt"] == scene
    assert embed.await_count == 1


@pytest.mark.asyncio
async def test_legacy_text_matches_without_using_unknown_or_wrong_space_vectors(monkeypatch, session_factory):
    scene = "快递员误入回廊深处的失物博物馆"
    books = ["seed", "other", "legacy"]
    await _seed_books(session_factory, *(Book(id=i, title=i, is_public=True) for i in books))
    for book_id, content, space in [
        ("seed", scene, None), ("other", "夏日海滩冲浪", "different-endpoint"), ("legacy", scene, None),
    ]:
        await _seed_books(session_factory, Chapter(id=book_id, book_id=book_id, chapter_number=1),
                         ChapterEmbedding(id=book_id, book_id=book_id, chapter_id=book_id, chunk_index=0,
                                          content=content, embedding=_axis(0), embedding_space=space))
    _patch_library_search(monkeypatch, session_factory, [
        {"book_id": "other", "similarity": 0.72, "excerpt": "海浪"},
        {"book_id": "legacy", "similarity": 0.70, "excerpt": "来信"},
    ], vector=_axis(0))
    embed = AsyncMock(side_effect=AssertionError("已有画像的原书不需要在线向量请求"))
    monkeypatch.setattr(discovery, "_embed", embed)
    response = await _post_library_search("seed")
    assert response.status_code == 200, response.text
    first, second = response.json()["items"]
    assert (first["book_id"], first["chapter_id"], first["excerpt"]) == ("legacy", "legacy", scene)
    assert second["chapter_id"] is None and second["similarity"] == 0.72
    embed.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("space,expected_calls", [("test-space", 0), (None, 1)])
async def test_seed_with_only_chapters_can_search(monkeypatch, session_factory, space, expected_calls):
    await _seed_books(session_factory, Book(id="seed", title="雪线", is_public=True),
        Chapter(id="c", book_id="seed", chapter_number=1),
        ChapterEmbedding(id="e", book_id="seed", chapter_id="c", chunk_index=0,
                         content="攀上雪峰", embedding=_axis(0), embedding_space=space))
    _patch_library_search(monkeypatch, session_factory, [], vector=[])
    embed = AsyncMock(return_value=[_axis(1)])
    monkeypatch.setattr(discovery, "_embed", embed)
    response = await _post_library_search("seed")
    assert response.status_code == 200, response.text
    assert embed.await_count == expected_calls
    if expected_calls:
        assert embed.await_args.args[1] == ["攀上雪峰"]


@pytest.mark.asyncio
async def test_list_indexed_books_titles_come_from_a_column_query(session_factory):
    """The admin list only needs id/title; it must not load ``Book`` entities."""
    async with session_factory() as session:
        session.add(
            Book(
                id="b3",
                title="带标签的书",
                is_public=True,
                is_r18=False,
                tags=[BookTag(book_id="b3", tag_id="t3")],
            )
        )
        session.add(Tag(id="t3", name="都市"))
        session.add_all(
            [
                ChapterEmbedding(id="e1", book_id="b3", chapter_id="c1", chunk_index=0),
                ChapterEmbedding(id="e2", book_id="b3", chapter_id="c2", chunk_index=0),
            ]
        )
        await session.commit()

    async with session_factory() as session:
        entries = await RAGService(session).list_indexed_books()

    assert [entry["book_id"] for entry in entries] == ["b3"]
    assert entries[0]["title"] == "带标签的书"
    assert entries[0]["chunks"] == 2
    assert entries[0]["chapters"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["unindexed", "book_ids"])
async def test_batch_accepts_zero_limits_via_admin_endpoint(scope, session_factory, monkeypatch, tmp_path):
    await _seed_books(
        session_factory,
        Book(id="first", title="第一本", kind="novel"),
        Book(id="second", title="第二本", kind="novel"),
        Book(id="comic", title="漫画", kind="comic"),
        Chapter(id="c1", book_id="first", chapter_number=1, content_path="/first"),
        Chapter(id="c2", book_id="second", chapter_number=1, content_path="/second"),
        Chapter(id="c3", book_id="comic", chapter_number=1, content_path="/comic"),
    )

    async def override_db():
        async with session_factory() as session:
            yield session

    monkeypatch.setattr(rag_jobs.settings, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(rag_jobs, "ensure_worker", lambda: False)
    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    monkeypatch.setitem(app.dependency_overrides, require_admin, lambda: None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/rag/batch?include_queue=false",
            json={"limit": 0, "max_chunks": 0, "scope": scope, "book_ids": ["second", "first", "comic"]},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["queued"] == payload["candidates"] == 2
    assert "queue" not in payload["state"]
    queue = rag_jobs.read_state()["queue"]
    assert {item["book_id"] for item in queue} == {"first", "second"}
    assert all(item["max_chunks"] == 0 for item in queue)
    if scope == "book_ids":
        assert [item["book_id"] for item in queue] == ["second", "first"]


@pytest.mark.asyncio
async def test_chapter_index_excludes_comics_and_images(session_factory, tmp_path):
    # Sync writes comic panels as HTML, not only as Markdown image references.
    gallery = tmp_path / "gallery.md"
    gallery.write_text('# 全话阅读\n\n<img src="/panel.webp">\n第 1 页', encoding="utf-8")
    illustrated = tmp_path / "novel.md"
    paragraph = "黄昏时，她沿着石阶回到窗前，悄悄把书放回原位。" * 10
    illustrated.write_text(
        f'# 第一章\n\n&lt;img src=&quot;/cover.webp&quot;&gt;\n\n{paragraph}\n\n![插图](/picture.jpg)',
        encoding="utf-8",
    )
    await _seed_books(
        session_factory,
        Book(id="comic", title="画册", kind="comic"),
        Book(id="novel", title="故事", kind="novel"),
        Chapter(id="gallery", book_id="novel", chapter_number=1, content_path=str(gallery)),
        Chapter(id="prose", book_id="novel", chapter_number=2, content_path=str(illustrated)),
    )

    client = SimpleNamespace(embed=AsyncMock(return_value=[[1.0, 0.0]]))
    config = SimpleNamespace(effective_embedding_model="test-model", embedding_space="test-space")
    async with session_factory() as session:
        service = RAGService(session, config=config)
        service._client = AsyncMock(return_value=client)
        assert (await service.index_book("comic", force=True))["skipped"]
        service._client.assert_not_awaited()
        result = await service.index_book("novel", force=True)
        assert result["indexed_chapters"] == 1
        client.embed.assert_awaited_once_with([paragraph], batch_size=service.EMBED_BATCH_SIZE)
        rows = (await session.scalars(select(ChapterEmbedding))).all()
        assert [(row.chapter_id, row.content) for row in rows] == [("prose", paragraph)]
        assert rows[0].embedding_space == config.embedding_space
        session.add(ChapterEmbedding(
            id="old-gallery", book_id="novel", chapter_id="gallery", chunk_index=0,
            content='&lt;img src="/panel.webp"&gt;', embedding=[1.0, 0.0],
        ))
        await session.commit()
        assert [hit["chapter_id"] for hit in await service.search("novel", "她回哪里？")] == ["prose"]
