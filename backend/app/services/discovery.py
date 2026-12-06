"""Cross-book search using the source book, profile recall and chapter evidence."""

from __future__ import annotations

import asyncio
import math
import re
import secrets
import time
from collections import Counter, OrderedDict, defaultdict

from app.services import book_profiles
from app.services.chapter_samples import sample_passages
from app.services.ai_client import AIError, LLMClient
from app.services.rag import RAGService
from app.services.search_ngrams import query_grams
from app.services.search import search_service
from app.services.ai import strip_markup


CANDIDATE_BOOKS = 50
CHUNKS_PER_CANDIDATE = 16
SEED_CHUNKS = 4
EMBED_TIMEOUT = 12.0

# Only the query representation is reused on subsequent pages. Visibility and
# candidate metadata are read again on every request. An evicted token is a miss.
_anchors = OrderedDict()


def save_anchor(key, data):
    token = secrets.token_urlsafe(18)
    _anchors[token] = (time.monotonic() + 900, key, data)
    if len(_anchors) > 64:
        _anchors.popitem(last=False)
    return token


def read_anchor(token, key):
    entry = _anchors.get(token)
    if entry and entry[0] > time.monotonic() and entry[1] == key:
        return entry[2]
    return None


def _unit(vector):
    norm = math.hypot(*vector)
    return [value / norm for value in vector] if norm and math.isfinite(norm) else []


def _blend(primary, secondary, primary_weight):
    left, right = _unit(primary), _unit(secondary)
    if not left or not right:
        return left or right
    return _unit([primary_weight * a + (1 - primary_weight) * b for a, b in zip(left, right, strict=True)])


async def _embed(cfg, texts):
    try:
        # Index jobs can retry for minutes. A reader already has a local search fallback.
        vectors = await asyncio.wait_for(
            LLMClient(cfg).embed(texts, batch_size=len(texts), retries=0),
            timeout=min(cfg.timeout, EMBED_TIMEOUT),
        )
    except TimeoutError as exc:
        raise AIError("找相似的向量请求超时。") from exc
    except (ValueError, AttributeError, TypeError) as exc:
        raise AIError("向量服务返回了无法解析的数据。") from exc
    if len(vectors) != len(texts) or any(
        len(v) != book_profiles.EMBEDDING_DIMS or not all(map(math.isfinite, v)) for v in vectors
    ):
        raise AIError(f"跨书检索需要每段返回一个 {book_profiles.EMBEDDING_DIMS} 维向量。")
    return vectors


def keyword_query(query, book):
    if book is not None:
        clues = [*book.tag_names, *book.category_names, strip_markup(book.description or "")[:160], book.title]
        query = " ".join(s for s in [query, *clues] if s)
    return query


async def keyword_search(query, book, user):
    if not query.strip():
        return []
    return await asyncio.to_thread(search_service.discovery_hits, query, user=user,
                                   exclude_book_id=book.id if book else None, limit=CANDIDATE_BOOKS)


async def _book_anchor(db, cfg, book, *, allow_embed):
    profile, excerpts = await book_profiles.seed_profile(
        db, book.id, model=cfg.effective_embedding_model, space=cfg.embedding_space,
    )
    passages = await sample_passages(db, [book.id], cfg.embedding_space, limit=SEED_CHUNKS)
    chapter_vectors = [_unit(p.vector) for p in passages if p.vector]
    chapter_vectors = [v for v in chapter_vectors if v]
    if allow_embed and not profile and not chapter_vectors and passages:
        # Legacy vectors have no model identity. Only the selected book needs
        # fresh embeddings to serve as an anchor when it also lacks a profile.
        chapter_vectors = await _embed(cfg, [p.text for p in passages])
    chapters = [sum(column) for column in zip(*chapter_vectors)]
    return _blend(profile, chapters, 0.7), [p.text for p in passages] + excerpts


async def search_anchor(db, cfg, book, query, *, scene="", allow_embed=True):
    """An interpreted scene makes the reader's stated focus the primary signal."""
    anchor, references = [], []
    if book is not None:
        anchor, references = await _book_anchor(db, cfg, book, allow_embed=allow_embed)
        if not anchor or not query:
            return anchor, references
    texts = [query, scene] if scene and scene != query else [query]
    vectors = await _embed(cfg, texts)
    focus = _blend(vectors[1], vectors[0], 0.7) if len(vectors) == 2 else vectors[0]
    if anchor:
        focus = _blend(anchor, focus, 0.3 if scene else 0.8)
    return focus, references + texts


def _terms(text):
    # Adjacent Han characters and whole words preserve plot-specific vocabulary.
    terms = set()
    for token in re.findall(r"[\u3400-\u9fff]+|[a-zA-Z0-9]+", text.lower()):
        if token.isascii():
            terms.add(token)
        else:
            terms.update(query_grams(token))
    return terms


def _rerank(candidates, passages, vector, references):
    terms = [_terms(text) for text in references]
    vocabulary = set().union(*terms)
    # Dialogue fillers and boilerplate occurring in most candidate books
    # provide little evidence for this particular plot.
    overlaps = []
    by_book = defaultdict(set)
    for passage in passages:
        words = _terms(passage.text)
        shared = words & vocabulary
        by_book[passage.book_id].update(shared)
        overlaps.append((shared, len(words)))
    frequencies = Counter(term for shared in by_book.values() for term in shared)
    common_terms = {term for term, n in frequencies.items() if n >= 4 and n * 2 > len(by_book)}
    distinctive = [reference - common_terms for reference in terms]
    ranked = {row["book_id"]: dict(row) for row in candidates}
    baselines = {book_id: row["similarity"] for book_id, row in ranked.items()}
    for passage, (shared, word_count) in zip(passages, overlaps):
        base = baselines[passage.book_id]
        lexical = 0.0
        for reference in distinctive:
            common = len(shared & reference)
            if common and common >= min(3, len(reference)):
                # A short pasted scene can be entirely present in a longer chunk.
                lexical = max(lexical, common / min(len(reference), max(12, word_count)))
        # Only positive evidence can improve a profile-only result. A partial
        # chapter index can lack the matching scene even for a very similar book.
        score = base + (1 - base) * 0.25 * lexical if lexical >= 0.06 else base
        cosine = passage.similarity
        if cosine is None and passage.vector:
            cosine = RAGService._cosine_similarity(vector, passage.vector)
        if cosine is not None and math.isfinite(cosine):
            score = max(score, base + 0.4 * (cosine - base))
        hit = ranked[passage.book_id]
        if score > hit["similarity"]:
            hit.update(similarity=score, excerpt=passage.text, chapter_id=passage.chapter_id,
                       chapter_title=passage.chapter_title)
    ordered = sorted(ranked.values(), key=lambda row: row["similarity"], reverse=True)
    for row in ordered:
        row["similarity"] = round(row["similarity"], 4)
    return ordered


async def rerank(db, candidates, cfg, vector, references):
    if not candidates:
        return []
    passages = await sample_passages(
        db, [row["book_id"] for row in candidates], cfg.embedding_space, limit=CHUNKS_PER_CANDIDATE,
        query_vector=vector,
    )
    return await asyncio.to_thread(_rerank, candidates, passages, vector, references)
