"""What opening a catalogue does, and what it leaves for later.

A server answers once its engine is built, so building one does only what a
request cannot do without: no file lookups for every item, no vectors read
from SQLite when the sidecars already hold them, and the model read in the
background while the catalogue loads.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import numpy as np
import pytest

from core import search_engine
from core.indexer_db import init_db
from core.search_engine import IrisEngine
from tests.catalog import insert_media, set_vectors_where

WIDTH = 8


def _catalogue(tmp_path: Path, rows: int = 6) -> Path:
    db = tmp_path / "iris.db"
    init_db(db).close()
    rng = np.random.default_rng(3)
    with sqlite3.connect(db) as conn:
        for index in range(rows):
            # Every other description is made from no text, so it must not count.
            text = f"Visual: a red bicycle number {index}" if index % 2 else ""
            insert_media(conn,
                "INSERT INTO memes (arquivo, caminho, embedding, desc_embedding, descricao_ia,"
                " file_size, file_mtime, library_id, audio_embedding) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"IMG_{index:04}.jpg",
                    str(tmp_path / "media" / f"IMG_{index:04}.jpg"),
                    rng.standard_normal(WIDTH).astype(np.float32).tobytes(),
                    rng.standard_normal(WIDTH).astype(np.float32).tobytes(),
                    text,
                    # Some empty values, read as -1, NaN and None like the row loop does.
                    None if index == 1 else 1000 + index,
                    None if index == 2 else 1.7e9 + index,
                    None if index % 3 else 1,
                    np.ones(2, dtype=np.float32).tobytes() if index == 4 else (b"" if index == 5 else None),
                ),
            )
    return db


def _engine(tmp_path: Path, db: Path, **kwargs) -> IrisEngine:
    kwargs.setdefault("load_model", False)
    return IrisEngine(db_path=db, media_root=tmp_path / "media", weights_path=tmp_path / "w.json", **kwargs)


def test_mapped_vectors_load_the_same_catalogue_as_vectors_read_from_sqlite(tmp_path, monkeypatch):
    db = _catalogue(tmp_path)
    mapped = _engine(tmp_path, db)
    assert isinstance(mapped.image_matrix, np.memmap) and isinstance(mapped.desc_matrix, np.memmap)

    monkeypatch.setattr(IrisEngine, "_mapped_column", lambda *_args: None)
    read = _engine(tmp_path, db)
    assert not isinstance(read.image_matrix, np.memmap)

    np.testing.assert_array_equal(np.asarray(mapped.image_matrix), read.image_matrix)
    np.testing.assert_array_equal(np.asarray(mapped.desc_matrix), read.desc_matrix)
    np.testing.assert_array_equal(mapped._image_present(), read._image_present())
    np.testing.assert_array_equal(mapped._desc_present, read._desc_present)
    assert list(mapped._desc_present) == [False, True] * 3
    # The block read of the mapped case gives the same columns as the row loop.
    for name in ("arquivo", "file_size", "file_mtime", "library_id", "db_id", "image_present"):
        np.testing.assert_array_equal(np.asarray(getattr(mapped.records.columns, name)), np.asarray(getattr(read.records.columns, name)))
    assert [None if a is None else a.tolist() for a in mapped.records.columns.audio_embedding] == [
        None if a is None else a.tolist() for a in read.records.columns.audio_embedding
    ]


def test_file_paths_are_found_when_asked_for_not_when_the_catalogue_opens(tmp_path, monkeypatch):
    db = _catalogue(tmp_path, rows=3)
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "IMG_0001.jpg").write_bytes(b"jpeg")
    looked_up: list[str] = []
    original = IrisEngine.resolve_media_path

    def counting(self, caminho, *args, **kwargs):
        looked_up.append(caminho)
        return original(self, caminho, *args, **kwargs)

    monkeypatch.setattr(IrisEngine, "resolve_media_path", counting)
    engine = _engine(tmp_path, db)
    assert looked_up == []

    record = engine.records[1]
    assert record.resolved_path == str(tmp_path / "media" / "IMG_0001.jpg")
    assert engine.records[1].resolved_path == record.resolved_path
    assert len(looked_up) == 1  # found once, then remembered


def test_the_catalogue_opens_while_the_model_is_still_being_read(tmp_path, monkeypatch):
    db = _catalogue(tmp_path, rows=2)
    release = threading.Event()
    encoder = object()

    def slow_load(_self):
        assert release.wait(5)
        return encoder

    monkeypatch.setattr(IrisEngine, "_load_model", slow_load)
    engine = _engine(tmp_path, db, load_model=True, device="cpu")
    assert len(engine.records) == 2
    assert not engine._model_ready.is_set()

    release.set()
    assert engine.model is encoder


def test_a_model_that_fails_to_load_leaves_a_server_without_search(tmp_path, monkeypatch):
    db = _catalogue(tmp_path, rows=1)

    def broken(_self):
        raise OSError("no weights")

    monkeypatch.setattr(IrisEngine, "_load_model", broken)
    engine = _engine(tmp_path, db, load_model=True, device="cpu")
    assert engine.model is None
    with pytest.raises(RuntimeError, match="not loaded"):
        engine.encode_text("bicycle", translate=False)


def test_the_device_is_chosen_only_when_something_needs_it(tmp_path, monkeypatch):
    db = _catalogue(tmp_path, rows=1)
    chosen: list[str] = []
    monkeypatch.setattr(search_engine.compute_device, "resolve", lambda _requested: chosen.append("cpu") or "cpu")
    engine = _engine(tmp_path, db)
    assert chosen == []
    assert engine.device == "cpu" and engine.device == "cpu"
    assert chosen == ["cpu"]


def _version(db: Path) -> int:
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT value FROM catalog_state WHERE key = 'vectors'").fetchone()[0]


def test_a_second_start_maps_the_sidecars_without_rebuilding_them(tmp_path, monkeypatch):
    from core import vector_sidecar

    db = _catalogue(tmp_path)
    _engine(tmp_path, db)
    builds: list[str] = []
    original = vector_sidecar.build
    monkeypatch.setattr(vector_sidecar, "build", lambda conn, path, column: builds.append(column) or original(conn, path, column))
    engine = _engine(tmp_path, db)
    assert builds == []
    assert isinstance(engine.image_matrix, np.memmap)


def test_a_vector_written_over_reaches_the_next_load(tmp_path):
    """A model switch or a remote AI job rewrites vectors of items that stay.

    Checked by row count and first and last id, the sidecar of the old
    vectors still looked current, and search kept using them.
    """
    db = _catalogue(tmp_path)
    before = _engine(tmp_path, db)
    assert isinstance(before.desc_matrix, np.memmap)
    fresh = np.full(WIDTH, 7, dtype=np.float32)
    with sqlite3.connect(db) as conn:
        set_vectors_where(conn, "id = 2", desc_embedding=fresh.tobytes())

    after = _engine(tmp_path, db)
    np.testing.assert_array_equal(np.asarray(after.desc_matrix[1]), fresh)


def test_only_a_change_of_vectors_changes_the_version(tmp_path):
    db = _catalogue(tmp_path, rows=1)
    start = _version(db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO memes (arquivo) VALUES ('IMG_0100.jpg')")
        conn.execute("UPDATE memes SET descricao_ia = 'Visual: a dog' WHERE id = 1")
    assert _version(db) == start
    with sqlite3.connect(db) as conn:
        set_vectors_where(conn, "arquivo = 'IMG_0100.jpg'", embedding=np.ones(WIDTH, dtype=np.float32).tobytes())
    assert _version(db) != start


def test_rows_still_without_vectors_are_read_from_sqlite(tmp_path):
    db = _catalogue(tmp_path, rows=3)
    _engine(tmp_path, db)
    with sqlite3.connect(db) as conn:
        insert_media(conn, "INSERT INTO memes (arquivo, embedding) VALUES ('IMG_0100.jpg', NULL)")
        vectors = [np.frombuffer(row[0], dtype=np.float32) for row in conn.execute("SELECT embedding FROM memes LEFT JOIN media_vectors ON media_id = memes.id WHERE embedding IS NOT NULL ORDER BY id")]

    engine = _engine(tmp_path, db)
    assert len(engine.records) == 4
    assert not isinstance(engine.image_matrix, np.memmap)
    for position, vector in enumerate(vectors):
        np.testing.assert_array_equal(engine.image_matrix[position], vector)
    assert list(engine._image_present()) == [True, True, True, False]


def test_paths_and_hashes_are_read_by_id_with_the_values_the_rows_hold(tmp_path):
    db = _catalogue(tmp_path, rows=3)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE memes SET content_hash = 'h2', perceptual_hash = 'p2', thumb_hash = 't2',"
            " relative_path = 'IMG_0001.jpg', storage_path = 'lib/IMG_0001.jpg' WHERE id = 2"
        )
    engine = _engine(tmp_path, db)
    second, first = engine.records[1], engine.records[0]
    assert (second.content_hash, second.perceptual_hash, second.thumb_hash) == ("h2", "p2", "t2")
    assert (second.relative_path, second.storage_path) == ("IMG_0001.jpg", "lib/IMG_0001.jpg")
    assert second.caminho == str(tmp_path / "media" / "IMG_0001.jpg")
    # Empty columns read as before: text as "", optional paths and the hash as None
    # (the API answers null for an item not hashed yet).
    assert (first.content_hash, first.perceptual_hash, first.audio_fingerprint) == (None, "", "")
    assert first.relative_path is None and first.storage_path is None


def _statements(engine: IrisEngine) -> list[str]:
    seen: list[str] = []
    engine.db.get_connection().set_trace_callback(seen.append)
    return seen


def test_a_loop_over_the_catalogue_reads_its_paths_in_blocks(tmp_path):
    from core import record_catalog

    db = _catalogue(tmp_path, rows=1)
    with sqlite3.connect(db) as conn:
        conn.executemany("INSERT INTO memes (arquivo, caminho) VALUES (?, ?)", [(f"{n}.jpg", f"{n}.jpg") for n in range(1199)])
    engine = _engine(tmp_path, db)
    seen = _statements(engine)
    names = [record.caminho for record in engine.records]
    assert len(names) == 1200
    reads = [sql for sql in seen if "storage_path" in sql]
    # The first item is read alone (nothing says yet that a loop started), then whole blocks.
    assert len(reads) == 1 + -(-1199 // record_catalog._READ_AHEAD)


def test_opening_one_item_reads_one_row(tmp_path):
    db = _catalogue(tmp_path, rows=6)
    engine = _engine(tmp_path, db)
    seen = _statements(engine)
    assert engine.records[4].caminho.endswith("IMG_0004.jpg")
    reads = [sql for sql in seen if "storage_path" in sql]
    assert len(reads) == 1 and reads[0].count(",") < 20  # one id asked for


def test_a_start_with_current_sidecars_reads_no_vector_from_sqlite(tmp_path, monkeypatch):
    """Which items have a vector the sidecars' flags say; only audio is read here."""
    from core import db_manager

    db = _catalogue(tmp_path)
    _engine(tmp_path, db)  # builds the sidecars
    seen: list[str] = []
    connect = db_manager.sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(seen.append)
        return conn

    monkeypatch.setattr(db_manager.sqlite3, "connect", traced)
    engine = _engine(tmp_path, db)
    assert isinstance(engine.image_matrix, np.memmap)
    reads = [sql for sql in seen if "media_vectors" in sql and sql.lstrip().upper().startswith("SELECT")]
    assert reads and all("audio_embedding IS NOT NULL" in sql for sql in reads)
    assert list(engine._image_present()) == [True] * 6
