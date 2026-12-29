"""The change numbers a catalogue keeps, and what following them gives a reader.

A small change (one upload, one rename, one AI result, one item to the trash)
must cost a reader the items it changed, not the library: the engine's
catalogue and the vector sidecars are brought up to date in place.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pytest

from core.catalog import catalog_changes, media_vectors
from core.catalog.indexer_db import init_db
from core.search import vector_sidecar
from core.search.search_engine import IrisEngine

WIDTH = 8


def _vector(value: float) -> bytes:
    return np.full(WIDTH, value, dtype=np.float32).tobytes()


def _catalogue(tmp_path: Path, rows: int = 6) -> Path:
    db = tmp_path / "iris.db"
    conn = init_db(db)
    for index in range(rows):
        conn.execute(
            "INSERT INTO media (arquivo, descricao_ia, file_size) VALUES (?, 'Visual: a red bicycle', ?)",
            (f"IMG_{index:04}.jpg", 1000 + index),
        )
        media_vectors.store(
            conn, index + 1, {"embedding": _vector(index + 1), "desc_embedding": _vector(index + 1)}
        )
    conn.commit()
    conn.close()
    return db


def _engine(tmp_path: Path, db: Path) -> IrisEngine:
    return IrisEngine(db_path=db, media_root=tmp_path / "media", weights_path=tmp_path / "w.json", load_model=False)


def _state(engine: IrisEngine) -> dict:
    """What a reader serves, to compare a followed catalogue with one read anew."""
    records = engine.records
    return {
        "ids": [int(i) for i in records.columns.db_id],
        "names": [str(n) for n in records.columns.arquivo],
        "sizes": [int(s) for s in records.columns.file_size],
        "image": [r.embedding.tolist() if len(r.embedding) else None for r in records],
        "desc": [None if r.desc_embedding is None else r.desc_embedding.tolist() for r in records],
        "audio": [None if a is None else a.tolist() for a in records.columns.audio_embedding],
        "audio_index": list(engine.audio_record_indices),
        "scores": engine._full_scores("image", np.ones((1, WIDTH), dtype=np.float32)).tolist(),
    }


def test_every_change_stamps_its_item_and_nothing_grows(tmp_path):
    db = _catalogue(tmp_path, rows=3)
    conn = sqlite3.connect(db)
    start = catalog_changes.current(conn)

    for _ in range(50):
        conn.execute("UPDATE media SET tags = tags || 'x' WHERE id = 2")
    conn.execute("INSERT INTO media (arquivo) VALUES ('new.jpg')")
    media_vectors.store(conn, 3, {"embedding": _vector(9)})
    conn.execute("DELETE FROM media WHERE id = 1")
    conn.commit()

    changes = catalog_changes.since(conn, start)
    assert changes.changed == [2, 3, 4] and changes.removed == [1]
    # One number per item, overwritten: fifty edits of one item leave one row.
    assert conn.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM catalog_removed").fetchone()[0] == 1
    assert catalog_changes.since(conn, changes.seq).changed == []


def test_an_item_back_from_the_trash_is_a_change_not_a_removal(tmp_path):
    db = _catalogue(tmp_path, rows=2)
    conn = sqlite3.connect(db)
    start = catalog_changes.current(conn)
    conn.execute("DELETE FROM media WHERE id = 1")
    conn.execute("INSERT INTO media (id, arquivo) VALUES (1, 'IMG_0000.jpg')")
    conn.commit()

    changes = catalog_changes.since(conn, start)
    assert changes.changed == [1] and changes.removed == []


def test_a_reader_cannot_follow_a_counter_that_went_back(tmp_path):
    """A restored backup brings an older counter back; later changes would reach
    again numbers the reader saw, with other data."""
    db = _catalogue(tmp_path, rows=2)
    conn = sqlite3.connect(db)
    now = catalog_changes.current(conn)
    assert catalog_changes.can_follow(conn, now)
    assert not catalog_changes.can_follow(conn, now + 5)
    assert catalog_changes.since(conn, now + 5) is None
    assert not catalog_changes.can_follow(conn, now - catalog_changes.WINDOW - 1)


def test_a_mark_is_only_found_in_the_catalogue_it_was_written_to(tmp_path):
    db = _catalogue(tmp_path, rows=2)
    conn = sqlite3.connect(db)
    seq = catalog_changes.current(conn)
    token = catalog_changes.set_mark(conn, "reader", seq)
    assert catalog_changes.has_mark(conn, "reader", seq, token)
    assert not catalog_changes.has_mark(conn, "reader", seq, token + 1)
    # A backup taken before the mark does not have it.
    conn.execute("DELETE FROM catalog_marks")
    assert not catalog_changes.has_mark(conn, "reader", seq, token)


# -- the vector sidecars ----------------------------------------------------------


def _inode(db: Path) -> int:
    return vector_sidecar.sidecar_path(db, "embedding").stat().st_ino


def test_the_sidecars_follow_changes_in_place(tmp_path, monkeypatch):
    db = _catalogue(tmp_path)
    assert vector_sidecar.refresh(db)
    inode = _inode(db)
    builds: list[Path] = []
    original = vector_sidecar.build
    monkeypatch.setattr(vector_sidecar, "build", lambda conn, path: builds.append(path) or original(conn, path))

    conn = sqlite3.connect(db)
    media_vectors.store(conn, 2, {"embedding": _vector(20)})  # written over
    conn.execute("DELETE FROM media WHERE id = 3")  # flagged dead
    conn.execute("INSERT INTO media (arquivo) VALUES ('IMG_0100.jpg')")
    media_vectors.store(conn, 7, {"embedding": _vector(70)})  # appended
    conn.execute("INSERT INTO media (arquivo) VALUES ('IMG_0101.jpg')")  # no vector yet
    conn.commit()
    assert vector_sidecar.refresh(db, conn)

    assert builds == [] and _inode(db) == inode
    mapped = vector_sidecar.open_set(conn, db)
    image = mapped.columns["embedding"]
    assert mapped.ids.tolist() == [1, 2, 3, 4, 5, 6, 7]
    assert image.vectors[:, 0].tolist() == [1, 20, 0, 4, 5, 6, 70]
    assert image.valid.tolist() == [True, True, False, True, True, True, True]
    assert mapped.seq == catalog_changes.current(conn)


def test_sidecars_a_restored_backup_does_not_know_are_written_whole(tmp_path):
    db = _catalogue(tmp_path)
    assert vector_sidecar.refresh(db)
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM catalog_marks")  # what a backup older than the files lacks
    conn.commit()
    inode = _inode(db)
    assert vector_sidecar.open_set(conn, db) is None

    assert vector_sidecar.refresh(db, conn)
    assert _inode(db) != inode
    assert vector_sidecar.open_set(conn, db) is not None


def test_a_column_written_without_vectors_takes_the_width_of_its_first_one(tmp_path):
    db = tmp_path / "iris.db"
    conn = init_db(db)
    conn.execute("INSERT INTO media (arquivo) VALUES ('IMG_0000.jpg')")
    media_vectors.store(conn, 1, {"embedding": _vector(1)})
    conn.commit()
    assert vector_sidecar.refresh(db, conn)
    assert vector_sidecar.open_set(conn, db).columns["desc_embedding"].width == 1

    media_vectors.store(conn, 1, {"desc_embedding": _vector(3)})
    conn.commit()
    assert vector_sidecar.refresh(db, conn)
    desc = vector_sidecar.open_set(conn, db).columns["desc_embedding"]
    assert desc.width == WIDTH and desc.valid.tolist() == [True]


def test_running_out_of_room_writes_the_sidecars_whole_with_room_again(tmp_path, monkeypatch):
    monkeypatch.setattr(vector_sidecar, "_MIN_CAPACITY", 8)
    db = _catalogue(tmp_path, rows=4)
    assert vector_sidecar.refresh(db)
    inode = _inode(db)
    conn = sqlite3.connect(db)
    for index in range(10):
        conn.execute("INSERT INTO media (arquivo) VALUES (?)", (f"new-{index}.jpg",))
        media_vectors.store(conn, 5 + index, {"embedding": _vector(100 + index)})
    conn.commit()
    assert vector_sidecar.refresh(db, conn)
    assert _inode(db) != inode
    mapped = vector_sidecar.open_set(conn, db)
    assert len(mapped) == 14
    assert vector_sidecar._read_header(vector_sidecar.sidecar_path(db, "embedding"))["capacity"] >= 14 * 1.5


# -- the engine ---------------------------------------------------------------------


def test_a_followed_catalogue_serves_what_a_fresh_read_does(tmp_path):
    db = _catalogue(tmp_path)
    engine = _engine(tmp_path, db)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE media SET arquivo = 'renamed.jpg', file_size = 5 WHERE id = 2")
    conn.execute("DELETE FROM media WHERE id = 4")
    conn.execute("INSERT INTO media (arquivo) VALUES ('upload-without-vectors.jpg')")
    conn.execute("INSERT INTO media (arquivo) VALUES ('upload.jpg')")
    media_vectors.store(conn, 8, {"embedding": _vector(80), "audio_embedding": _vector(0.5)})
    media_vectors.store(conn, 3, {"embedding": _vector(30)})
    media_vectors.clear(conn, 5, ("desc_embedding",))
    conn.commit()

    assert engine.catch_up()

    assert _state(engine) == _state(_engine(tmp_path, db))
    assert not engine.catch_up()  # nothing left to apply

    # An item back from the trash takes its place again, in id order.
    conn.execute("INSERT INTO media (id, arquivo) VALUES (4, 'IMG_0003.jpg')")
    media_vectors.store(conn, 4, {"embedding": _vector(40)})
    conn.commit()
    assert engine.catch_up()
    assert _state(engine) == _state(_engine(tmp_path, db))


def test_following_a_change_reads_only_the_items_it_touched(tmp_path):
    db = _catalogue(tmp_path, rows=40)
    engine = _engine(tmp_path, db)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE media SET arquivo = 'renamed.jpg' WHERE id = 7")
    conn.commit()
    seen: list[str] = []
    engine.db.get_connection().set_trace_callback(seen.append)

    assert engine.catch_up()

    scans = [sql for sql in seen if "FROM media" in sql and "WHERE" not in sql]
    assert scans == [], scans
    assert str(engine.records.columns.arquivo[6]) == "renamed.jpg"


def test_an_upload_waiting_for_its_vectors_keeps_the_sidecars_mapped(tmp_path):
    """It used to make every reload read all the vectors into memory."""
    db = _catalogue(tmp_path)
    engine = _engine(tmp_path, db)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO media (arquivo) VALUES ('upload.jpg')")
    conn.commit()

    assert engine.catch_up()
    image = engine.image_matrix
    assert isinstance(image.base, np.memmap) and len(image.extra) == 0
    assert image.present.tolist() == [True] * 6 + [False]


def test_a_large_share_of_changes_reads_the_catalogue_again(tmp_path, monkeypatch):
    from core.search import search_engine

    monkeypatch.setattr(search_engine, "_FOLLOW_MIN", 2)
    db = _catalogue(tmp_path, rows=8)
    engine = _engine(tmp_path, db)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE media SET tags = 'all'")
    conn.commit()
    loads: list[bool] = []
    original = IrisEngine._load_records
    monkeypatch.setattr(IrisEngine, "_load_records", lambda self, *a, **k: loads.append(True) or original(self, *a, **k))

    assert engine.catch_up()
    assert loads == [True]
    assert _state(engine) == _state(_engine(tmp_path, db))


def test_the_registry_applies_changes_to_the_backend_it_has(tmp_path):
    """A sync batch or an AI result used to build a new backend: the whole library read again."""
    from core.search.backend_registry import BackendRegistry

    db = _catalogue(tmp_path)
    engine = _engine(tmp_path, db)
    backend = type("Backend", (), {"engine": engine})()
    registry = BackendRegistry(tmp_path / "users.db", load_model=False)
    user = type("User", (), {"db_path": db, "model_name": engine.model_name, "media_root": tmp_path})()
    registry.get_user = lambda _user_id: user  # type: ignore[method-assign]
    registry._backends[1] = backend
    built: list[object] = []
    registry._build = lambda _user: built.append(True)  # type: ignore[method-assign]

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO media (arquivo) VALUES ('upload.jpg')")
    conn.commit()
    registry.catch_up(1)

    assert built == [] and registry._backends[1] is backend
    assert len(engine.records) == 7


@pytest.mark.parametrize("rows", [0, 3])
def test_an_empty_or_small_catalogue_can_be_followed(tmp_path, rows):
    db = tmp_path / "iris.db"
    conn = init_db(db)
    for index in range(rows):
        conn.execute("INSERT INTO media (arquivo) VALUES (?)", (f"{index}.jpg",))
    conn.commit()
    engine = _engine(tmp_path, db)
    conn.execute("INSERT INTO media (arquivo) VALUES ('new.jpg')")
    media_vectors.store(conn, rows + 1, {"embedding": _vector(1)})
    conn.commit()

    assert engine.catch_up()
    assert _state(engine) == _state(_engine(tmp_path, db))


def test_the_audio_index_follows_changes_without_reading_the_whole_column(tmp_path, monkeypatch):
    from core.search.vector_store import VectorStore

    db = _catalogue(tmp_path, rows=10)
    conn = sqlite3.connect(db)
    for media_id, value in ((2, 0.2), (5, 0.5), (9, 0.9)):
        media_vectors.store(conn, media_id, {"audio_embedding": _vector(value) + _vector(1 - value)})
    conn.commit()
    engine = _engine(tmp_path, db)
    builds: list[bool] = []
    original = VectorStore.build_audio_index
    monkeypatch.setattr(VectorStore, "build_audio_index", lambda self, records: builds.append(True) or original(self, records))

    conn.execute("DELETE FROM media WHERE id = 3")  # every later position moves
    conn.commit()
    assert engine.catch_up()
    media_vectors.store(conn, 7, {"audio_embedding": _vector(0.7) + _vector(0.3)})
    conn.execute("DELETE FROM media WHERE id = 5")  # one with audio leaves
    conn.commit()
    assert engine.catch_up()

    assert builds == []
    fresh = _engine(tmp_path, db)
    assert engine.audio_record_indices == fresh.audio_record_indices
    assert [int(engine.records.columns.db_id[p]) for p in engine.audio_record_indices] == [2, 7, 9]
    query = np.ones((1, 2 * WIDTH), dtype=np.float32) / np.sqrt(2 * WIDTH)
    assert engine.audio_index.search(query, 3)[0].tolist() == fresh.audio_index.search(query, 3)[0].tolist()


def _counted_slowly(conn: sqlite3.Connection) -> tuple[int, int]:
    items = conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]
    with_vector = conn.execute(
        "SELECT COUNT(*) FROM media_vectors WHERE COALESCE(length(embedding), 0) > 0"
    ).fetchone()[0]
    return items, with_vector


def test_item_and_vector_counts_follow_every_write(tmp_path):
    conn = sqlite3.connect(_catalogue(tmp_path, rows=4))
    assert catalog_changes.item_counts(conn) == (4, 4)

    conn.execute("INSERT INTO media (arquivo) VALUES ('IMG_0100.jpg')")  # no AI yet
    new = conn.execute("SELECT MAX(id) FROM media").fetchone()[0]
    assert catalog_changes.item_counts(conn) == (5, 4)
    media_vectors.store(conn, new, {"desc_embedding": _vector(9.0)})  # a description only
    assert catalog_changes.item_counts(conn) == (5, 4)
    media_vectors.store(conn, new, {"embedding": _vector(9.0)})
    assert catalog_changes.item_counts(conn) == (5, 5)
    conn.execute("UPDATE media_vectors SET embedding = NULL WHERE media_id = 1")
    conn.execute("UPDATE media_vectors SET embedding = x'' WHERE media_id = 2")
    assert catalog_changes.item_counts(conn) == (5, 3)
    conn.execute("DELETE FROM media WHERE id IN (2, 3)")  # their vectors go with them
    assert catalog_changes.item_counts(conn) == _counted_slowly(conn) == (3, 2)
    conn.commit()


def test_counts_start_from_a_catalogue_that_had_none(tmp_path):
    db = _catalogue(tmp_path, rows=3)
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM catalog_state WHERE key IN ('items', 'with_vector')")
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'count_%'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("UPDATE media_vectors SET embedding = NULL WHERE media_id = 3")
    conn.commit()
    assert catalog_changes.item_counts(conn) is None  # readers fall back to counting
    conn.close()

    conn = init_db(db)
    assert catalog_changes.item_counts(conn) == (3, 2)
    # Opening again keeps the counters: they are not counted anew.
    conn.execute("UPDATE catalog_state SET value = 42 WHERE key = 'items'")
    conn.commit()
    conn.close()
    assert catalog_changes.item_counts(init_db(db))[0] == 42


def test_two_connections_upgrading_a_library_at_once_both_open_it(tmp_path):
    from core.catalog import indexer_db

    path = tmp_path / "iris.db"
    indexer_db.init_db(path).close()
    with sqlite3.connect(path) as conn:
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
            conn.execute(f'DROP TRIGGER "{name}"')
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL AND tbl_name = 'media'"
        ).fetchall():
            conn.execute(f'DROP INDEX "{name}"')
        for column in ("thumb_hash", "file_ext", "changed_seq"):
            conn.execute(f"ALTER TABLE media DROP COLUMN {column}")

    class Slower(sqlite3.Connection):
        """The other connection finishes the upgrade just after this one looked at the columns."""

        def execute(self, sql, *args):
            rows = super().execute(sql, *args)
            if sql.startswith("PRAGMA table_") and "(media)" in sql and not self.in_transaction:
                seen = rows.fetchall()
                indexer_db.init_db(path).close()
                return iter(seen)
            return rows

    conn = sqlite3.connect(path, factory=Slower)
    indexer_db.migrate_schema(conn)
    conn.close()
    with sqlite3.connect(path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_xinfo(media)")}
    assert {"thumb_hash", "file_ext", "changed_seq"} <= columns
