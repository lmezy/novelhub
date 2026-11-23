"""Book profiles (cross-book discovery): text building and job guard rails."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from app.api.routes.rag import LibraryBuildRequest
from app.core.config import settings
from app.models import Book, BookProfile, Chapter, ChapterEmbedding
from app.services.ai_config import AIConfig
from app.services.chapter_samples import sample_passages
from app.services import book_profiles, library_jobs, rag_jobs


def fake_book(**overrides):
    values = {
        "id": "b1",
        "title": "测试书名",
        "author_name": "某作者",
        "tag_names": ["都市", "r18"],
        "category_names": ["都市"],
        "description": "一句话简介",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def fake_chapters(count, size=0):
    return [
        SimpleNamespace(chapter_number=i + 1, content_path=f"p{i + 1}", size=size)
        for i in range(count)
    ]


# ---------------------------------------------------------------------------
# profile text
# ---------------------------------------------------------------------------


def test_pick_chapters_evenly_spreads_across_the_book():
    assert book_profiles.pick_chapters(list("abcdefghij"), 4) == ["a", "d", "g", "j"]
    assert book_profiles.pick_chapters(list("abc"), 4) == ["a", "b", "c"]


def test_profiles_represent_four_chapters_and_only_embed_metadata_once():
    book = fake_book()
    chapters = fake_chapters(12)
    read = lambda path: (f"第{path}章的正文。") * 220  # noqa: E731

    texts = book_profiles.segment_texts(book, chapters, read)

    assert len(texts) == 4
    for excerpt, path in zip(texts, ["p1", "p5", "p8", "p12"]):
        assert path in excerpt
        assert len(excerpt) == book_profiles.SEGMENT_CHARS
    inputs = book_profiles.embedding_inputs(book, texts)
    assert inputs[0].startswith("《测试书名》｜作者：某作者｜标签：都市、r18")
    assert inputs[0].endswith(texts[0])
    assert inputs[1:] == texts[1:]


def test_single_chapter_windows_include_distinct_late_scenes():
    book = fake_book(tag_names=[], category_names=[], description="")
    chapters = fake_chapters(1)
    read = lambda path: "".join(char * 4000 for char in "甲乙丙丁")  # noqa: E731

    texts = book_profiles.segment_texts(book, chapters, read)

    assert len(texts) == 4
    assert texts == [char * book_profiles.SEGMENT_CHARS for char in "甲乙丙丁"]


def test_sparse_downloads_and_duplicate_chapters():
    chapters = fake_chapters(99)
    for chapter in chapters:
        if chapter.chapter_number not in (7, 8, 13):
            chapter.content_path = None
    def read(path):
        return "矿井里挖出一块陨石。" if path == "p13" else "凌晨的矿井传来异响。"

    assert book_profiles.segment_texts(fake_book(), chapters, read) == [
        "凌晨的矿井传来异响。", "矿井里挖出一块陨石。",
    ]


def test_unreadable_chapters_yield_no_profile():
    book = fake_book()
    chapters = fake_chapters(3)

    def read(path):
        raise OSError("gone")

    assert book_profiles.segment_texts(book, chapters, read) == []


def test_profiles_use_prose_when_the_initial_sample_contains_galleries():
    chapters = fake_chapters(12)

    def read(path):
        if path == "p2":
            return "十年后，故乡的邮差寄来一封迟到的信。" * 30
        return '# 全话阅读\n\n<picture><source srcset="page.webp"><img src="page.jpg"></picture>\n第 1 页'

    assert book_profiles.segment_texts(fake_book(kind="comic"), chapters, read) == []
    assert book_profiles.segment_texts(fake_book(), chapters, lambda _: read("p1")) == []
    texts = book_profiles.segment_texts(fake_book(), chapters, read)
    assert any("故乡的邮差" in item for item in texts)
    assert all("page.jpg" not in item and "第 1 页" not in item for item in texts)


def test_vector_literal_round_trip():
    literal = book_profiles.vector_literal([0.5, -1.25, 3.0])
    assert literal == "[0.5000000,-1.2500000,3.0000000]"
    assert book_profiles.parse_vector_literal(literal) == [0.5, -1.25, 3.0]
    assert book_profiles.parse_vector_literal("") == []


# ---------------------------------------------------------------------------
# build job
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path))
    yield


def test_status_exposes_the_run_limits():
    limits = library_jobs.status()["limits"]
    assert limits["max_books_per_run"] is None
    assert limits["default_books_per_run"] == library_jobs.DEFAULT_BOOKS_PER_RUN
    assert limits["books_per_request"] == library_jobs.BOOKS_PER_REQUEST


def test_start_refuses_while_the_rag_queue_is_running():
    assert rag_jobs.acquire_file_lock(rag_jobs._lock_path())
    rag_jobs._write({**rag_jobs.empty_state(), "running": True})

    with pytest.raises(ValueError):
        library_jobs.start(limit=10)


@pytest.mark.parametrize("limit", [0, 50_001])
def test_start_preserves_the_requested_limit_and_writes_running_state(monkeypatch, limit):
    monkeypatch.setattr(library_jobs, "ensure_worker", lambda: True)

    request = LibraryBuildRequest(limit=limit)
    state = library_jobs.start(limit=request.limit)

    assert state["running"] is True
    assert state["limit"] == limit
    assert library_jobs.read_state()["phase"] == "running"


def test_candidate_query_all_omits_the_sql_limit():
    dialect = postgresql.dialect()
    full = book_profiles.candidate_query(force=False, limit=0, model="m", space="s").compile(dialect=dialect)
    bounded = book_profiles.candidate_query(force=False, limit=50_001, model="m", space="s").compile(dialect=dialect)

    assert "LIMIT" not in str(full)
    assert "LIMIT" in str(bounded)
    assert 50_001 in bounded.params.values()


@pytest.mark.asyncio
async def test_batch_keeps_scene_text_and_vectors_aligned_across_books(session_factory):
    books = [fake_book(id=i, title=i) for i in ["long", "empty", "short"]]
    chapters = {"long": "甲" * 4000 + "乙" * 4000, "short": "末班车消失在雨里。"}
    storage = SimpleNamespace(read_chapter=chapters.__getitem__)
    client = SimpleNamespace(cfg=SimpleNamespace(effective_embedding_model="m", embedding_space="s"))
    vectors = [[float(i)] * book_profiles.EMBEDDING_DIMS for i in range(3)]
    client.embed = AsyncMock(return_value=vectors)
    insert = AsyncMock()
    async with session_factory() as db:
        for book in books:
            db.add(Book(id=book.id, title=book.title))
            db.add(Chapter(id=book.id, book_id=book.id, chapter_number=1, content_path=book.id))
        await db.commit()
        await library_jobs._process_batch(db, books, client, storage, book_profiles.segment_texts, insert)

    # Duplicate passages in the long book collapse. The unreadable book
    # must consume no vectors between the other two books.
    long_texts = ["甲" * 900, "乙" * 900]
    short_texts = [chapters["short"]]
    client.embed.assert_awaited_once_with([
        *book_profiles.embedding_inputs(books[0], long_texts),
        *book_profiles.embedding_inputs(books[2], short_texts),
    ], batch_size=16)
    assert [(call.args[1:], call.kwargs) for call in insert.await_args_list] == [
        (("long", long_texts, vectors[:2]), {"model": "m", "space": "s"}),
        (("short", short_texts, vectors[2:]), {"model": "m", "space": "s"}),
    ]


@pytest.mark.asyncio
async def test_compatible_index_only_book_reuses_distributed_chapter_vectors(session_factory):
    cfg = AIConfig(embedding_model="m", embedding_base_url="https://local.example/v1")
    alternative = AIConfig(embedding_model="m", embedding_base_url="https://other.example/v1")
    assert cfg.embedding_space != alternative.embedding_space
    book = fake_book(id="indexed")
    header_vector = [0.25] * book_profiles.EMBEDDING_DIMS
    client = SimpleNamespace(cfg=cfg, embed=AsyncMock(return_value=[header_vector]))
    async with session_factory() as db:
        db.add(Book(id=book.id, title=book.title))
        db.add(Chapter(id="ch", book_id=book.id, chapter_number=1))
        for i in range(40):
            db.add(ChapterEmbedding(
                id=str(i), book_id=book.id, chapter_id="ch", chunk_index=i, content=f"第{i}处情节",
                embedding=[float(i + 1)] * book_profiles.EMBEDDING_DIMS, embedding_space=cfg.embedding_space,
            ))
        await db.commit()
        selected = await db.scalars(book_profiles.candidate_query(force=False, limit=1, model="m", space=cfg.embedding_space))
        assert [b.id for b in selected.unique()] == [book.id]
        sampled = await sample_passages(db, [book.id], alternative.embedding_space, limit=16)
        assert len(sampled) == 16
        assert [sampled[0].text, sampled[-1].text] == ["第0处情节", "第39处情节"]
        assert all(p.vector is None for p in sampled)
        prepared = await book_profiles.prepare_profiles(db, [book], {}, client)
    excerpts, vectors = prepared[book.id]
    assert len(excerpts) == 4
    assert excerpts[-1] == "第39处情节" and vectors[-1] == [40.0] * book_profiles.EMBEDDING_DIMS
    assert vectors[0] == header_vector
    client.embed.assert_awaited_once_with([book_profiles.metadata_line(book) + "\n\n第0处情节"], batch_size=16)


@pytest.mark.asyncio
async def test_incremental_build_selects_missing_old_and_other_model_profiles(session_factory):
    async with session_factory() as db:
        for book_id, model, version in [
            ("missing", "", 0), ("old", "m", 1), ("other", "x", 2), ("current", "m", 2),
        ]:
            db.add(Book(id=book_id, title=book_id))
            db.add(Chapter(id=book_id, book_id=book_id, chapter_number=1, content_path="p"))
            if version:
                db.add(BookProfile(book_id=book_id, segment=0, model=model, profile_version=version, embedding_space="s"))
        await db.commit()
        result = await db.scalars(book_profiles.candidate_query(force=False, limit=0, model="m", space="s"))
        assert {b.id for b in result.unique()} == {"missing", "old", "other"}


@pytest.mark.asyncio
async def test_cancel_only_marks_a_running_job(monkeypatch):
    monkeypatch.setattr(library_jobs, "ensure_worker", lambda: True)
    library_jobs.start(limit=5)

    state = library_jobs.cancel()

    assert state["cancel_requested"] is True
    assert "取消" in state["message"]

    idle = library_jobs.empty_state()
    library_jobs._write(idle)
    assert library_jobs.cancel()["cancel_requested"] is False
