"""One small vector set per book: cross-book discovery ("找相似的书").

``chapter_embeddings`` answers questions *inside* one book and costs thousands of
vectors per book.  Discovery has the opposite shape: a reader pastes a plot
fragment and wants **other books** like it, so one compact profile per book is
enough -- and a whole-library chapter-level index (70-100 GB, hundreds of
thousands of API calls) is not.

Each book gets up to :data:`PROFILE_SEGMENTS` distinct excerpts from across
its stored prose. Each has its own vector so a match can show the passage.

Vectors live in Postgres through pgvector (``book_profiles``, 1024 dimensions,
HNSW).  The dimension is fixed because pgvector indexes require it; every
embedding model the project recommends for Chinese text emits 1024.
"""

from __future__ import annotations

from typing import Any, Sequence

from loguru import logger
from sqlalchemy import exists, literal_column, or_, select, text

from app.services.ai import indexable_chapter_text, strip_markup
from app.services.ai_client import AIError, LLMClient
from app.services.book_kind import KIND_COMIC, normalize_kind
from app.services.visibility import apply_book_visibility

#: How many profile vectors one book gets.
PROFILE_SEGMENTS = 4
PROFILE_VERSION = 2
#: Characters of chapter text kept per segment.
SEGMENT_CHARS = 900
#: Chapters read per book (evenly spread); fewer chapters are split instead.
SAMPLE_CHAPTERS = 12
#: Must match the ``vector(1024)`` column in migration 0040.
EMBEDDING_DIMS = 1024


def metadata_line(book: Any) -> str:
    """Book-level context for the first segment."""
    parts = [f"《{getattr(book, 'title', '') or ''}》"]
    author = getattr(book, "author_name", "") or ""
    if author:
        parts.append(f"作者：{author}")
    tags = [str(tag) for tag in (getattr(book, "tag_names", None) or []) if str(tag).strip()][:8]
    if tags:
        parts.append("标签：" + "、".join(tags))
    categories = [
        str(name)
        for name in (getattr(book, "category_names", None) or [])
        if str(name).strip()
    ][:4]
    if categories:
        parts.append("分类：" + "、".join(categories))
    description = strip_markup(getattr(book, "description", "") or "")
    if description:
        parts.append("简介：" + description[:160])
    return "｜".join(parts)


def pick_chapters(chapters: Sequence[Any], count: int = PROFILE_SEGMENTS) -> list[Any]:
    """Evenly spread ``count`` chapters across the book."""
    items = list(chapters)
    if len(items) <= count:
        return items
    step = (len(items) - 1) / (count - 1)
    picked: list[Any] = []
    for index in range(count):
        chapter = items[round(index * step)]
        if chapter not in picked:
            picked.append(chapter)
    return picked


def segment_texts(book: Any, chapters: Sequence[Any], read) -> list[str]:
    """Build the ``PROFILE_SEGMENTS`` texts for one book.

    ``read`` is a callable taking a ``content_path`` and returning the stored
    chapter text (it is called from a worker thread by the caller).
    """
    if not chapters or normalize_kind(getattr(book, "kind", None)) == KIND_COMIC:
        return []
    available = [chapter for chapter in chapters if getattr(chapter, "content_path", None)]
    candidates = pick_chapters(available, SAMPLE_CHAPTERS)
    primary = pick_chapters(range(len(candidates)))
    fallback = [i for i in range(len(candidates)) if i not in primary]
    samples: dict[int, str] = {}
    for i in (*primary, *fallback):
        path = candidates[i].content_path
        try:
            raw = read(path)
        except Exception as exc:  # noqa: BLE001 - one unreadable chapter is not fatal
            logger.debug("book profile: cannot read {}: {}", path, exc)
            continue
        cleaned = indexable_chapter_text(raw)
        if cleaned and cleaned not in samples.values():
            samples[i] = cleaned
        if len(samples) == PROFILE_SEGMENTS:
            break
    if not samples:
        return []

    # Give each chapter a window, then spend spare windows on the chapter
    # with the most text per window. Imports often store a novel in one file.
    bodies = [samples[i] for i in sorted(samples)]
    counts = [1] * len(bodies)
    for _ in range(PROFILE_SEGMENTS - len(bodies)):
        i = max(range(len(bodies)), key=lambda j: len(bodies[j]) / counts[j])
        if len(bodies[i]) <= counts[i] * SEGMENT_CHARS:
            break
        counts[i] += 1

    excerpts = []
    for body, count in zip(bodies, counts):
        width = min(SEGMENT_CHARS, (len(body) + count - 1) // count)
        span = len(body) - width
        for slot in range(count):
            start = span // 2 if count == 1 else slot * span // (count - 1)
            excerpt = body[start:start + width].strip()
            if excerpt and excerpt not in excerpts:
                excerpts.append(excerpt)
    return excerpts


def embedding_inputs(book: Any, excerpts: Sequence[str]) -> list[str]:
    """Keep bibliographic context in one vector and other scenes prose-only."""
    if not excerpts:
        return []
    return [f"{metadata_line(book)}\n\n{excerpts[0]}", *excerpts[1:]]


def vector_literal(values: Sequence[float]) -> str:
    """pgvector's text input: ``[0.1,0.2,...]``."""
    return "[" + ",".join(f"{float(value):.7f}" for value in values) + "]"


def parse_vector_literal(raw: str) -> list[float]:
    body = str(raw or "").strip().strip("[]")
    if not body:
        return []
    return [float(piece) for piece in body.split(",") if piece.strip()]


async def index_book(db: Any, book: Any, client: LLMClient, *, read) -> int:
    """(Re)build one book's profile rows; returns how many were written."""
    from app.models import Chapter

    chapters = list(
        await db.scalars(
            select(Chapter)
            .where(Chapter.book_id == book.id)
            .order_by(Chapter.chapter_number)
        )
    )
    texts = segment_texts(book, chapters, read)
    prepared = await prepare_profiles(db, [book], {book.id: texts}, client)
    if book.id not in prepared:
        return 0
    texts, vectors = prepared[book.id]
    await insert_profiles(db, book.id, texts, vectors, model=client.cfg.effective_embedding_model,
                          space=client.cfg.embedding_space)
    return len(texts)


async def prepare_profiles(db, books, excerpts_by_book, client):
    """Reuse compatible chapter chunks and batch only the remaining embedding inputs."""
    from app.services.chapter_samples import sample_passages

    cached = await sample_passages(db, [b.id for b in books], client.cfg.embedding_space,
                                   limit=SAMPLE_CHAPTERS, compatible_only=True)
    prepared = {}
    pending = []
    positions = []
    for book in books:
        if normalize_kind(getattr(book, "kind", None)) == KIND_COMIC:
            continue
        chunks = {p.text: p.vector for p in cached if p.book_id == book.id and p.vector}
        excerpts = list(excerpts_by_book.get(book.id, []))
        if not excerpts:
            excerpts = pick_chapters(list(chunks))
        if not excerpts:
            continue
        vectors = []
        for i, embedding_text in enumerate(embedding_inputs(book, excerpts)):
            # Segment zero also encodes metadata. For a prose segment, keep the
            # indexed passage and vector paired when it contains the whole sample.
            match = None
            if i > 0:
                match = next((s for s in chunks if embedding_text in s
                              and len(s) <= 1.25 * len(embedding_text)), None)
            if match is not None:
                excerpts[i] = match
                vectors.append(chunks[match])
            else:
                positions.append((book.id, i))
                pending.append(embedding_text)
                vectors.append(None)
        prepared[book.id] = excerpts, vectors
    if pending:
        fresh = await client.embed(pending, batch_size=16)
        if len(fresh) != len(pending) or any(len(v) != EMBEDDING_DIMS for v in fresh):
            raise AIError(f"书库画像需要每段返回一个 {EMBEDDING_DIMS} 维向量。")
        for (book_id, i), vector in zip(positions, fresh):
            prepared[book_id][1][i] = vector
    return prepared


async def insert_profiles(db: Any, book_id: str, texts: Sequence[str],
                          vectors: Sequence[Sequence[float]], *, model: str, space: str) -> None:
    """Replace one book's profile segments, including any leftover tail."""
    if not texts:
        return
    rows = [
        {
            "book_id": str(book_id),
            "segment": index,
            "excerpt": text[:SEGMENT_CHARS],
            "embedding": vector_literal(vector),
            "model": model or "",
            "space": space,
            "version": PROFILE_VERSION,
        }
        for index, (text, vector) in enumerate(zip(texts, vectors))
    ]
    await db.execute(
        text(
            "INSERT INTO book_profiles (book_id, segment, excerpt, embedding, model, embedding_space, profile_version) "
            "VALUES (:book_id, :segment, :excerpt, CAST(:embedding AS vector), :model, :space, :version) "
            "ON CONFLICT (book_id, segment) DO UPDATE SET "
            "excerpt = EXCLUDED.excerpt, embedding = EXCLUDED.embedding, "
            "model = EXCLUDED.model, embedding_space = EXCLUDED.embedding_space, "
            "profile_version = EXCLUDED.profile_version, updated_at = now()"
        ),
        rows,
    )
    if len(rows) < PROFILE_SEGMENTS:
        await db.execute(
            text("DELETE FROM book_profiles WHERE book_id = :book_id AND segment >= :segments"),
            {"book_id": str(book_id), "segments": len(rows)},
        )


async def similar_books(db: Any, vector: Sequence[float], *, model: str, space: str, user: Any, limit: int = 20,
                        exclude_book_id: str | None = None, seen: Sequence[str] = (),
                        exhaustive: bool = False) -> list[dict[str, Any]]:
    """Nearest profile segments across the whole library, best first.

    Returns individual segments; the caller groups by book (a book can match
    with more than one segment, and the best one is what gets shown).
    """
    if not vector:
        return []
    from app.models import Book, BookProfile

    distance = literal_column("book_profiles.embedding").op("<=>")(text("CAST(:query AS vector)"))
    query = (
        select(BookProfile.book_id, BookProfile.segment, BookProfile.excerpt, BookProfile.model, distance)
        .join(Book, Book.id == BookProfile.book_id)
        .where(BookProfile.model == model, Book.kind != KIND_COMIC)
        .where(or_(BookProfile.embedding_space == space, BookProfile.embedding_space.is_(None)))
        .where(text("coalesce(book_profiles.excerpt, '') !~* '(<|&lt;)img'"))
    )
    if exclude_book_id:
        query = query.where(BookProfile.book_id != exclude_book_id)
    params = {"query": vector_literal(vector)}
    if seen:
        query = query.where(text("book_profiles.book_id != ALL(CAST(:seen AS varchar[]))"))
        params["seen"] = list(seen)
    query = apply_book_visibility(query, user).limit(limit * PROFILE_SEGMENTS)
    await db.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
    rows = (await db.execute(query.order_by(distance), params)).all()
    if exhaustive and len({r.book_id for r in rows}) < limit:
        # Filtering out earlier pages can exhaust the ANN scan budget before
        # the visible library. Use exact distance before declaring the end.
        rows = (await db.execute(query.order_by(distance + 0.0, BookProfile.book_id, BookProfile.segment), params)).all()
    results = []
    for book_id, segment, excerpt, model, distance_value in rows:
        results.append({
            "book_id": book_id,
            "segment": int(segment),
            "excerpt": excerpt or "",
            "model": model or "",
            "similarity": round(1 - float(distance_value), 4) if distance_value is not None else 0.0,
        })
    return results


async def seed_profile(db: Any, book_id: str, *, model: str, space: str) -> tuple[list[float], list[str]]:
    """The source book's average vector and the passages it represents."""
    rows = (
        await db.execute(
            text(
                "SELECT p.embedding::text, p.excerpt, p.profile_version "
                "FROM book_profiles p JOIN books b ON b.id = p.book_id "
                "WHERE p.book_id = :book_id AND p.model = :model AND b.kind != :comic_kind "
                "AND (p.embedding_space = :space OR p.embedding_space IS NULL) "
                "AND coalesce(p.excerpt, '') !~* '(<|&lt;)img' ORDER BY p.segment"
            ),
            {"book_id": str(book_id), "model": model, "space": space, "comic_kind": KIND_COMIC},
        )
    ).all()
    vectors = [parse_vector_literal(row[0]) for row in rows if row[0]]
    vectors = [vec for vec in vectors if len(vec) == EMBEDDING_DIMS]
    if not vectors:
        return [], []
    excerpts = [excerpt.partition("\n\n")[2] if version == 1 else excerpt
                for _, excerpt, version in rows if excerpt]
    return [sum(column) / len(vectors) for column in zip(*vectors)], excerpts


async def stats(db: Any) -> dict[str, Any]:
    """How many books/vectors exist and how much space they take."""
    try:
        totals = (
            await db.execute(
                text(
                    "SELECT count(*) AS vectors, count(DISTINCT book_id) AS books "
                    "FROM book_profiles"
                )
            )
        ).one()
    except Exception:  # pragma: no cover - table missing before the migration
        return {"books": 0, "vectors": 0, "db_bytes": 0}
    vectors = int(totals.vectors or 0)
    books = int(totals.books or 0)
    try:
        size = int(
            await db.scalar(text("SELECT pg_total_relation_size('book_profiles')"))
            or 0
        )
    except Exception:  # pragma: no cover
        size = 0
    return {"books": books, "vectors": vectors, "db_bytes": size}


def candidate_query(*, force: bool, limit: int, model: str, space: str):
    """SQL for eligible profiles, with no limit when ``limit`` is 0."""
    from app.models import Book, BookProfile, Chapter, ChapterEmbedding

    query = (
        select(Book)
        .where(Book.hidden == False)  # noqa: E712
        .where(Book.kind != KIND_COMIC)
        .where(
            or_(exists().where(
                Chapter.book_id == Book.id,
                Chapter.content_path.is_not(None),
            ), exists().where(
                ChapterEmbedding.book_id == Book.id, ChapterEmbedding.embedding_space == space,
            ))
        )
        .order_by(Book.updated_at.desc())
        .limit(limit or None)
    )
    if not force:
        query = query.where(~exists().where(
            BookProfile.book_id == Book.id,
            BookProfile.segment == 0,
            BookProfile.model == model,
            BookProfile.embedding_space == space,
            BookProfile.profile_version == PROFILE_VERSION,
        ))
    return query


__all__ = [
    "EMBEDDING_DIMS",
    "PROFILE_SEGMENTS",
    "PROFILE_VERSION",
    "SEGMENT_CHARS",
    "seed_profile",
    "candidate_query",
    "embedding_inputs",
    "index_book",
    "insert_profiles",
    "metadata_line",
    "parse_vector_literal",
    "pick_chapters",
    "segment_texts",
    "similar_books",
    "stats",
    "vector_literal",
]
