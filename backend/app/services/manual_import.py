import asyncio
from uuid import uuid4

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Author, Book, BookTag, Chapter
from app.repositories.tag import TagRepository
from app.services.book_enrichment import enrich_book_metadata
from app.services.book_kind import normalize_kind
from app.services.search import search_service
from app.services.storage import BookRef, BookStorage, ChapterFileBatch


class ManualImportService:
    """Create a book directly from user-provided metadata and chapter text."""

    def __init__(self, db: AsyncSession, storage: BookStorage | None = None):
        self.db = db
        self.storage = storage or BookStorage()

    async def import_book(
        self,
        title: str,
        author: str,
        description: str | None,
        status: str,
        tags: list[str],
        chapters: list[dict],
        is_r18: bool | None = None,
    ) -> dict:
        title = (title or "").strip()
        if not chapters:
            raise ValueError("At least one chapter is required")

        chapter_pairs = [
            (
                str(chapter.get("title") or ""),
                str(chapter.get("content") or ""),
            )
            for chapter in chapters
        ]
        enriched = enrich_book_metadata(
            meta={
                "title": title,
                "author": author,
                "description": description,
                "tags": tags,
            },
            chapters=chapter_pairs,
            fallback_author="未知作者",
            is_r18=is_r18,
        )
        title = enriched["title"]
        if not title:
            raise ValueError("Book title is required")
        author_name = enriched["author"] or "未知作者"
        description = enriched["description"]
        status = enriched["status"] or status or "ongoing"
        tags = enriched["tags"]
        is_r18 = enriched["is_r18"]

        db_author = await self.db.scalar(
            select(Author).where(Author.name == author_name)
        )
        if db_author is None:
            db_author = Author(id=str(uuid4()), name=author_name)
            self.db.add(db_author)
            await self.db.flush()

        book = Book(
            id=str(uuid4()),
            author_id=db_author.id,
            title=title,
            description=description or None,
            status=status or "ongoing",
            is_r18=is_r18,
        )
        self.db.add(book)
        await self.db.flush()

        book_id, author_id = book.id, book.author_id
        kind = normalize_kind(book.kind)
        tags = list(dict.fromkeys(t.strip() for t in tags if t.strip().lower() not in {"", "r18", "all-ages"}))
        book_tags = list(dict.fromkeys(t.lower() for t in tags))
        book_tags.append("r18" if is_r18 else "all-ages")
        ref = BookRef(book_id=book_id)
        files = ChapterFileBatch()
        saved = []
        try:
            await self._save_tags(book_id, book_tags)
            self.storage.write_metadata(
                author_name, title,
                {
                    "book_id": book_id, "source_id": None, "source_book_id": None,
                    "title": title, "author": author_name, "description": description,
                    "status": status, "is_r18": is_r18, "tags": tags,
                },
                ref=ref, batch=files,
            )
            for number, (chapter_title, content) in enumerate(chapter_pairs, start=1):
                chapter_id = str(uuid4())
                chapter_title = chapter_title.strip() or f"第 {number} 章"
                path, digest = self.storage.write_chapter(
                    author_name, title, number, chapter_title, content,
                    ref=ref, chapter_id=chapter_id, batch=files,
                )
                self.db.add(Chapter(
                    id=chapter_id, book_id=book_id, chapter_number=number,
                    source_chapter_id=f"manual-{number}", title=chapter_title,
                    content_path=path, hash=digest,
                ))
                saved.append((chapter_id, chapter_title))
                if number % 100 == 0:
                    await self.db.flush()
            await self.db.commit()
        except BaseException:
            try:
                files.finish(committed=False)
            finally:
                await self.db.rollback()
            raise
        files.finish(committed=True)

        # Categorization can commit or roll back internally. Use snapshots for
        # everything after it, including when a rollback expires the ORM rows.
        try:
            from app.services.auto_categorize import AutoCategorizationService
            matched = await AutoCategorizationService.categorize_book(self.db, book_id)
        except Exception as exc:
            await self.db.rollback()
            logger.warning("Could not categorize imported book {}: {}", book_id, exc)
            matched = []
        categories = list(matched) if isinstance(matched, list) else []
        shared = {
            "source_id": "", "is_r18": is_r18, "owner_id": None, "is_public": False,
            "tags": book_tags, "category_names": categories, "kind": kind,
        }
        result = {
            "book_id": book_id, "created_chapters": len(saved), "title": title,
            "author": author_name, "is_r18": is_r18, "tags": book_tags, "category_names": categories,
        }
        try:
            await asyncio.to_thread(search_service.index_book, {
                **shared, "id": book_id, "title": title, "author": author_name,
                "description": description or "", "status": status, "author_id": author_id,
            })
            limit = search_service.content_index_limit()
            for start in range(0, len(saved), 100):
                batch = [
                    {
                        **shared, "id": chapter_id, "book_id": book_id,
                        "title": chapter_title, "chapter_number": pos + 1,
                        "content": chapter_pairs[pos][1][:limit],
                        "book_title": title, "book_author": author_name,
                    }
                    for pos, (chapter_id, chapter_title) in enumerate(saved[start:start + 100], start)
                ]
                await asyncio.to_thread(search_service.index_chapters, batch)
        except Exception as exc:
            # Returning an import failure after committing invites a duplicate upload.
            logger.warning("Book {} imported but not fully indexed: {}", book_id, exc)
            result["index_error"] = True
        return result

    async def _save_tags(self, book_id: str, tag_names: list[str]) -> None:
        repo = TagRepository(self.db)
        seen: set[str] = set()
        for name in tag_names:
            name = (name or "").strip().lower()
            if not name or name in seen:
                continue
            seen.add(name)
            tag = await repo.get_or_create(name)
            self.db.add(BookTag(book_id=book_id, tag_id=tag.id))
        await self.db.flush()
