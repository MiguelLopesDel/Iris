"""Saving a copy into a private library checks the quota without walking the media folder."""

from __future__ import annotations

import errno
import hashlib
import sqlite3
from pathlib import Path

import pytest

from core.accounts.auth import hash_password
from core.accounts.users_db import create_user
from core.catalog.indexer_db import init_db
from core.library import fs_clone
from core.library.library_intake import LibraryQuotaExceeded, save_copy
from core.sync.sync_db import now_iso


@pytest.fixture()
def alice(tmp_path: Path):
    user = create_user(
        tmp_path / "users.db", tmp_path, username="alice", password_hash=hash_password("synthetic pw")
    )
    init_db(user.db_path).close()
    with sqlite3.connect(user.db_path) as conn:
        conn.execute(
            "INSERT INTO media (arquivo, caminho, file_size, content_hash) VALUES (?, ?, ?, ?)",
            ("IMG_0001.jpg", str(user.media_root / "IMG_0001.jpg"), 100, "a" * 64),
        )
    return user


def _no_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    def walk(self, *args, **kwargs):
        raise AssertionError("the quota check walked the media folder")

    monkeypatch.setattr(Path, "rglob", walk)


def _save(user, source: Path, sha: str, quota: int):
    return save_copy(
        user, source, source.name, sha, source.stat().st_size,
        strategy="copy", quota_bytes=quota, device_id=None, origin={},
    )


def test_quota_counts_catalogue_and_queued_bytes(alice, tmp_path: Path, monkeypatch) -> None:
    _no_walk(monkeypatch)
    source = tmp_path / "IMG_0002.jpg"
    source.write_bytes(b"x" * 10)

    # 100 catalogued + 10 new fits in 110.
    assert _save(alice, source, "b" * 64, quota=110).created

    # The queued 10 bytes count too, before the item is catalogued.
    other = tmp_path / "IMG_0003.jpg"
    other.write_bytes(b"y" * 10)
    with pytest.raises(LibraryQuotaExceeded):
        _save(alice, other, "c" * 64, quota=119)
    assert _save(alice, other, "c" * 64, quota=120).created


def test_import_upload_quota_reads_the_counter(alice, monkeypatch) -> None:
    from core.sync.sync_upload_service import SyncUploadService

    _no_walk(monkeypatch)
    assert SyncUploadService.remaining_quota(alice, 1000) == 900


def test_a_save_cut_by_a_full_disk_leaves_no_half_photo_for_the_next_try(
    alice, tmp_path: Path, monkeypatch
) -> None:
    data = b"whole photo " * 1000
    sha = hashlib.sha256(data).hexdigest()
    source = tmp_path / "IMG_0004.jpg"
    source.write_bytes(data)

    def disk_full(origin, destination):
        Path(destination).write_bytes(data[:100])
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as full:
        full.setattr(fs_clone.shutil, "copyfile", disk_full)
        with pytest.raises(OSError):
            _save(alice, source, sha, quota=10**6)
    assert [path for path in alice.media_root.rglob("*") if path.is_file()] == []

    assert _save(alice, source, sha, quota=10**6).path.read_bytes() == data


def test_a_half_photo_left_by_an_older_version_is_not_taken_for_the_photo(alice, tmp_path: Path) -> None:
    data = b"whole photo " * 1000
    sha = hashlib.sha256(data).hexdigest()
    source = tmp_path / "IMG_0004.jpg"
    source.write_bytes(data)
    half = alice.media_root / "shared" / now_iso()[:7] / f"{sha[:12]}-IMG_0004.jpg"
    half.parent.mkdir(parents=True)
    half.write_bytes(data[:100])

    assert _save(alice, source, sha, quota=10**6).path.read_bytes() == data
    assert half.read_bytes() == data[:100]
