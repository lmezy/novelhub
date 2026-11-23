"""Bounded, reading-order samples from the chapter index."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import and_, case, func, or_, select, text

from app.models import Chapter, ChapterEmbedding
from app.services.ai import indexable_chapter_text
from app.services.book_profiles import EMBEDDING_DIMS, vector_literal


@dataclass
class Passage:
    book_id: str
    chapter_id: str
    chapter_title: str
    text: str
    vector: list[float] | None
    similarity: float | None = None


async def sample_passages(db, book_ids, space, *, limit, compatible_only=False, query_vector=None):
    """Sample in reading order per book. Only load vectors with known provenance."""
    chunk = ChapterEmbedding
    by_book = {"partition_by": chunk.book_id}
    ordered = select(
        chunk.id,
        func.row_number().over(**by_book, order_by=(Chapter.chapter_number, chunk.chunk_index, chunk.id)).label("pos"),
        func.count().over(**by_book).label("total"),
    ).join(Chapter, and_(Chapter.id == chunk.chapter_id, Chapter.book_id == chunk.book_id)).where(
        chunk.book_id.in_(book_ids)
    )
    if compatible_only:
        ordered = ordered.where(chunk.embedding_space == space)
    ordered = ordered.subquery()
    # Select the first, last and evenly spaced interior rows. Keep large
    # text/JSONB columns out of the window sort, including on long single chapters.
    slot = ((ordered.c.pos - 1) * (limit - 1)) % func.nullif(ordered.c.total - 1, 0)
    compatible = chunk.embedding_space == space
    value = case((compatible, chunk.embedding))
    # Compute distance on the NAS. Returning all up to 800 JSONB vectors over
    # the database connection would cost megabytes per search. The SQLite
    # development database has no pgvector and scores its tiny fixtures locally.
    score_in_db = query_vector is not None and db.get_bind().dialect.name == "postgresql"
    if score_in_db:
        value = case((compatible, case((
            func.jsonb_array_length(chunk.embedding) == len(query_vector),
            text("1 - (CAST(CAST(chapter_embeddings.embedding AS text) AS vector) "
                 "<=> CAST(:chapter_query AS vector))"),
        ))))
    query = select(
        chunk.book_id, chunk.chapter_id, Chapter.title, chunk.content,
        value,
    ).join(ordered, ordered.c.id == chunk.id).join(Chapter, Chapter.id == chunk.chapter_id).where(
        or_(ordered.c.total <= limit, slot < limit - 1)
    ).order_by(chunk.book_id, ordered.c.pos)

    passages = []
    params = {"chapter_query": vector_literal(query_vector)} if score_in_db else {}
    for book_id, chapter_id, title, content, result in await db.execute(query, params):
        prose = indexable_chapter_text(content)
        if prose:
            vector = result if isinstance(result, list) and len(result) == EMBEDDING_DIMS else None
            score = float(result) if score_in_db and result is not None else None
            passages.append(Passage(book_id, chapter_id, title or "", prose, vector, score))
    return passages
