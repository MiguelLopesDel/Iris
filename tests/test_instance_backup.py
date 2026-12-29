"""Whole-instance backup: consistent, incremental, verifiable, restorable."""

from __future__ import annotations

import errno
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

from core.accounts.auth import hash_password
from core.accounts.users_db import create_user
from core.catalog.indexer_db import init_db
from core.catalog.space_catalog import add_item, space_root
from core.features.shared_spaces import add_member, create_space
from core.library import instance_backup
from core.library.instance_backup import BackupError
from core.library.library_trash import move_to_trash
from tests.catalog import insert_media, insert_media_many

PASSWORD = "synthetic backup password"
T0 = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _plain_snapshots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep databases as files in the snapshot whatever disk runs the tests.

    A destination without reflink keeps them as pages instead; the tests of
    that layout ask for it with ``no_reflink``.
    """
    monkeypatch.setattr(instance_backup, "_can_reflink", lambda directory: True)


def _image(path: Path, colour: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (24, 16), colour).save(path)
    return path


def _catalogue(db_path: Path, *images: Path) -> None:
    init_db(db_path).close()
    with sqlite3.connect(db_path) as connection:
        insert_media_many(connection,
            "INSERT INTO media (arquivo, caminho, embedding) VALUES (?, ?, ?)",
            [(image.name, str(image), b"\0" * 16) for image in images],
        )


@pytest.fixture
def instance(tmp_path: Path) -> dict[str, Path]:
    """Two accounts, a shared space, a legacy media root and rebuildable clutter."""
    data, media = tmp_path / "data", tmp_path / "media"
    alice = create_user(data / "users.db", data, username="alice",
                        password_hash=hash_password(PASSWORD), is_admin=True)
    bob = create_user(data / "users.db", data, username="bob",
                      password_hash=hash_password(PASSWORD))
    alice_photo = _image(alice.media_root / "alice.jpg", (200, 20, 20))
    legacy = _image(media / "old" / "legacy.jpg", (20, 200, 20))  # outside data/
    _catalogue(alice.db_path, alice_photo, legacy)
    _catalogue(bob.db_path, _image(bob.media_root / "bob.jpg", (20, 20, 200)))
    (data / "secret_key").write_bytes(b"synthetic secret")

    space = create_space(data / "users.db", alice.id, "Family")
    add_member(data / "users.db", space.id, alice.id, "bob", "viewer")
    add_item(space_root(data, space.id), alice_photo, "alice.jpg", alice.id)

    # Rebuildable or transient: must stay out of the backup.
    (data / "users" / "1" / "thumbnails").mkdir()
    (data / "users" / "1" / "thumbnails" / "t.jpg").write_bytes(b"thumb")
    (data / "users" / "1" / "iris_image.faiss").write_bytes(b"index")
    (data / "users" / "1" / "iris.embedding.vec").write_bytes(b"vectors")
    (data / "users" / "1" / "iris.embedding.sq8").write_bytes(b"summary")
    (data / "users" / "1" / "sync_uploads").mkdir()
    (data / "users" / "1" / "sync_uploads" / "x.part").write_bytes(b"half")
    return {"data": data, "media": media, "space_id": Path(str(space.id))}


def _roots(instance: dict[str, Path]) -> dict[str, Path]:
    return {"data": instance["data"], "media": instance["media"]}


def _manifest(snapshot: Path) -> dict:
    """The manifest with its entries, read as a person would: JSON and gzip, no Iris."""
    manifest = json.loads((snapshot / "manifest.json").read_text())
    if manifest["format"] >= 3:
        with gzip.open(snapshot / "files.jsonl.gz", "rt") as lines:
            manifest["files"] = [json.loads(line) for line in lines]
    return manifest


def _as_before_format_3(snapshot: Path) -> Path:
    """Rewrite ``snapshot``'s manifest the way Iris wrote it up to v0.22.1 (and, with pages, after)."""
    manifest = _manifest(snapshot)
    for entry in manifest["files"]:
        for name in ("source_ctime_ns", "source_inode", "source_device"):
            entry.setdefault(name, None)
    manifest["format"] = 2 if any("pages" in entry for entry in manifest["files"]) else 1
    path = snapshot / "manifest.json"
    os.chmod(path, 0o644)
    path.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    (snapshot / "files.jsonl.gz").unlink()
    summary = snapshot / "summary.json"
    os.chmod(summary, 0o644)
    summary.write_text(json.dumps(json.loads(summary.read_text()) | {"format": manifest["format"]}))
    return snapshot


def _downgrade_space_catalogue_to_v2(root: Path) -> None:
    """Write the prior on-disk schema, preserving the space's catalogued items."""
    database = root / "space.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        items = connection.execute(
            "SELECT id, sha256, storage_name, original_name, mime_type, size_bytes, "
            "added_by, added_at, removed_at, removed_by, storage_method, purged_at "
            "FROM items"
        ).fetchall()
        usage = connection.execute("SELECT bytes FROM usage WHERE id = 1").fetchone()[0]
    finally:
        connection.close()
    Path(f"{database}-wal").unlink(missing_ok=True)
    Path(f"{database}-shm").unlink(missing_ok=True)

    old_database = root / "space-v2.db"
    connection = sqlite3.connect(old_database)
    try:
        connection.executescript(
            """
            CREATE TABLE items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sha256 TEXT NOT NULL,
                storage_name TEXT NOT NULL,
                original_name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                added_by INTEGER,
                added_at TEXT NOT NULL,
                removed_at TEXT,
                removed_by INTEGER,
                storage_method TEXT NOT NULL DEFAULT 'copy',
                purged_at TEXT
            );
            CREATE UNIQUE INDEX idx_items_visible_sha256 ON items(sha256)
                WHERE removed_at IS NULL;
            CREATE INDEX idx_items_sha256 ON items(sha256);
            CREATE INDEX idx_items_trash ON items(removed_at)
                WHERE removed_at IS NOT NULL AND purged_at IS NULL;
            CREATE TABLE usage (id INTEGER PRIMARY KEY CHECK (id = 1), bytes INTEGER NOT NULL);
            PRAGMA user_version = 2;
            """
        )
        connection.executemany(
            "INSERT INTO items (id, sha256, storage_name, original_name, mime_type, "
            "size_bytes, added_by, added_at, removed_at, removed_by, storage_method, purged_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            items,
        )
        connection.execute("INSERT INTO usage (id, bytes) VALUES (1, ?)", (usage,))
        connection.commit()
    finally:
        connection.close()
    database.unlink()
    old_database.rename(database)


def test_snapshot_holds_the_recovery_unit_and_nothing_rebuildable(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    summary = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0)
    assert summary.snapshot.name == "iris-backup-20260923T120000Z"
    assert summary.snapshot.stat().st_mode & 0o077 == 0
    paths = {f"{e['root']}/{e['path']}" for e in _manifest(summary.snapshot)["files"]}
    space = instance["space_id"]
    for expected in (
        "data/users.db", "data/secret_key", "data/users/1/iris.db", "data/users/2/iris.db",
        "data/users/1/media/alice.jpg", "data/users/2/media/bob.jpg",
        f"data/spaces/{space}/space.db", "media/old/legacy.jpg",
    ):
        assert expected in paths, expected
    assert any(p.startswith(f"data/spaces/{space}/media/") for p in paths)
    for rebuildable in ("thumbnails", ".faiss", ".vec", ".sq8", ".part", "-wal", "-shm"):
        assert not any(rebuildable in p for p in paths), rebuildable
    assert summary.warnings == []
    assert instance_backup.verify(summary.snapshot) == []


def test_verify_and_restore_support_a_read_only_snapshot(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    paths_before = sorted(path.relative_to(snapshot) for path in snapshot.rglob("*"))
    paths = [snapshot, *snapshot.rglob("*")]
    try:
        for path in paths:
            path.chmod(0o555 if path.is_dir() else 0o444)

        assert instance_backup.verify(snapshot) == []
        restored = instance_backup.restore(snapshot, {
            "data": tmp_path / "restored-data",
            "media": tmp_path / "restored-media",
        })
        assert restored == {}
        assert (tmp_path / "restored-data/users.db").is_file()
        assert (tmp_path / "restored-media/old/legacy.jpg").is_file()
        assert sorted(path.relative_to(snapshot) for path in snapshot.rglob("*")) == paths_before
    finally:
        for path in reversed(paths):
            path.chmod(0o755 if path.is_dir() else 0o644)


def test_second_snapshot_links_unchanged_files_and_copies_new_ones(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    dest = tmp_path / "backups"
    first = instance_backup.create(_roots(instance), dest, now=T0)
    _image(instance["data"] / "users" / "2" / "media" / "new.jpg", (1, 2, 3))
    second = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))

    photo = "data/users/2/media/bob.jpg"
    assert (first.snapshot / photo).stat().st_ino == (second.snapshot / photo).stat().st_ino
    assert (second.snapshot / "data/users/2/media/new.jpg").is_file()
    # A database that did not change is stored once, like a photo.
    db = "data/users.db"
    assert (first.snapshot / db).stat().st_ino == (second.snapshot / db).stat().st_ino
    assert second.linked >= 4 and second.files == first.files + 1
    assert instance_backup.verify(second.snapshot) == []


def test_daily_backups_read_an_unchanged_photo_once_a_month_not_every_day(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup of an unchanged library must not read the library again."""
    dest = tmp_path / "backups"
    instance_backup.create(_roots(instance), dest, now=T0)

    reads: list[Path] = []
    original_open = Path.open

    def recording_open(self: Path, *args: object, **kwargs: object):
        if self.name == "bob.jpg":
            reads.append(self)
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", recording_open)
    for day in range(1, 31):
        instance_backup.create(_roots(instance), dest, now=T0 + timedelta(days=day))

    assert len(reads) == 1 and reads[0].is_relative_to(dest)


def test_daily_backups_replace_a_stored_copy_that_rotted(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    dest = tmp_path / "backups"
    first = instance_backup.create(_roots(instance), dest, now=T0).snapshot
    stored = first / "data" / "users" / "2" / "media" / "bob.jpg"
    os.chmod(stored, 0o644)
    with stored.open("r+b") as handle:
        handle.seek(10)
        handle.write(b"\xff")

    results = [
        instance_backup.create(_roots(instance), dest, now=T0 + timedelta(days=day))
        for day in range(1, 31)
    ]

    noticed = [result for result in results if result.warnings]
    assert len(noticed) == 1 and "bob.jpg" in noticed[0].warnings[0]
    original = (instance["data"] / "users" / "2" / "media" / "bob.jpg").read_bytes()
    assert (results[-1].snapshot / "data/users/2/media/bob.jpg").read_bytes() == original
    assert instance_backup.verify(results[-1].snapshot) == []


def test_a_moved_photo_is_not_linked_to_a_stored_copy_that_rotted(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    dest = tmp_path / "backups"
    old = instance["data"] / "import" / "clip.mp4"
    old.parent.mkdir(parents=True)
    old.write_bytes(os.urandom(300_000))
    first = instance_backup.create(_roots(instance), dest, now=T0).snapshot
    stored = first / "data" / "import" / "clip.mp4"
    os.chmod(stored, 0o644)
    with stored.open("r+b") as handle:
        handle.write(b"damaged")
    moved = instance["data"] / "archive" / "clip.mp4"
    moved.parent.mkdir(parents=True)
    os.rename(old, moved)

    second = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))

    assert (second.snapshot / "data/archive/clip.mp4").read_bytes() == moved.read_bytes()
    assert instance_backup.verify(second.snapshot) == []


def test_a_moved_file_is_linked_by_content_not_copied_again(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    """Attaching a library moves every original: the backup must not store them twice."""
    dest = tmp_path / "backups"
    old = instance["data"] / "import" / "library" / "clip.mp4"
    old.parent.mkdir(parents=True)
    old.write_bytes(os.urandom(300_000))
    first = instance_backup.create(_roots(instance), dest, now=T0)

    moved = instance["data"] / "archive" / "clip.mp4"
    moved.parent.mkdir(parents=True)
    os.rename(old, moved)
    second = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))

    assert (second.snapshot / "data/archive/clip.mp4").stat().st_ino == (
        first.snapshot / "data/import/library/clip.mp4"
    ).stat().st_ino
    assert not (second.snapshot / "data/import/library/clip.mp4").exists()
    # Nothing was written again: the databases did not change either.
    assert second.copied == 0
    assert instance_backup.verify(second.snapshot) == []


def test_identical_files_in_one_snapshot_are_stored_once(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    content = os.urandom(200_000)
    for name in ("a.bin", "copy-of-a.bin"):
        (instance["data"] / "extra").mkdir(exist_ok=True)
        (instance["data"] / "extra" / name).write_bytes(content)
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    a, b = snapshot / "data/extra/a.bin", snapshot / "data/extra/copy-of-a.bin"
    assert a.stat().st_ino == b.stat().st_ino and b.read_bytes() == content
    assert instance_backup.verify(snapshot) == []


def test_file_edited_in_place_with_the_same_size_is_copied_again(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    dest = tmp_path / "backups"
    instance_backup.create(_roots(instance), dest, now=T0)
    photo = instance["data"] / "users" / "2" / "media" / "bob.jpg"
    edited = bytearray(photo.read_bytes())
    edited[-3] ^= 0xFF  # same size, different bytes, e.g. a rotation flag
    photo.write_bytes(bytes(edited))
    stat = photo.stat()
    os.utime(photo, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    second = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))
    assert (second.snapshot / "data/users/2/media/bob.jpg").read_bytes() == bytes(edited)
    assert instance_backup.verify(second.snapshot) == []


def test_disk_without_hard_links_falls_back_to_copies(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "backups"
    instance_backup.create(_roots(instance), dest, now=T0)

    def no_links(*_: object) -> None:
        raise OSError(1, "Operation not permitted")  # exFAT

    monkeypatch.setattr(instance_backup.os, "link", no_links)
    second = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))
    assert second.linked == 0 and second.warnings == []
    assert instance_backup.verify(second.snapshot) == []


def test_backing_up_keeps_the_locks_this_process_has_on_its_databases(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    # The server backs itself up. Reading the start of a live database closed
    # a descriptor of it and dropped the server's locks: the next process to
    # close it removed the WAL, and what the server committed after was lost.
    databases = [
        instance["data"] / "users.db",
        *(instance["data"] / "users").glob("*/iris.db"),
        next(instance["data"].rglob("space.db")),
    ]
    live = [sqlite3.connect(path) for path in databases]
    try:
        for connection in live:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("CREATE TABLE after_backup (value TEXT)")
            connection.commit()
        instance_backup.create(_roots(instance), tmp_path / "backups", now=T0)
        for path in databases:
            subprocess.run([sys.executable, "-c", (
                "import sqlite3, sys\n"
                "other = sqlite3.connect(sys.argv[1])\n"
                "other.execute(\"INSERT INTO after_backup VALUES ('other')\")\n"
                "other.commit()\n"
                "other.close()"
            ), str(path)], check=True, timeout=60)
        for path, connection in zip(databases, live, strict=True):
            connection.execute("INSERT INTO after_backup VALUES ('server')")
            connection.commit()
            fresh = sqlite3.connect(path)
            rows = fresh.execute("SELECT value FROM after_backup ORDER BY rowid").fetchall()
            fresh.close()
            assert rows == [("other",), ("server",)], path.name
    finally:
        for connection in live:
            connection.close()


@pytest.mark.parametrize("content", [b"", b"Windows thumbnail cache, not SQLite" * 40])
def test_a_db_file_that_is_not_sqlite_is_backed_up_as_a_file(
    instance: dict[str, Path], tmp_path: Path, content: bytes
) -> None:
    (instance["media"] / "old" / "Thumbs.db").write_bytes(content)
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    kinds = {entry["path"]: entry["kind"] for entry in _manifest(snapshot)["files"]}
    assert kinds["old/Thumbs.db"] == "file"
    assert (snapshot / "media" / "old" / "Thumbs.db").read_bytes() == content


def test_uncommitted_writes_are_not_captured(instance: dict[str, Path], tmp_path: Path) -> None:
    writer = sqlite3.connect(instance["data"] / "users.db")
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE users SET display_name = 'half-written' WHERE username = 'bob'")
    try:
        snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    finally:
        writer.rollback()
        writer.close()
    with sqlite3.connect(snapshot / "data" / "users.db") as copy:
        names = [row[0] for row in copy.execute("SELECT display_name FROM users")]
    assert "half-written" not in names


def test_originals_outside_the_backed_up_roots_are_reported(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    dest = tmp_path / "backups"
    with pytest.raises(BackupError, match="legacy.jpg"):
        instance_backup.create({"data": instance["data"]}, dest, now=T0)
    assert list(dest.glob("iris-backup-*")) == []


def test_missing_media_root_does_not_publish_a_partial_snapshot(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    dest = tmp_path / "backups"
    with pytest.raises(BackupError, match="media"):
        instance_backup.create(
            {"data": instance["data"], "media": tmp_path / "missing"}, dest, now=T0
        )
    assert list(dest.glob("iris-backup-*")) == []


def _point_alice_at(instance: dict[str, Path], path: Path) -> None:
    with sqlite3.connect(instance["data"] / "users" / "1" / "iris.db") as connection:
        connection.execute("UPDATE media SET caminho = ? WHERE arquivo = 'alice.jpg'", (str(path),))


def _no_copying(monkeypatch: pytest.MonkeyPatch) -> None:
    def copying(*_: object) -> str:
        raise AssertionError("nothing may be copied once an original is missing unaccepted")

    monkeypatch.setattr(instance_backup, "_copy_hashing", copying)


def test_a_missing_original_is_never_accepted_silently(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Part of a catalogue missing on the first backup: lost just now, or long ago? Ask."""
    gone = instance["data"] / "users" / "1" / "media" / "gone.jpg"
    _point_alice_at(instance, gone)  # alice's legacy photo is still there
    dest = tmp_path / "backups"
    _no_copying(monkeypatch)
    with pytest.raises(BackupError, match=r"1 originais.*gone\.jpg.*--accept-missing"):
        instance_backup.create(_roots(instance), dest, now=T0)
    assert list(dest.glob("iris-backup-*")) == [] and list(dest.glob(".incomplete-*")) == []
    assert not (instance["data"] / instance_backup.ACCEPTED_MISSING_FILE).exists()


def test_accepted_absences_are_reported_and_new_ones_fail_again(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    gone = instance["data"] / "users" / "1" / "media" / "gone.jpg"
    _point_alice_at(instance, gone)
    dest = tmp_path / "backups"
    accepted = instance_backup.create(_roots(instance), dest, now=T0, accept_missing=True)

    assert _manifest(accepted.snapshot)["missing_originals"] == [f"users/1/iris.db:{gone}"]
    assert any("1 itens do catálogo sem o arquivo original, aceitos" in w for w in accepted.warnings)
    # The decision is part of the instance, so it travels with the backup.
    assert (accepted.snapshot / "data" / instance_backup.ACCEPTED_MISSING_FILE).is_file()
    assert instance_backup.verify(accepted.snapshot) == []

    later = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))
    assert _manifest(later.snapshot)["missing_originals"] == [f"users/1/iris.db:{gone}"]

    # A new absence is a new decision.
    with sqlite3.connect(instance["data"] / "users" / "1" / "iris.db") as connection:
        insert_media(connection, "INSERT INTO media (arquivo, caminho, embedding) VALUES ('new.jpg', ?, ?)",
                           (str(gone.with_name("new.jpg")), b"\0" * 16))
    with pytest.raises(BackupError, match=r"new\.jpg"):
        instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=2))


def test_an_original_held_by_the_previous_backup_that_vanished_stops_it_before_copying(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "backups"
    instance_backup.create(_roots(instance), dest, now=T0)
    (instance["data"] / "users" / "1" / "media" / "alice.jpg").unlink()  # deleted outside Iris
    with monkeypatch.context() as patched:
        _no_copying(patched)
        with pytest.raises(BackupError, match=r"sumiram.*alice\.jpg.*restaure"):
            instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))
    assert len(list(dest.glob("iris-backup-*"))) == 1
    # Accepting the loss is still possible, explicitly.
    accepted = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=2), accept_missing=True)
    assert instance_backup.verify(accepted.snapshot) == []


def test_a_catalogue_with_no_original_at_all_looks_like_an_unmounted_disk(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    (instance["data"] / "users" / "2" / "media" / "bob.jpg").unlink()
    dest = tmp_path / "backups"
    with pytest.raises(BackupError, match=r"nenhum original de users/2/iris.db.*bob\.jpg.*montado"):
        instance_backup.create(_roots(instance), dest, now=T0)
    assert list(dest.glob("iris-backup-*")) == []


def test_relinked_library_path_takes_precedence_over_stale_legacy_path(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    library = instance["data"] / "users" / "1" / "library" / "default"
    photo = _image(library / "relinked.jpg", (3, 4, 5))
    database = instance["data"] / "users" / "1" / "iris.db"
    with sqlite3.connect(database) as connection:
        library_id = connection.execute(
            "INSERT INTO media_libraries (name, root_path) VALUES (?, ?)",
            ("default", str(library)),
        ).lastrowid
        insert_media(connection,
            "INSERT INTO media (arquivo, caminho, library_id, storage_path, embedding) "
            "VALUES (?, ?, ?, ?, ?)",
            (photo.name, "/old/not/there/relinked.jpg", library_id, photo.name, b"\0" * 16),
        )
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    assert instance_backup.verify(snapshot) == []


def test_missing_trashed_original_does_not_publish_snapshot(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    database = instance["data"] / "users" / "2" / "iris.db"
    photo = instance["data"] / "users" / "2" / "media" / "bob.jpg"
    with sqlite3.connect(database) as connection:
        item_id = connection.execute("SELECT id FROM media WHERE arquivo = 'bob.jpg'").fetchone()[0]
    move_to_trash(database, {item_id: photo})
    held = database.parent / "trash" / str(item_id) / photo.name
    held.unlink()
    with pytest.raises(BackupError, match="bob.jpg"):
        instance_backup.create(_roots(instance), tmp_path / "backups", now=T0)


def test_missing_session_secret_does_not_publish_snapshot(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    (instance["data"] / "secret_key").unlink()
    with pytest.raises(BackupError, match="secret_key"):
        instance_backup.create(_roots(instance), tmp_path / "backups", now=T0)


def test_effective_environment_secret_is_captured(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IRIS_SECRET_KEY", "effective synthetic secret")
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    assert (snapshot / "data" / "secret_key").read_text() == "effective synthetic secret"
    assert instance_backup.verify(snapshot) == []


def test_database_change_during_media_copy_is_captured(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Databases are taken after the files: a write while the photos are being
    # copied (a phone renewing its session) is simply part of the backup.
    original_copy = instance_backup._copy_hashing
    changed = False

    def copy_while_account_changes(source: Path, target: Path) -> str:
        nonlocal changed
        result = original_copy(source, target)
        if source.suffix == ".jpg" and not changed:
            changed = True
            with sqlite3.connect(instance["data"] / "users.db") as connection:
                connection.execute(
                    "UPDATE users SET display_name = 'changed' WHERE username = 'bob'"
                )
        return result

    monkeypatch.setattr(instance_backup, "_copy_hashing", copy_while_account_changes)
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    assert changed
    with sqlite3.connect(snapshot / "data" / "users.db") as connection:
        name = connection.execute("SELECT display_name FROM users WHERE username = 'bob'").fetchone()[0]
    assert name == "changed"
    assert instance_backup.verify(snapshot) == []


def _write_during_database_capture(instance, monkeypatch, *, times: int) -> list[int]:
    """Write to users.db right after its capture, on the first ``times`` attempts."""
    monkeypatch.setattr(instance_backup, "_DB_CAPTURE_RETRY_SECONDS", 0)
    original = instance_backup._sqlite_copy
    writes: list[int] = []

    def copy_then_write(source: Path, destination: Path) -> None:
        original(source, destination)
        if source.name == "users.db" and len(writes) < times:
            writes.append(1)
            with sqlite3.connect(source) as connection:
                connection.execute(
                    "UPDATE users SET display_name = ? WHERE username = 'bob'", (f"write {len(writes)}",)
                )

    monkeypatch.setattr(instance_backup, "_sqlite_copy", copy_then_write)
    return writes


def test_a_write_while_databases_are_captured_retries_only_the_databases(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes = _write_during_database_capture(instance, monkeypatch, times=1)
    copies: list[Path] = []
    original_copy = instance_backup._copy_hashing

    def counting_copy(source: Path, target: Path) -> str:
        copies.append(source)
        return original_copy(source, target)

    monkeypatch.setattr(instance_backup, "_copy_hashing", counting_copy)
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot

    assert writes == [1]
    assert len(copies) == len(set(copies))  # photos were not copied again
    with sqlite3.connect(snapshot / "data" / "users.db") as connection:
        name = connection.execute("SELECT display_name FROM users WHERE username = 'bob'").fetchone()[0]
    assert name == "write 1"
    assert instance_backup.verify(snapshot) == []


def test_a_database_that_never_stops_changing_does_not_publish_snapshot(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_during_database_capture(instance, monkeypatch, times=100)
    dest = tmp_path / "backups"
    with pytest.raises(BackupError, match="banco mudou durante o backup"):
        instance_backup.create(_roots(instance), dest, now=T0)
    assert list(dest.glob("iris-backup-*")) == []


def _arrive(data: Path, name: str) -> Path:
    """A phone's upload lands in alice's library and is catalogued."""
    photo = _image(data / "users" / "1" / "media" / name, (90, 90, 90))
    with sqlite3.connect(data / "users" / "1" / "iris.db") as connection:
        insert_media(connection,
            "INSERT INTO media (arquivo, caminho, embedding) VALUES (?, ?, ?)",
            (photo.name, str(photo), b"\0" * 16),
        )
    return photo


def test_a_photo_synced_while_the_media_is_copied_is_in_the_backup(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_copy = instance_backup._copy_hashing
    arrived: list[Path] = []

    def copy_while_a_phone_syncs(source: Path, target: Path) -> str:
        result = original_copy(source, target)
        # The "media" root is walked after "data": alice's folder is done.
        if source.name == "legacy.jpg" and not arrived:
            arrived.append(_arrive(instance["data"], "IMG_0001.jpg"))
        return result

    monkeypatch.setattr(instance_backup, "_copy_hashing", copy_while_a_phone_syncs)
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot

    assert arrived
    assert (snapshot / "data" / "users" / "1" / "media" / "IMG_0001.jpg").is_file()
    assert instance_backup.verify(snapshot) == []


def test_a_photo_synced_while_the_catalogues_are_copied_is_in_the_backup(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The catalogue copy already holds the row; the file must come along.
    original = instance_backup._sqlite_copy
    arrived: list[Path] = []

    def copy_while_a_phone_syncs(source: Path, destination: Path) -> None:
        if source.name == "iris.db" and source.parent.name == "1" and not arrived:
            arrived.append(_arrive(instance["data"], "IMG_0002.jpg"))
        original(source, destination)

    monkeypatch.setattr(instance_backup, "_sqlite_copy", copy_while_a_phone_syncs)
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot

    assert arrived
    assert (snapshot / "data" / "users" / "1" / "media" / "IMG_0002.jpg").is_file()
    assert instance_backup.verify(snapshot) == []


def test_files_that_never_stop_arriving_do_not_publish_snapshot(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_copy = instance_backup._copy_hashing
    count = 0

    def copy_while_files_keep_arriving(source: Path, target: Path) -> str:
        nonlocal count
        result = original_copy(source, target)
        count += 1
        late = instance["data"] / "users" / "1" / "media" / f"IMG_{count:04d}.jpg"
        late.write_bytes(f"photo {count}".encode())
        return result

    monkeypatch.setattr(instance_backup, "_copy_hashing", copy_while_files_keep_arriving)
    dest = tmp_path / "backups"
    with pytest.raises(BackupError, match="continuam chegando"):
        instance_backup.create(_roots(instance), dest, now=T0)
    assert list(dest.glob("iris-backup-*")) == []


def test_original_change_during_copy_does_not_publish_snapshot(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_copy = instance_backup._copy_hashing
    changed = False

    def copy_while_photo_changes(source: Path, target: Path) -> str:
        nonlocal changed
        result = original_copy(source, target)
        if source.suffix == ".jpg" and not changed:
            changed = True
            source.write_bytes(source.read_bytes() + b"changed")
        return result

    monkeypatch.setattr(instance_backup, "_copy_hashing", copy_while_photo_changes)
    dest = tmp_path / "backups"
    with pytest.raises(BackupError, match="mudou durante"):
        instance_backup.create(_roots(instance), dest, now=T0)
    assert changed
    assert list(dest.glob("iris-backup-*")) == []


def test_verify_rejects_manifest_that_omits_a_catalogued_photo(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    manifest = instance_backup.Manifest.load(snapshot)
    manifest.files = [entry for entry in manifest.files if entry.path != "users/1/media/alice.jpg"]
    for name in ("manifest.json", "files.jsonl.gz"):
        os.chmod(snapshot / name, 0o644)
    manifest.dump(snapshot)
    assert any("alice.jpg" in problem for problem in instance_backup.verify(snapshot))


def test_verify_works_after_the_original_disk_is_lost(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    instance["data"].rename(tmp_path / "lost-data")
    instance["media"].rename(tmp_path / "lost-media")
    assert instance_backup.verify(snapshot) == []


def test_verify_finds_corruption_and_interrupted_snapshots(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    photo = snapshot / "data" / "users" / "2" / "media" / "bob.jpg"
    os.chmod(photo, 0o644)
    with photo.open("r+b") as handle:  # bit rot
        handle.seek(10)
        handle.write(b"\xff")
    assert instance_backup.verify(snapshot) == ["conteúdo alterado: data/users/2/media/bob.jpg"]

    partial = tmp_path / "backups" / ".incomplete-20260923T130000Z"
    partial.mkdir()
    assert instance_backup.verify(partial) != []


def test_refuses_unsafe_destinations_and_non_instances(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    with pytest.raises(BackupError):
        instance_backup.create(_roots(instance), instance["data"] / "backups")
    with pytest.raises(BackupError):
        instance_backup.create({"data": tmp_path / "empty"}, tmp_path / "backups")


def test_restore_verifies_first_and_never_deletes_the_live_state(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    photo = snapshot / "data" / "users" / "2" / "media" / "bob.jpg"
    os.chmod(photo, 0o644)
    photo.write_bytes(b"corrupt")
    before = sorted(p.name for p in tmp_path.iterdir())
    with pytest.raises(BackupError):
        instance_backup.restore(snapshot, _roots(instance))
    assert sorted(p.name for p in tmp_path.iterdir()) == before  # nothing touched


def test_a_restore_that_cannot_swap_every_folder_puts_back_those_it_did(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    marker = instance["data"] / "written-after-the-backup"
    marker.write_text("live")
    real_rename = os.rename

    def rename(source, target):
        if Path(source) == instance["media"]:  # the disk's own mount point
            raise OSError(errno.EBUSY, "Device or resource busy")
        real_rename(source, target)

    monkeypatch.setattr(os, "rename", rename)
    with pytest.raises(BackupError, match="nada foi trocado"):
        instance_backup.restore(snapshot, _roots(instance))
    assert marker.read_text() == "live"
    assert (instance["media"] / "old" / "legacy.jpg").is_file()
    assert not list(tmp_path.glob("*.before-restore-*"))


def test_restored_instance_boots_with_accounts_libraries_and_spaces(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    data = instance["data"]
    space_id = int(instance["space_id"].name)
    # Simulate the prior release's space database before taking a real snapshot.
    _downgrade_space_catalogue_to_v2(space_root(data, space_id))
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    alice_photo = data / "users" / "1" / "media" / "alice.jpg"
    expected = hashlib.sha256(alice_photo.read_bytes()).hexdigest()

    # Disaster: a library loses its photo and its catalogue.
    alice_photo.rename(tmp_path / "lost.jpg")
    (data / "users" / "1" / "iris.db").rename(tmp_path / "lost.db")

    kept = instance_backup.restore(snapshot, _roots(instance), now=T0 + timedelta(days=1))
    assert kept["data"].name == "data.before-restore-20260924T120000Z"
    assert (kept["data"] / "users.db").is_file()  # the old state is kept aside
    assert hashlib.sha256(alice_photo.read_bytes()).hexdigest() == expected
    assert alice_photo.stat().st_mode & 0o777 == 0o600  # writable again, private
    assert not (data / "users" / "1" / "thumbnails").exists()

    script = rf'''
import hashlib
from fastapi.testclient import TestClient
import server

with TestClient(server.app) as alice, TestClient(server.app) as bob:
    for name, client in (("alice", alice), ("bob", bob)):
        assert client.post("/api/auth/login", data={{
            "username": name, "password": "{PASSWORD}"}}).status_code == 200
    rows = alice.get("/api/records").json()["records"]
    assert {{r["arquivo"] for r in rows}} == {{"alice.jpg", "legacy.jpg"}}
    assert alice.get(rows[0]["thumbnail_url"]).status_code == 200
    items = bob.get("/api/spaces/{instance["space_id"]}/items").json()["items"]
    original = bob.get(items[0]["original_url"])
    assert hashlib.sha256(original.content).hexdigest() == "{expected}"
    albums = bob.get("/api/spaces/{instance["space_id"]}/albums")
    assert albums.status_code == 200, albums.text
    assert albums.json()["albums"] == []
'''
    env = dict(
        os.environ,
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        IRIS_LOAD_MODEL="0",
        IRIS_SERVER_MODE="private",
        IRIS_SESSION_HTTPS_ONLY="false",
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=env,
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    with sqlite3.connect(data / "spaces" / str(space_id) / "space.db") as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3


def test_command_line_round_trip(instance: dict[str, Path], tmp_path: Path) -> None:
    dest = tmp_path / "backups"
    roots = [f"data={instance['data']}", f"media={instance['media']}"]
    assert instance_backup.main(["create", str(dest), *(f"--root={r}" for r in roots)]) == 0
    snapshot = next(dest.glob("iris-backup-*"))
    assert instance_backup.main(["verify", str(snapshot)]) == 0
    assert instance_backup.main(["restore", str(snapshot), *(f"--target={r}" for r in roots)]) == 0
    assert instance_backup.main(["verify", str(tmp_path / "nowhere")]) == 1


# -- version and retention ------------------------------------------------------


def _fake_snapshot(dest: Path, created: datetime, retention: str | None) -> Path:
    """A minimal snapshot as an older or newer Iris would have written it."""
    path = dest / f"iris-backup-{created.strftime('%Y%m%dT%H%M%SZ')}"
    path.mkdir(parents=True)
    manifest = {"format": 1, "created_at": created.isoformat(), "roots": {}, "files": [],
                "warnings": []}
    if retention is not None:
        manifest.update(retention=retention, iris_version="0.3.0", iris_commit="abc1234")
    (path / "manifest.json").write_text(json.dumps(manifest))
    return path


def test_every_snapshot_records_the_iris_version_that_wrote_it(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IRIS_COMMIT", "feed123")
    snapshot = instance_backup.create(_roots(instance), tmp_path / "b", now=T0).snapshot
    manifest = _manifest(snapshot)
    assert manifest["iris_version"] == instance_backup.iris_version()
    assert manifest["iris_commit"] == "feed123"
    assert manifest["retention"] == "policy"
    pinned = instance_backup.create(
        _roots(instance), tmp_path / "b", now=T0 + timedelta(hours=1), retention="pinned"
    ).snapshot
    assert _manifest(pinned)["retention"] == "pinned"
    [first, second] = instance_backup.snapshots(tmp_path / "b")
    assert (first.iris_version, first.iris_commit, first.prunable) == (
        instance_backup.iris_version(), "feed123", True
    )
    assert second.prunable is False


def test_policy_keeps_days_weeks_and_months_and_nothing_else(tmp_path: Path) -> None:
    dest = tmp_path / "b"
    start = datetime(2026, 1, 1, 3, 0, tzinfo=UTC)
    daily = [_fake_snapshot(dest, start + timedelta(days=n), "policy") for n in range(120)]
    policy = instance_backup.RetentionPolicy(daily=3, weekly=2, monthly=3)

    removed = set(instance_backup.prune(dest, policy))
    kept = [p for p in daily if p not in removed]
    assert [p.name[12:20] for p in kept] == [
        "20260228",  # month tier: newest of February
        "20260331",  # month tier: newest of March (April's is the 30th)
        "20260426",  # week tier: newest of ISO week 17 (week 18's is the 30th)
        "20260428", "20260429", "20260430",  # day tier: last three days
    ]
    assert all(p.exists() for p in kept) and not any(p.exists() for p in removed)
    assert daily[-1] in kept


def test_only_policy_snapshots_are_ever_pruned(tmp_path: Path) -> None:
    dest = tmp_path / "b"
    start = datetime(2025, 1, 1, tzinfo=UTC)
    legacy = [_fake_snapshot(dest, start + timedelta(days=n), None) for n in range(5)]
    pinned = _fake_snapshot(dest, start + timedelta(days=10), "pinned")
    managed = [_fake_snapshot(dest, start + timedelta(days=20 + n), "policy") for n in range(5)]
    policy = instance_backup.RetentionPolicy(daily=1, weekly=0, monthly=0)

    assert instance_backup.prune(dest, policy, dry_run=True) == managed[:-1]
    assert all(p.exists() for p in managed)  # a dry run deletes nothing

    assert instance_backup.prune(dest, policy) == managed[:-1]
    assert all(p.exists() for p in legacy) and pinned.exists() and managed[-1].exists()
    assert instance_backup.prune(dest, instance_backup.RetentionPolicy(0, 0, 0)) == []


def test_pruning_keeps_bytes_that_a_kept_snapshot_still_links(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    dest = tmp_path / "b"
    old = instance_backup.create(_roots(instance), dest, now=T0).snapshot
    new = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(days=1)).snapshot
    removed = instance_backup.prune(dest, instance_backup.RetentionPolicy(1, 0, 0))
    assert removed == [old] and not old.exists()
    assert instance_backup.verify(new) == []  # its hard-linked photos are intact


def test_prune_finishes_interrupted_deletions_and_ignores_incomplete_backups(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "b"
    _fake_snapshot(dest, T0, "policy")
    leftover = dest / ".pruning-iris-backup-20200101T000000Z"
    (leftover / "data").mkdir(parents=True)
    partial = dest / ".incomplete-20260923T130000Z"
    partial.mkdir()
    instance_backup.prune(dest, instance_backup.RetentionPolicy(1, 0, 0))
    assert not leftover.exists() and partial.exists()


def test_one_backup_at_a_time_per_destination(instance: dict[str, Path], tmp_path: Path) -> None:
    dest = tmp_path / "b"
    dest.mkdir()
    with instance_backup._exclusive(dest):
        with pytest.raises(BackupError, match="andamento"):
            instance_backup.create(_roots(instance), dest, now=T0)
        with pytest.raises(BackupError, match="andamento"):
            instance_backup.prune(dest, instance_backup.RetentionPolicy())


def _shared_bytes(path: Path) -> int:
    """Bytes of ``path`` stored in extents another file also uses (filefrag -v)."""
    output = subprocess.run(
        ["filefrag", "-v", "-b4096", str(path)], capture_output=True, text=True, check=True
    ).stdout
    shared = 0
    for line in output.splitlines():
        fields = [field.strip() for field in line.split(":")]
        if len(fields) >= 5 and fields[0].isdigit() and "shared" in fields[-1]:
            shared += int(fields[3].split()[0] if fields[3] else 0) * 4096
    return shared


def test_a_changed_database_is_a_fresh_copy_and_an_unchanged_one_a_link(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    dest = tmp_path / "backups"
    first = instance_backup.create(_roots(instance), dest, now=T0)
    with sqlite3.connect(instance["data"] / "users.db") as connection:
        connection.execute("UPDATE users SET display_name = 'renamed' WHERE username = 'bob'")
    second = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))

    changed, unchanged = "data/users.db", "data/users/2/iris.db"
    assert (first.snapshot / unchanged).stat().st_ino == (second.snapshot / unchanged).stat().st_ino
    assert (first.snapshot / changed).stat().st_ino != (second.snapshot / changed).stat().st_ino
    with sqlite3.connect(second.snapshot / changed) as connection:
        name = connection.execute("SELECT display_name FROM users WHERE username = 'bob'").fetchone()[0]
    assert name == "renamed"
    with sqlite3.connect(first.snapshot / changed) as connection:
        name = connection.execute("SELECT display_name FROM users WHERE username = 'bob'").fetchone()[0]
    assert name != "renamed"
    assert instance_backup.verify(first.snapshot) == []
    assert instance_backup.verify(second.snapshot) == []


def test_a_changed_catalogue_shares_its_unchanged_blocks_on_a_reflink_disk(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    probe = tmp_path / "probe"
    probe.write_bytes(b"x" * 4096)
    if not instance_backup._clone(probe, tmp_path / "probe-clone"):
        pytest.skip("this disk cannot reflink")
    catalogue = instance["data"] / "users" / "1" / "iris.db"
    with sqlite3.connect(catalogue) as connection:
        connection.execute("CREATE TABLE padding (blob BLOB)")
        connection.executemany("INSERT INTO padding VALUES (?)", [(os.urandom(3000),) for _ in range(2000)])
    dest = tmp_path / "backups"
    instance_backup.create(_roots(instance), dest, now=T0)
    with sqlite3.connect(catalogue) as connection:
        connection.execute("UPDATE padding SET blob = zeroblob(3000) WHERE rowid = 7")
    second = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))

    copy = second.snapshot / "data/users/1/iris.db"
    assert _shared_bytes(copy) > copy.stat().st_size * 0.9
    assert instance_backup.verify(second.snapshot) == []


# -- the manifest and its file list ------------------------------------------------


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_a_backup_does_not_write_the_list_of_files_as_text_again(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    """Issue #299: a file that did not change cost over 300 bytes in every backup."""
    many = 2000
    folder = instance["media"] / "many"
    folder.mkdir()
    for n in range(many):
        (folder / f"IMG_{n:04}.jpg").write_bytes(b"%d" % n)
    dest = tmp_path / "backups"
    instance_backup.create(_roots(instance), dest, now=T0)
    again = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1)).snapshot
    written = sum(p.stat().st_size for p in again.iterdir() if p.is_file())
    assert written / many < 110  # the sha256 alone is 32 bytes that do not compress
    # The list is whole: no backup depends on another's.
    assert len(_manifest(again)["files"]) == instance_backup.snapshots(dest)[-1].files >= many


def test_the_list_of_files_survives_any_name(tmp_path: Path) -> None:
    names = ["a\nb.jpg", "café.jpg", os.fsdecode(b"latin-\xe9.jpg"), 'quote".jpg']
    entries = [
        instance_backup.Entry("media", name, 1, 2, "0" * 64, "file", 3, 4, None) for name in names
    ] + [instance_backup.Entry("data", "users.db", 1, 2, "0" * 64, "sqlite", pages=["full", "delta"])]
    manifest = instance_backup.Manifest(
        instance_backup.FORMAT_VERSION, T0.isoformat(), {"data": "/srv/data"}, entries, retention="policy"
    )
    manifest.dump(tmp_path)
    assert instance_backup.Manifest.load(tmp_path) == manifest


@pytest.mark.parametrize("damage", [
    "flipped byte", "cut short", "shorter but well formed", "missing", "unfinished", "foreign files value",
])
def test_a_damaged_list_of_files_is_refused_and_harms_no_other_backup(
    instance: dict[str, Path], tmp_path: Path, no_reflink: None, damage: str
) -> None:
    dest = tmp_path / "backups"
    first = instance_backup.create(_roots(instance), dest, now=T0).snapshot
    second = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(days=1)).snapshot
    listing, header = second / "files.jsonl.gz", second / "manifest.json"
    os.chmod(listing, 0o644)
    os.chmod(header, 0o644)
    raw = listing.read_bytes()
    if damage == "flipped byte":
        listing.write_bytes(raw[:40] + bytes([raw[40] ^ 1]) + raw[41:])
    elif damage == "cut short":
        listing.write_bytes(raw[: len(raw) // 2])
    elif damage == "shorter but well formed":
        listing.write_bytes(gzip.compress(b"".join(gzip.decompress(raw).splitlines(True)[:-1])))
    elif damage == "missing":
        listing.unlink()
    elif damage == "unfinished":  # the list is written before the manifest that vouches for it
        header.unlink()
    else:
        header.write_text(json.dumps(json.loads(header.read_text()) | {"files": []}))

    live = _tree(instance["data"])
    around = sorted(p.name for p in tmp_path.iterdir())
    assert instance_backup.verify(second) != []
    with pytest.raises(BackupError, match="nada foi alterado"):
        instance_backup.restore(second, _roots(instance))
    assert _tree(instance["data"]) == live
    assert sorted(p.name for p in tmp_path.iterdir()) == around

    # The others stand on their own, and the next backup starts from the last sound one.
    assert instance_backup.verify(first) == []
    third = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(days=2))
    assert instance_backup.verify(third.snapshot) == []
    assert (third.snapshot / "media/old/legacy.jpg").samefile(first / "media/old/legacy.jpg")


def test_a_backup_interrupted_while_writing_its_manifest_is_not_a_backup(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "backups"
    real, seen = instance_backup.Manifest.dump, []

    def stopped(manifest, snapshot: Path) -> None:
        real(manifest, snapshot)
        seen.append(snapshot.name)
        raise KeyboardInterrupt

    monkeypatch.setattr(instance_backup.Manifest, "dump", stopped)
    with pytest.raises(KeyboardInterrupt):
        instance_backup.create(_roots(instance), dest, now=T0)
    assert seen == [".incomplete-20260923T120000Z"]  # never written under the final name
    assert instance_backup.snapshots(dest) == []
    assert [p.name for p in dest.iterdir()] == [instance_backup.LOCK_NAME]


@pytest.mark.parametrize("reflink", [True, False])
def test_backups_from_before_the_compressed_list_stay_in_use(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reflink: bool
) -> None:
    monkeypatch.setattr(instance_backup, "_can_reflink", lambda directory: reflink)
    if not reflink:
        monkeypatch.setattr(instance_backup, "_clone", lambda source, destination: False)
    catalogue = _pad(instance, rows=300)
    dest = tmp_path / "backups"
    old = _as_before_format_3(instance_backup.create(_roots(instance), dest, now=T0).snapshot)
    assert json.loads((old / "manifest.json").read_text())["format"] == (1 if reflink else 2)
    assert instance_backup.verify(old) == []

    # The first new backup builds on the old one, and both restore.
    _edit(catalogue)
    new = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(days=1))
    assert (new.snapshot / "media/old/legacy.jpg").samefile(old / "media/old/legacy.jpg")
    if not reflink:
        assert _entry(new.snapshot)["pages"][:-1] == _entry(old)["pages"]
    listed = instance_backup.snapshots(dest)
    assert [info.path for info in listed] == [old, new.snapshot]
    assert listed[0].files == listed[1].files

    for snapshot in (old, new.snapshot):
        target = tmp_path / f"restored-{snapshot.name}"
        instance_backup.restore(snapshot, {"data": target / "data", "media": target / "media"})
        for entry in _manifest(snapshot)["files"]:
            restored = (target / entry["root"] / entry["path"]).read_bytes()
            assert (len(restored), hashlib.sha256(restored).hexdigest()) == (entry["size"], entry["sha256"])
        assert len(_tree(target)) == len(_manifest(snapshot)["files"])

    # Retention counts both kinds, and the new one keeps what it needs of the old chain.
    assert instance_backup.prune(dest, instance_backup.RetentionPolicy(1, 0, 0)) == [old]
    assert instance_backup.verify(new.snapshot) == []


# -- databases kept as pages, on a disk without reflink (ext4, NTFS, exFAT) --------

CATALOGUE = "data/users/1/iris.db"


@pytest.fixture
def no_reflink(monkeypatch: pytest.MonkeyPatch) -> None:
    """The destination behaves like ext4 or exFAT: no block sharing, databases kept as pages."""
    monkeypatch.setattr(instance_backup, "_clone", lambda source, destination: False)
    monkeypatch.setattr(instance_backup, "_can_reflink", lambda directory: False)


def _pad(instance: dict[str, Path], rows: int = 2000) -> Path:
    """Give alice's catalogue enough pages (~6 MB) for sizes to mean something."""
    catalogue = instance["data"] / "users" / "1" / "iris.db"
    with sqlite3.connect(catalogue) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS padding (blob BLOB)")
        connection.executemany("INSERT INTO padding VALUES (?)", [(os.urandom(3000),) for _ in range(rows)])
    return catalogue


def _edit(catalogue: Path, rowid: int = 7) -> None:
    with sqlite3.connect(catalogue) as connection:
        connection.execute("UPDATE padding SET blob = zeroblob(3000) WHERE rowid = ?", (rowid,))


def _entry(snapshot: Path, path: str = CATALOGUE) -> dict:
    return next(e for e in _manifest(snapshot)["files"] if f"{e['root']}/{e['path']}" == path)


def _pages_dir(dest: Path) -> Path:
    return dest / instance_backup.PAGES_DIR


def _stored_bytes(dest: Path) -> int:
    """What the destination holds, each inode once (hard links are not counted twice)."""
    sizes = {}
    for path in dest.rglob("*"):
        if path.is_file() and not path.is_symlink():
            stat = path.stat()
            sizes[(stat.st_dev, stat.st_ino)] = stat.st_size
    return sum(sizes.values())


def test_without_reflink_a_backup_after_a_small_change_adds_kilobytes_not_the_catalogue(
    instance: dict[str, Path], tmp_path: Path, no_reflink: None
) -> None:
    catalogue = _pad(instance)
    dest = tmp_path / "backups"
    instance_backup.create(_roots(instance), dest, now=T0)
    first = _stored_bytes(dest)
    _edit(catalogue)
    instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))
    assert _stored_bytes(dest) - first < catalogue.stat().st_size * 0.05


def test_without_reflink_a_small_change_stores_only_the_pages_it_changed(
    instance: dict[str, Path], tmp_path: Path, no_reflink: None
) -> None:
    catalogue = _pad(instance)
    dest = tmp_path / "backups"
    first = instance_backup.create(_roots(instance), dest, now=T0).snapshot
    _edit(catalogue)
    second = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1)).snapshot

    entry = _entry(second)
    [full, delta] = [_pages_dir(dest) / name for name in entry["pages"]]
    assert entry["pages"][0] == _entry(first)["pages"][0]  # built on the previous copy
    assert delta.stat().st_size < entry["size"] * 0.02  # a few pages, not the catalogue again
    assert full.stat().st_size == _entry(first)["size"]
    # Not in the tree, and an unchanged database reuses its chain: nothing written.
    assert not (second / CATALOGUE).exists()
    assert _entry(second, "data/users.db")["pages"] == _entry(first, "data/users.db")["pages"]
    assert _pages_dir(dest).stat().st_mode & 0o777 == 0o700  # account databases inside
    assert instance_backup.verify(first) == [] and instance_backup.verify(second) == []


def test_a_restored_chain_is_the_database_the_snapshot_took(
    instance: dict[str, Path], tmp_path: Path, no_reflink: None
) -> None:
    catalogue = _pad(instance)
    dest = tmp_path / "backups"
    snapshots = [instance_backup.create(_roots(instance), dest, now=T0).snapshot]
    _edit(catalogue, 7)
    snapshots.append(instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1)).snapshot)
    _pad(instance, rows=300)  # grows: the delta holds new pages too
    _edit(catalogue, 1500)
    snapshots.append(instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=2)).snapshot)
    assert len(_entry(snapshots[-1])["pages"]) == 3

    for n, snapshot in enumerate(snapshots):
        target = tmp_path / f"restored-{n}"
        instance_backup.restore(snapshot, {"data": target / "data", "media": target / "media"})
        restored = target / CATALOGUE
        entry = _entry(snapshot)
        assert hashlib.sha256(restored.read_bytes()).hexdigest() == entry["sha256"]
        assert restored.stat().st_size == entry["size"]
        with sqlite3.connect(restored) as connection:
            rows = connection.execute("SELECT COUNT(*) FROM padding").fetchone()[0]
            seventh = connection.execute("SELECT blob FROM padding WHERE rowid = 7").fetchone()[0]
        assert rows == (2000 if n < 2 else 2300)
        assert (seventh == bytes(3000)) == (n > 0)


@pytest.mark.parametrize("damage", ["corrupt", "missing"])
def test_a_broken_link_in_the_chain_is_refused_without_touching_the_live_instance(
    instance: dict[str, Path], tmp_path: Path, no_reflink: None, damage: str
) -> None:
    catalogue = _pad(instance)
    dest = tmp_path / "backups"
    instance_backup.create(_roots(instance), dest, now=T0)
    _edit(catalogue, 7)
    instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))
    _edit(catalogue, 8)
    last = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=2)).snapshot
    middle = _pages_dir(dest) / _entry(last)["pages"][1]
    if damage == "corrupt":
        os.chmod(middle, 0o644)
        with middle.open("r+b") as handle:
            handle.seek(-100, os.SEEK_END)
            handle.write(b"rot" * 10)
    else:
        middle.rename(tmp_path / "elsewhere")
    live = {p: p.read_bytes() for p in (catalogue, instance["data"] / "users.db")}
    around = sorted(p.name for p in tmp_path.iterdir())

    problems = instance_backup.verify(last)
    assert problems and "iris.db" in problems[0]
    with pytest.raises(BackupError, match="nada foi alterado"):
        instance_backup.restore(last, _roots(instance))
    assert {p: p.read_bytes() for p in live} == live
    assert sorted(p.name for p in tmp_path.iterdir()) == around

    # The next backup does not build on the broken chain: it starts a new one.
    healed = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=3)).snapshot
    assert len(_entry(healed)["pages"]) == 1
    assert instance_backup.verify(healed) == []


def test_retention_keeps_every_link_a_kept_snapshot_needs(
    instance: dict[str, Path], tmp_path: Path, no_reflink: None
) -> None:
    catalogue = _pad(instance)
    dest = tmp_path / "backups"
    made = []
    for day in range(3):
        _edit(catalogue, 7 + day)
        made.append(instance_backup.create(_roots(instance), dest, now=T0 + timedelta(days=day)).snapshot)
    chain = _entry(made[-1])["pages"]
    assert len(chain) == 3  # each day's snapshot wrote one of its links

    removed = instance_backup.prune(dest, instance_backup.RetentionPolicy(1, 0, 0))
    assert removed == made[:2]
    assert all((_pages_dir(dest) / name).is_file() for name in chain)
    assert instance_backup.verify(made[-1]) == []

    # Once no snapshot lists the old chain, it goes too.
    fresh = instance_backup.create(
        _roots(instance), dest, now=T0 + timedelta(days=3), kind=instance_backup.FULL
    ).snapshot
    instance_backup.prune(dest, instance_backup.RetentionPolicy(1, 0, 0))
    needed = {name for e in _manifest(fresh)["files"] for name in e.get("pages", [])}
    assert {p.name for p in _pages_dir(dest).iterdir()} == needed
    assert not any(name in needed for name in chain)
    assert instance_backup.verify(fresh) == []


def test_a_chain_is_cut_by_a_rewrite_of_the_whole_catalogue_and_by_its_length(
    instance: dict[str, Path], tmp_path: Path, no_reflink: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalogue = _pad(instance)
    dest = tmp_path / "backups"
    instance_backup.create(_roots(instance), dest, now=T0)
    with sqlite3.connect(catalogue) as connection:
        connection.execute("DELETE FROM padding WHERE rowid % 2 = 0")
    sqlite3.connect(catalogue).execute("VACUUM")  # what the idle rewrite does
    rewritten = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1)).snapshot
    assert len(_entry(rewritten)["pages"]) == 1  # a full copy, not a delta of almost every page

    monkeypatch.setattr(instance_backup, "_DELTA_LIMIT", 2)
    lengths = []
    for hour in range(2, 5):
        _edit(catalogue, 1 + hour)
        made = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=hour)).snapshot
        lengths.append(len(_entry(made)["pages"]))
    assert lengths == [2, 3, 1]


def test_a_chain_goes_on_from_a_snapshot_of_a_reflink_disk(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalogue = _pad(instance)
    dest = tmp_path / "backups"
    monkeypatch.setattr(instance_backup, "_can_reflink", lambda directory: True)
    plain = instance_backup.create(_roots(instance), dest, now=T0).snapshot
    manifest = _manifest(plain)
    assert not any("pages" in e for e in manifest["files"])
    assert (plain / CATALOGUE).is_file()

    monkeypatch.setattr(instance_backup, "_can_reflink", lambda directory: False)
    _edit(catalogue)
    paged = instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1)).snapshot
    assert len(_entry(paged)["pages"]) == 1  # a new chain starts with a full copy
    assert [info.path for info in instance_backup.snapshots(dest)] == [plain, paged]
    assert instance_backup.verify(plain) == [] and instance_backup.verify(paged) == []
    instance_backup.restore(plain, {"data": tmp_path / "r/data", "media": tmp_path / "r/media"})
    assert hashlib.sha256((tmp_path / "r" / CATALOGUE).read_bytes()).hexdigest() == _entry(plain)["sha256"]


def test_a_failed_backup_leaves_no_pages_behind(
    instance: dict[str, Path], tmp_path: Path, no_reflink: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalogue = _pad(instance)
    dest = tmp_path / "backups"
    instance_backup.create(_roots(instance), dest, now=T0)
    before = sorted(p.name for p in _pages_dir(dest).iterdir())
    _edit(catalogue)
    monkeypatch.setattr(instance_backup, "_verify_tree", lambda *args, **kwargs: ["synthetic problem"])
    with pytest.raises(BackupError, match="synthetic problem"):
        instance_backup.create(_roots(instance), dest, now=T0 + timedelta(hours=1))
    assert sorted(p.name for p in _pages_dir(dest).iterdir()) == before


def test_databases_command_completes_a_copied_tree(
    instance: dict[str, Path], tmp_path: Path, no_reflink: None
) -> None:
    dest = tmp_path / "backups"
    snapshot = instance_backup.create(_roots(instance), dest, now=T0).snapshot
    copy = tmp_path / "copy"
    shutil.copytree(snapshot / "data", copy / "data")
    assert not (copy / CATALOGUE).exists()
    result = subprocess.run(
        [sys.executable, "-m", "core.library.instance_backup", "databases", str(snapshot),
         "--target", f"data={copy / 'data'}"],
        capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1],
    )
    assert result.returncode == 0, result.stderr
    for entry in _manifest(snapshot)["files"]:
        if entry["kind"] == "sqlite":
            written = copy / entry["root"] / entry["path"]
            assert hashlib.sha256(written.read_bytes()).hexdigest() == entry["sha256"]


def test_photos_in_a_folder_named_like_one_of_the_servers_are_backed_up(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    media = instance["data"] / "users" / "1" / "media"
    names = ("incoming", "thumbnails", "sync_uploads")
    with sqlite3.connect(instance["data"] / "users" / "1" / "iris.db") as conn:
        for name in names:
            photo = media / "Viagem" / name / f"{name}.jpg"
            photo.parent.mkdir(parents=True)
            photo.write_bytes(name.encode())
            conn.execute("INSERT INTO media (arquivo, caminho) VALUES (?, ?)", (photo.name, str(photo)))
    # The server's own, next to it, are still left out.
    (instance["data"] / "users" / "1" / "sync_uploads").mkdir(exist_ok=True)
    (instance["data"] / "users" / "1" / "sync_uploads" / "half.bin").write_bytes(b"half")

    summary = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0)

    paths = {f"{e['root']}/{e['path']}" for e in _manifest(summary.snapshot)["files"]}
    for name in names:
        assert f"data/users/1/media/Viagem/{name}/{name}.jpg" in paths
    assert not any(path.startswith(("data/users/1/thumbnails", "data/users/1/sync_uploads")) for path in paths)
    assert instance_backup.verify(summary.snapshot) == []


def test_a_full_backup_writes_its_own_copy_of_every_file(instance: dict[str, Path], tmp_path: Path) -> None:
    dest = tmp_path / "backups"
    first = instance_backup.create(_roots(instance), dest, now=T0)
    full = instance_backup.create(
        _roots(instance), dest, now=T0 + timedelta(hours=1), kind=instance_backup.FULL
    )
    photo, db = "data/users/2/media/bob.jpg", "data/users.db"
    for path in (photo, db):
        assert (first.snapshot / path).stat().st_ino != (full.snapshot / path).stat().st_ino
        assert _shared_bytes(full.snapshot / path) == 0
    assert full.linked == 0 and full.copied == full.files
    assert _manifest(full.snapshot)["kind"] == "full"
    assert instance_backup.verify(full.snapshot) == []


def test_a_reflinked_full_backup_has_its_own_files_sharing_the_unchanged_bytes(
    instance: dict[str, Path], tmp_path: Path
) -> None:
    probe = tmp_path / "probe"
    probe.write_bytes(b"x" * 4096)
    if not instance_backup._clone(probe, tmp_path / "probe-clone"):
        pytest.skip("this disk cannot reflink")
    big = instance["data"] / "users" / "2" / "media" / "clip.mp4"
    big.write_bytes(os.urandom(400_000))
    dest = tmp_path / "backups"
    first = instance_backup.create(_roots(instance), dest, now=T0)
    full = instance_backup.create(
        _roots(instance), dest, now=T0 + timedelta(hours=1), kind=instance_backup.FULL_SHARED
    )
    clip = "data/users/2/media/clip.mp4"
    assert (first.snapshot / clip).stat().st_ino != (full.snapshot / clip).stat().st_ino
    assert _shared_bytes(full.snapshot / clip) >= big.stat().st_size
    assert instance_backup.verify(full.snapshot) == []
    assert instance_backup.snapshots(dest)[-1].kind == "full-reflink"


def test_each_database_is_copied_once_per_backup(
    instance: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = instance_backup._sqlite_copy
    copies: list[Path] = []

    def counting(source: Path, destination: Path) -> None:
        copies.append(source)
        original(source, destination)

    monkeypatch.setattr(instance_backup, "_sqlite_copy", counting)
    snapshot = instance_backup.create(_roots(instance), tmp_path / "backups", now=T0).snapshot
    databases = [e for e in _manifest(snapshot)["files"] if e["kind"] == "sqlite"]
    assert len(copies) == len(databases) == len(set(copies))
