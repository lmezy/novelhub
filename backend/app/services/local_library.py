"""Local library directory scanning and direct reading helpers."""

from __future__ import annotations

import json
import os
from pathlib import Path

from app.core.config import settings
from app.services.local_file_parser import (
    is_supported_file,
    parse_local_file,
)
from app.services.book_enrichment import enrich_book_metadata


def _read_metadata(book_dir: Path) -> dict:
    meta_path = book_dir / "metadata.json"
    if not meta_path.is_file():
        return {}
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _chapter_files(book_dir: Path) -> list[Path]:
    numbered = sorted(book_dir.glob("[0-9]*.md"))
    return numbered or sorted(book_dir.glob("*.md"))


def looks_like_book_dir(path: Path) -> bool:
    if not path.is_dir():
        return False
    if (path / "metadata.json").is_file():
        return True
    return any(path.glob("*.md"))


def parse_local_book(path: str | Path, is_r18: bool | None = None) -> dict:
    """Parse one local file or chapter directory without touching the database."""
    book = Path(path).expanduser().resolve()
    is_file = book.is_file()
    if is_file:
        meta, samples = parse_local_file(book)
        chapter_refs = [
            {"title": title, "path": str(book), "chapter_number": index}
            for index, (title, _) in enumerate(samples, 1)
        ]
    else:
        if not book.is_dir():
            raise ValueError(f"Not a directory: {path}")
        meta = _read_metadata(book)
        files = _chapter_files(book)
        if not files and not meta:
            raise ValueError(f"No markdown chapters found: {path}")
        chapter_refs, samples = [], []
        sample_size = 0
        for index, chapter in enumerate(files, 1):
            try:
                content = chapter.read_text(encoding="utf-8")
                first_line = content.splitlines()[0]
            except OSError:
                content = first_line = ""
            title = first_line.lstrip("#").strip() or chapter.stem
            if sample_size < 300_000 and content:
                samples.append((title, content))
                sample_size += len(content)
            chapter_refs.append({"title": title, "path": str(chapter), "chapter_number": index})

    enriched = enrich_book_metadata(
        meta=meta,
        chapters=samples,
        filename=book.name,
        fallback_title=book.stem if is_file else book.name,
        fallback_author="Unknown" if is_file else book.parent.name,
        is_r18=is_r18,
    )
    return {
        "path": str(book),
        **enriched,
        "chapter_count": len(chapter_refs),
        "has_metadata": not is_file and bool(meta),
        "format": book.suffix.lower().lstrip(".") if is_file else "markdown",
        "chapters": chapter_refs,
    }


def scan_local_library(
    root: str,
    max_depth: int = 3,
    is_r18: bool | None = None,
) -> list[dict]:
    """Scan a directory tree and return candidate local book folders."""
    root_path = Path(root).expanduser().resolve()
    if not root_path.is_dir():
        raise ValueError(f"Not a directory: {root}")

    max_depth = max(1, int(max_depth or 3))
    books: list[dict] = []
    added_paths: set[str] = set()

    def add_book(path: Path) -> None:
        try:
            info = parse_local_book(path, is_r18=is_r18)
        except ValueError:
            return
        if info["chapter_count"]:
            # Scans only need the summary. Direct reading returns the full list.
            info.pop("chapters")
            books.append(info)
            added_paths.add(str(path))

    for dirpath, dirnames, filenames in os.walk(root_path):
        if ".previous" in dirnames:
            dirnames.remove(".previous")
        current = Path(dirpath)
        rel = current.relative_to(root_path)
        depth = 0 if rel == Path(".") else len(rel.parts)
        if depth > max_depth:
            dirnames[:] = []
            continue
        root_book_ok = depth > 0 or (current / "metadata.json").is_file()
        if root_book_ok and looks_like_book_dir(current):
            add_book(current)
            dirnames[:] = []
            continue

        for filename in filenames:
            file_path = current / filename
            if is_supported_file(file_path) and file_path.suffix.lower() != ".md" and str(file_path) not in added_paths:
                add_book(file_path)

    return books


def list_local_import_roots() -> list[dict]:
    """Return configured, currently visible import roots."""
    roots: list[dict] = []
    for raw in (settings.LOCAL_IMPORT_ROOTS or "").split(","):
        value = (raw or "").strip()
        if not value:
            continue
        path = Path(value).expanduser().resolve()
        if path.is_dir():
            roots.append({
                "path": str(path),
                "name": path.name or str(path),
            })
    return roots


def list_local_directories(path: str) -> dict:
    """List subdirectories under one of the configured import roots."""
    target = Path(path).expanduser().resolve()
    roots = [
        Path(value).expanduser().resolve()
        for value in (settings.LOCAL_IMPORT_ROOTS or "").split(",")
        if (value or "").strip()
    ]
    if not any(target == root or root in target.parents for root in roots):
        raise ValueError(f"Path is outside configured import roots: {path}")
    if not target.is_dir():
        raise ValueError(f"Not a directory: {path}")

    directories = []
    for child in sorted(target.iterdir(), key=lambda item: item.name.lower()):
        if child.is_dir():
            directories.append({
                "path": str(child),
                "name": child.name,
            })

    return {
        "path": str(target),
        "name": target.name or str(target),
        "parent": str(target.parent) if target not in roots else None,
        "directories": directories,
    }
