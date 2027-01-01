"""Exercise local backup creation without a database or any production files."""

import json
import os
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import zstandard
from fastapi import HTTPException

from app.api.routes import backup
from app.core.config import settings
from app.services.backup import BackupService


def files_in(path):
    with path.open("rb") as source, zstandard.ZstdDecompressor().stream_reader(source) as stream:
        with tarfile.open(fileobj=stream, mode="r|") as archive:
            return {item.name: archive.extractfile(item).read() for item in archive if item.isfile()}


@pytest.mark.asyncio
async def test_full_and_incremental_archives(tmp_path, monkeypatch):
    books = tmp_path / "books"
    books.mkdir()
    (tmp_path / "covers").mkdir()
    (tmp_path / "covers/a.jpg").write_bytes(b"art")
    (books / "old.md").write_bytes(b"old")
    (books / "new.md").write_bytes(b"new")
    monkeypatch.setattr(settings, "STORAGE_PATH", str(books))

    async def dump(self, path):
        path.write_bytes(b"fixture")

    monkeypatch.setattr(BackupService, "_dump_database", dump)
    result = await backup.create_full_backup(None)
    full = Path(result["path"])
    assert result["status"] == "ok" and full.name.startswith("full_")
    files = files_in(full)
    manifest = json.loads(files.pop("backup/manifest.json"))
    assert manifest["type"] == "full" and "based_on" not in manifest
    assert files == {
        "backup/database.sql": b"fixture", "backup/covers/a.jpg": b"art",
        "backup/books/old.md": b"old", "backup/books/new.md": b"new",
    }

    deadline = 1700000000
    os.utime(full, (deadline, deadline))
    os.utime(books / "old.md", (deadline, deadline))
    os.utime(books / "new.md", (deadline + 10, deadline + 10))
    result = await backup.create_incremental_backup(None)
    incremental = Path(result["path"])
    assert result["status"] == "ok" and incremental.name.startswith("incr_")
    files = files_in(incremental)
    manifest = json.loads(files.pop("backup/manifest.json"))
    assert manifest["type"] == "incremental"
    assert manifest["based_on"] == datetime.fromtimestamp(deadline, timezone.utc).isoformat()
    assert files == {"backup/books/new.md": b"new"}


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", [backup.create_full_backup, backup.create_incremental_backup])
async def test_backup_error_is_reported(entry, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_PATH", str(tmp_path / "books"))
    monkeypatch.setattr(BackupService, entry.__name__, AsyncMock(side_effect=OSError("disk full")))
    with pytest.raises(HTTPException) as error:
        await entry(None)
    assert (error.value.status_code, error.value.detail) == (500, "disk full")
