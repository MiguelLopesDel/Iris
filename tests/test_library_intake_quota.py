"""Saving a copy into a private library checks the quota without walking the media folder."""

from __future__ import annotations

import errno
import hashlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from core.accounts.auth import hash_password
from core.accounts.users_db import create_user
from core.catalog.indexer_db import init_db
from core.library import fs_clone
from core.library.library_intake import LibraryQuotaExceeded, save_copy
from core.sync.sync_db import ensure_tables, now_iso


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


def test_the_library_takes_other_writes_while_a_copy_is_being_made(alice, tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "VID_0001.mp4"
    source.write_bytes(b"video")
    copy = fs_clone.shutil.copyfile

    def copying(origin, destination):
        with sqlite3.connect(alice.db_path, timeout=0.1) as other:
            other.execute("UPDATE media SET arquivo = 'IMG_0009.jpg'")
        return copy(origin, destination)

    monkeypatch.setattr(fs_clone.shutil, "copyfile", copying)
    assert _save(alice, source, "d" * 64, quota=10**6).created


def _reserved(user, state: str, updated_at: str, received: int = 0) -> None:
    with sqlite3.connect(user.db_path) as conn:
        ensure_tables(conn)
        conn.execute(
            """INSERT INTO sync_uploads
            (id, device_id, filename, expected_size, expected_hash, received_size, state,
             temp_path, created_at, updated_at)
            VALUES (?, 'phone', 'VID_0002.mp4', 500, ?, ?, ?, '', ?, ?)""",
            (state, "e" * 64, received, state, updated_at, updated_at),
        )


def test_a_transfer_in_progress_holds_its_room(alice) -> None:
    from core.sync.sync_upload_service import SyncUploadService

    _reserved(alice, "receiving", now_iso())
    assert SyncUploadService.remaining_quota(alice, 1000) == 400


def test_a_transfer_given_up_on_gives_its_room_back(alice) -> None:
    from core.sync.sync_upload_service import SyncUploadService

    _reserved(alice, "uploading", (datetime.now(UTC) - timedelta(days=30)).isoformat(), received=20)
    assert SyncUploadService.remaining_quota(alice, 1000) == 880


def test_saving_an_item_whose_file_was_lost_takes_the_copy(alice, tmp_path: Path) -> None:
    alice.media_root.mkdir(parents=True, exist_ok=True)
    original = alice.media_root / "IMG_0001.jpg"
    original.write_bytes(b"x" * 100)
    (alice.media_root / "IMG_0002.jpg").write_bytes(b"another photo")
    shared = tmp_path / "IMG_0001.jpg"
    shared.write_bytes(b"x" * 100)
    assert _save(alice, shared, "a" * 64, quota=1000).state == "duplicate"

    original.unlink()
    assert _save(alice, shared, "a" * 64, quota=1000).created


def test_a_saved_copy_keeps_the_day_the_photo_was_taken(alice, tmp_path: Path) -> None:
    """Saved from a shared space, an old photo went to the top of the gallery as if taken today."""
    from PIL import Image

    from core.indexing.media_dates import capture_timestamp

    exif = Image.Exif()
    exif[0x0132] = "2015:03:04 10:20:30"  # the camera's wall clock
    source = tmp_path / "IMG_0009.jpg"
    Image.new("RGB", (8, 8)).save(source, exif=exif)
    sha = hashlib.sha256(source.read_bytes()).hexdigest()

    intake = _save(alice, source, sha, quota=1 << 20)

    with sqlite3.connect(alice.db_path) as conn:
        (captured,) = conn.execute("SELECT captured_at FROM sync_uploads WHERE id = ?", (intake.upload_id,)).fetchone()
    assert datetime.fromtimestamp(capture_timestamp(captured)) == datetime(2015, 3, 4, 10, 20, 30)


def test_a_saved_copy_without_a_date_says_nothing_about_it(alice, tmp_path: Path) -> None:
    source = tmp_path / "IMG_0010.jpg"
    source.write_bytes(b"not a real photo")
    intake = _save(alice, source, "d" * 64, quota=1 << 20)
    with sqlite3.connect(alice.db_path) as conn:
        assert conn.execute(
            "SELECT captured_at FROM sync_uploads WHERE id = ?", (intake.upload_id,)).fetchone() == ("",)
