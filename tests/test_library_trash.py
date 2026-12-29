"""The private library's Iris trash, without the HTTP layer."""

from __future__ import annotations

import errno
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from core.catalog.indexer_db import init_db
from core.features.concepts import create_concept_tables
from core.features.faces import create_face_tables, create_person
from core.library import library_trash
from core.library.library_trash import TrashItemNotFound, TrashRestoreConflict
from tests.catalog import insert_media

T0 = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)


@pytest.fixture
def library(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    db = tmp_path / "users" / "1" / "iris.db"
    media = tmp_path / "users" / "1" / "media"
    media.mkdir(parents=True)
    connection = init_db(db)
    create_face_tables(connection)
    create_concept_tables(connection)
    files: dict[str, Path] = {}
    for n, name in enumerate(("praia.jpg", "bolo.jpg", "gato.jpg"), start=1):
        path = media / name
        path.write_bytes(f"photo {n}".encode())
        files[name] = path
        insert_media(connection,
            "INSERT INTO media (id, arquivo, caminho, embedding, content_hash, descricao_ia)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (n, name, str(path), bytes([n]) * 16, f"hash-{n}", f"descrição {n}"),
        )
    connection.execute("INSERT INTO collections (id, name, created_at) VALUES (1, 'Férias', '')")
    connection.execute("INSERT INTO media_collections (meme_id, collection_id) VALUES (1, 1)")
    person = create_person(connection, "Ana")
    connection.execute(
        "INSERT INTO faces (meme_id, person_id, embedding, created_at) VALUES (1, ?, ?, '')",
        (person, b"\x01" * 8),
    )
    connection.commit()
    connection.close()
    return db, files


def _count(db: Path, sql: str) -> int:
    with sqlite3.connect(db) as connection:
        return int(connection.execute(sql).fetchone()[0])


def test_pages_hold_every_item_whatever_order_they_were_trashed_in(library) -> None:
    db, files = library
    for hours, (item, name) in enumerate(((3, "gato.jpg"), (1, "praia.jpg"), (2, "bolo.jpg"))):
        library_trash.move_to_trash(db, {item: files[name]}, now=T0 + timedelta(hours=hours))

    seen: list[int] = []
    before = None
    while page := library_trash.list_trash(db, days=30, limit=1, before=before):
        seen += [item.id for item in page]
        before = page[-1].id

    assert seen == [2, 1, 3]


def test_trash_removes_everything_and_restore_brings_it_all_back(library) -> None:
    db, files = library
    moved = library_trash.move_to_trash(db, {1: files["praia.jpg"]}, now=T0)
    assert moved == [1]

    assert _count(db, "SELECT COUNT(*) FROM media WHERE id = 1") == 0
    assert _count(db, "SELECT COUNT(*) FROM media_collections") == 0  # cascaded
    assert _count(db, "SELECT COUNT(*) FROM faces") == 0
    assert not files["praia.jpg"].exists()
    held = library_trash.trashed_file(db, 1)
    assert held.is_relative_to(library_trash.trash_root(db))
    assert held.read_bytes() == b"photo 1"
    assert _count(db, "SELECT COUNT(*) FROM deleted_media WHERE content_hash = 'hash-1'") == 1

    [item] = library_trash.list_trash(db, days=30)
    assert (item.id, item.name, item.has_file) == (1, "praia.jpg", True)
    assert item.purge_after == (T0 + timedelta(days=30)).isoformat()

    restored, skipped = library_trash.restore(db, [1])
    assert restored == [(1, "hash-1")] and skipped == 0
    assert files["praia.jpg"].read_bytes() == b"photo 1"
    with sqlite3.connect(db) as connection:
        row = connection.execute(
            "SELECT arquivo, embedding, descricao_ia FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE id = 1"
        ).fetchone()
        assert row == ("praia.jpg", b"\x01" * 16, "descrição 1")  # same id, same bytes
        assert connection.execute("SELECT collection_id FROM media_collections").fetchall() == [(1,)]
        assert connection.execute("SELECT meme_id, person_id FROM faces").fetchall() == [(1, 1)]
    assert _count(db, "SELECT COUNT(*) FROM deleted_media WHERE content_hash = 'hash-1'") == 0
    assert library_trash.list_trash(db, days=30) == []
    assert not (library_trash.trash_root(db) / "1").exists()


def test_a_deleted_album_does_not_block_the_photo_coming_back(library) -> None:
    db, files = library
    library_trash.move_to_trash(db, {1: files["praia.jpg"]}, now=T0)
    with sqlite3.connect(db) as connection:
        connection.execute("DELETE FROM collections WHERE id = 1")
    restored, skipped = library_trash.restore(db, [1])
    assert restored == [(1, "hash-1")] and skipped == 1  # the membership had nowhere to go
    assert _count(db, "SELECT COUNT(*) FROM faces") == 1


def test_restore_refuses_to_overwrite_a_new_file_in_the_same_place(library) -> None:
    db, files = library
    library_trash.move_to_trash(db, {2: files["bolo.jpg"]}, now=T0)
    files["bolo.jpg"].write_bytes(b"a different photo")
    with pytest.raises(TrashRestoreConflict):
        library_trash.restore(db, [2])
    assert files["bolo.jpg"].read_bytes() == b"a different photo"
    assert library_trash.trashed_file(db, 2).read_bytes() == b"photo 2"
    assert _count(db, "SELECT COUNT(*) FROM media WHERE id = 2") == 0


def test_an_item_whose_file_was_already_gone_can_still_be_trashed(library) -> None:
    db, _ = library
    assert library_trash.move_to_trash(db, {3: None}, now=T0) == [3]
    [item] = library_trash.list_trash(db, days=30)
    assert item.has_file is False
    with pytest.raises(TrashItemNotFound):
        library_trash.trashed_file(db, 3)
    assert library_trash.restore(db, [3])[0] == [(3, "hash-3")]
    assert _count(db, "SELECT COUNT(*) FROM media WHERE id = 3") == 1


def test_a_failed_move_leaves_the_catalogue_untouched(library, monkeypatch) -> None:
    db, files = library

    def broken_move(source: Path, target: Path, staged: Path | None = None) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(library_trash, "_move", broken_move)
    with pytest.raises(OSError):
        library_trash.move_to_trash(db, {1: files["praia.jpg"]}, now=T0)
    assert _count(db, "SELECT COUNT(*) FROM media WHERE id = 1") == 1
    assert _count(db, "SELECT COUNT(*) FROM media_collections") == 1
    assert library_trash.list_trash(db, days=30) == []
    assert files["praia.jpg"].exists()


def _across_filesystems(monkeypatch, steps: list[str] | None = None) -> None:
    """The library and its trash on two mounts; ``steps`` records the order on disk."""
    real_replace, real_fsync, real_unlink = os.replace, os.fsync, Path.unlink

    def replace(source, target):
        if Path(source).parent != Path(target).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_replace(source, target)

    def rename(source, target, **_kwargs):
        replace(source, target)

    def fsync(descriptor):
        real_fsync(descriptor)
        if steps is not None:
            steps.append("synced " + Path(f"/proc/self/fd/{descriptor}").readlink().suffix)

    def unlink(self, missing_ok=False):
        if steps is not None and self.exists():
            steps.append(f"removed {self.suffix}")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "rename", rename)
    monkeypatch.setattr(os, "link", rename)  # refused across them, as a rename is
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(Path, "unlink", unlink)


def test_a_photo_changes_disk_only_after_its_copy_is_safe(library, monkeypatch) -> None:
    db, files = library
    photo = files["praia.jpg"]
    data = photo.read_bytes()
    steps: list[str] = []
    _across_filesystems(monkeypatch, steps)

    # The copy, then the folders that name it, and only then the original goes.
    safe = ["synced .part", "synced ", "synced ", "removed .jpg"]
    library_trash.move_to_trash(db, {1: photo}, now=T0)
    assert steps == safe
    assert library_trash.trashed_file(db, 1).read_bytes() == data and not photo.exists()
    steps.clear()
    library_trash.restore(db, [1])
    assert steps == safe
    assert photo.read_bytes() == data


def test_a_disk_that_fills_up_while_trashing_keeps_the_photo(library, monkeypatch) -> None:
    db, files = library
    photo = files["praia.jpg"]
    data = photo.read_bytes()
    _across_filesystems(monkeypatch)

    def disk_full(_source, target, **_kwargs):
        Path(target).write_bytes(data[:3])
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(library_trash.shutil, "copy2", disk_full)
    with pytest.raises(OSError):
        library_trash.move_to_trash(db, {1: photo}, now=T0)
    assert photo.read_bytes() == data
    assert _count(db, "SELECT COUNT(*) FROM media WHERE id = 1") == 1
    assert [path for path in library_trash.trash_root(db).rglob("*") if path.is_file()] == []


def test_purge_waits_for_retention_then_deletes_the_original(library) -> None:
    db, files = library
    library_trash.move_to_trash(db, {1: files["praia.jpg"], 2: files["bolo.jpg"]}, now=T0)
    held = library_trash.trashed_file(db, 1)
    assert library_trash.purge_expired(db, 30, now=T0 + timedelta(days=29)) == 0
    assert held.exists()
    assert library_trash.purge_expired(db, 30, now=T0 + timedelta(days=31)) == 2
    assert not held.exists()
    assert library_trash.list_trash(db, days=30) == []
    with pytest.raises(TrashItemNotFound):
        library_trash.restore(db, [1])


def test_unknown_ids_are_ignored_on_trash_and_refused_on_restore(library) -> None:
    db, _ = library
    assert library_trash.move_to_trash(db, {99: None}, now=T0) == []
    with pytest.raises(TrashItemNotFound):
        library_trash.restore(db, [99])


def test_an_item_trashed_before_the_vectors_moved_comes_back_with_them(library) -> None:
    """Older trash entries hold the vectors inside the item's own row."""
    import json

    db, files = library
    library_trash.move_to_trash(db, {2: files["bolo.jpg"]}, now=T0)
    with sqlite3.connect(db) as connection:
        captured = json.loads(connection.execute(
            "SELECT snapshot FROM library_trash WHERE meme_id = 2"
        ).fetchone()[0])
        [vectors] = [entry["row"] for entry in captured if entry["table"] == "media_vectors"]
        legacy = [entry for entry in captured if entry["table"] != "media_vectors"]
        legacy[0]["row"].update(
            {name: vectors[name] for name in ("embedding", "desc_embedding", "audio_embedding")}
        )
        connection.execute(
            "UPDATE library_trash SET snapshot = ? WHERE meme_id = 2", (json.dumps(legacy),)
        )

    restored, skipped = library_trash.restore(db, [2])
    assert restored == [(2, "hash-2")] and skipped == 0
    with sqlite3.connect(db) as connection:
        assert connection.execute(
            "SELECT embedding, desc_embedding FROM media_vectors WHERE media_id = 2"
        ).fetchone() == (b"\x02" * 16, None)


def _stop_after_the_move(action) -> None:
    move = library_trash._move
    pid = os.fork()
    if pid == 0:  # a real process that ends mid-way, its transaction never committed
        def then_die(source: Path, target: Path, staged: Path | None = None) -> None:
            move(source, target, staged)
            os._exit(0)

        library_trash._move = then_die
        action()
        os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0


def test_a_stop_while_trashing_leaves_the_photo_in_the_library(library) -> None:
    db, files = library
    photo = files["praia.jpg"]
    _stop_after_the_move(lambda: library_trash.move_to_trash(db, {1: photo}, now=T0))
    assert not photo.exists()

    assert library_trash.settle_interrupted_moves(db) == 1

    assert photo.read_bytes() == b"photo 1"
    assert _count(db, "SELECT COUNT(*) FROM media WHERE id = 1") == 1
    assert library_trash.move_to_trash(db, {1: photo}, now=T0) == [1]


def test_a_stop_while_restoring_still_brings_the_photo_back(library) -> None:
    db, files = library
    photo = files["praia.jpg"]
    library_trash.move_to_trash(db, {1: photo, 2: files["bolo.jpg"]}, now=T0)
    _stop_after_the_move(lambda: library_trash.restore(db, [1]))
    assert _count(db, "SELECT COUNT(*) FROM media WHERE id = 1") == 0

    assert library_trash.settle_interrupted_moves(db) == 1

    assert photo.read_bytes() == b"photo 1"
    assert _count(db, "SELECT COUNT(*) FROM media WHERE id = 1") == 1
    assert _count(db, "SELECT COUNT(*) FROM media_collections") == 1  # its album too
    assert [item.id for item in library_trash.list_trash(db, days=30)] == [2]


def test_nothing_is_settled_when_nothing_was_interrupted(library) -> None:
    db, files = library
    library_trash.move_to_trash(db, {1: files["praia.jpg"]}, now=T0)
    files["praia.jpg"].write_bytes(b"photo 9")  # a new file in the old place

    assert library_trash.settle_interrupted_moves(db) == 0
    assert [item.id for item in library_trash.list_trash(db, days=30)] == [1]


def test_the_preview_of_a_purged_photo_goes_with_it(library) -> None:
    db, files = library
    library_trash.move_to_trash(db, {1: files["praia.jpg"], 2: files["bolo.jpg"]}, now=T0)
    folder = library_trash.trash_root(db) / "1"
    (folder / library_trash.PREVIEW_NAME).write_bytes(b"preview")
    # One left by an older version, whose photo is long gone.
    old = library_trash.trash_root(db) / "77"
    old.mkdir()
    (old / library_trash.PREVIEW_NAME).write_bytes(b"preview")

    library_trash.purge_expired(db, 30, now=T0 + timedelta(days=31))
    library_trash.settle_interrupted_moves(db)

    assert list(library_trash.trash_root(db).iterdir()) == []


def _two_filesystems(monkeypatch, apart: Path) -> None:
    """``apart`` is on another filesystem than the rest: no link or rename crosses."""
    real_link, real_replace = os.link, os.replace

    def crossing(real):
        def call(source, target):
            if Path(source).is_relative_to(apart) != Path(target).is_relative_to(apart):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            real(source, target)
        return call

    monkeypatch.setattr(os, "link", crossing(real_link))
    monkeypatch.setattr(os, "replace", crossing(real_replace))


def test_copying_to_the_trash_does_not_hold_the_library(library, monkeypatch) -> None:
    """Between disks a video takes many seconds to copy; the account goes on writing meanwhile."""
    db, files = library
    photo = files["praia.jpg"]
    content = photo.read_bytes()
    _two_filesystems(monkeypatch, photo.parent)
    real_copy, written = library_trash.shutil.copy2, []

    def copy_while_someone_writes(source, target):
        with sqlite3.connect(db, timeout=0) as other:  # refused at once if the library is held
            other.execute("INSERT INTO collections (name, created_at) VALUES (?, '')", (f"album {len(written)}",))
        written.append(Path(source).name)
        return real_copy(source, target)

    monkeypatch.setattr(library_trash.shutil, "copy2", copy_while_someone_writes)

    library_trash.move_to_trash(db, {1: photo}, now=T0)
    assert not photo.exists()
    library_trash.restore(db, [1])

    assert photo.read_bytes() == content
    assert written == ["praia.jpg", "praia.jpg"]
    assert not list(db.parent.rglob("*.part"))


def test_a_file_changed_after_its_copy_is_copied_again(library, monkeypatch) -> None:
    db, files = library
    photo = files["praia.jpg"]
    _two_filesystems(monkeypatch, photo.parent)
    stage = library_trash._stage

    def edited_meanwhile(source, target):
        staged = stage(source, target)
        source.write_bytes(b"edited while it was being copied")
        return staged

    monkeypatch.setattr(library_trash, "_stage", edited_meanwhile)
    library_trash.move_to_trash(db, {1: photo}, now=T0)

    held = library_trash.trash_root(db) / "1" / "praia.jpg"
    assert held.read_bytes() == b"edited while it was being copied"
    assert not list(db.parent.rglob("*.part"))
