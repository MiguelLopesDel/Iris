"""What opening a catalogue does, and what it leaves for later.

A server answers once its engine is built, so building one does only what a
request cannot do without: no file lookups for every item, no vectors read
from SQLite when the sidecars already hold them, and the model left for the
first search (core/model_host).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pytest

from core.catalog.indexer_db import init_db
from core.search import search_engine
from core.search.search_engine import IrisEngine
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
                "INSERT INTO media (arquivo, caminho, embedding, desc_embedding, descricao_ia,"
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


def _mapped(vectors) -> bool:
    """Whether every position's vector is a row of the sidecar map, in order."""
    return vectors is not None and isinstance(vectors.base, np.memmap) and vectors._identity


def _engine(tmp_path: Path, db: Path, **kwargs) -> IrisEngine:
    kwargs.setdefault("load_model", False)
    return IrisEngine(db_path=db, media_root=tmp_path / "media", weights_path=tmp_path / "w.json", **kwargs)


def test_mapped_vectors_load_the_same_catalogue_as_vectors_read_from_sqlite(tmp_path, monkeypatch):
    db = _catalogue(tmp_path)
    mapped = _engine(tmp_path, db)
    assert _mapped(mapped.image_matrix) and _mapped(mapped.desc_matrix)

    # Sidecars that cannot be opened (a folder the server may not write to):
    # every vector is read from the catalogue instead.
    from core.search import vector_sidecar

    monkeypatch.setattr(vector_sidecar, "open_set", lambda *_args: None)
    read = _engine(tmp_path, db)
    assert read.image_matrix.base is None and len(read.image_matrix.extra) == 6

    # The sidecars hold the catalogue's vectors in the type chosen for this machine
    # (vector_sidecar._vector_dtype): float32 as they are, or rounded to float16.
    np.testing.assert_array_equal(np.asarray(mapped.image_matrix), _as_stored(np.asarray(read.image_matrix), mapped))
    np.testing.assert_array_equal(np.asarray(mapped.desc_matrix), _as_stored(np.asarray(read.desc_matrix), mapped))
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


@pytest.fixture
def towers(monkeypatch):
    """The model host loading fake towers, counted, with no checkpoint on disk."""
    from core.ai import model_host

    loaded: list[str] = []

    def load(model_name, tower, device="cpu", half=False):
        loaded.append(tower)
        return object()

    monkeypatch.setattr(model_host, "load_tower", load)
    monkeypatch.setattr(model_host, "splits_into_towers", lambda _name: True)
    monkeypatch.setattr(model_host, "tower_bytes", lambda _name, _tower: None)
    monkeypatch.setattr(model_host, "_hosts", {})
    return loaded


def test_the_catalogue_opens_without_reading_the_model(tmp_path, towers):
    db = _catalogue(tmp_path, rows=2)
    engine = _engine(tmp_path, db, load_model=True, device="cpu")
    assert len(engine.records) == 2
    assert towers == []

    # A typed search needs only the text tower, a search by image only the image one.
    assert engine.tower("text") is engine.tower("text")
    assert towers == ["text"]
    engine.tower("image")
    assert towers == ["text", "image"]


def test_libraries_searched_with_one_model_share_it(tmp_path, towers):
    engines = []
    for name in ("a", "b"):
        folder = tmp_path / name
        folder.mkdir()
        engines.append(_engine(folder, _catalogue(folder, rows=1), load_model=True, device="cpu"))
    assert engines[0].model is engines[1].model
    assert towers == ["text"]


def test_a_model_that_fails_to_load_leaves_a_server_without_search(tmp_path, monkeypatch, towers):
    from core.ai import model_host

    db = _catalogue(tmp_path, rows=1)

    def broken(*_args, **_kwargs):
        raise OSError("no weights")

    monkeypatch.setattr(model_host, "load_tower", broken)
    engine = _engine(tmp_path, db, load_model=True, device="cpu")
    assert engine.model is None
    with pytest.raises(model_host.ModelUnavailable, match="Não foi possível carregar"):
        engine.encode_text("bicycle", translate=False)


def test_the_device_is_chosen_only_when_something_needs_it(tmp_path, monkeypatch):
    db = _catalogue(tmp_path, rows=1)
    chosen: list[str] = []
    monkeypatch.setattr(search_engine.compute_device, "resolve", lambda _requested: chosen.append("cpu") or "cpu")
    engine = _engine(tmp_path, db)
    assert chosen == []
    assert engine.device == "cpu" and engine.device == "cpu"
    assert chosen == ["cpu"]


def test_a_second_start_maps_the_sidecars_without_rebuilding_them(tmp_path, monkeypatch):
    from core.search import vector_sidecar

    db = _catalogue(tmp_path)
    _engine(tmp_path, db)
    builds: list[Path] = []
    original = vector_sidecar.build
    monkeypatch.setattr(vector_sidecar, "build", lambda conn, path: builds.append(path) or original(conn, path))
    engine = _engine(tmp_path, db)
    assert builds == []
    assert _mapped(engine.image_matrix)


def test_a_vector_written_over_reaches_the_next_load(tmp_path):
    """A model switch or a remote AI job rewrites vectors of items that stay.

    Checked by row count and first and last id, the sidecar of the old
    vectors still looked current, and search kept using them.
    """
    db = _catalogue(tmp_path)
    before = _engine(tmp_path, db)
    assert _mapped(before.desc_matrix)
    fresh = np.full(WIDTH, 7, dtype=np.float32)
    with sqlite3.connect(db) as conn:
        set_vectors_where(conn, "id = 2", desc_embedding=fresh.tobytes())

    after = _engine(tmp_path, db)
    np.testing.assert_array_equal(np.asarray(after.desc_matrix[1]), fresh)


def test_rows_still_without_vectors_leave_the_sidecars_in_use(tmp_path):
    """An upload waiting for its vectors used to switch the whole catalogue to
    vectors read into memory: about 6 GB for a million items, at every reload."""
    db = _catalogue(tmp_path, rows=3)
    _engine(tmp_path, db)
    with sqlite3.connect(db) as conn:
        insert_media(conn, "INSERT INTO media (arquivo, embedding) VALUES ('IMG_0100.jpg', NULL)")
        vectors = [np.frombuffer(row[0], dtype=np.float32) for row in conn.execute("SELECT embedding FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE embedding IS NOT NULL ORDER BY id")]

    engine = _engine(tmp_path, db)
    assert len(engine.records) == 4
    assert isinstance(engine.image_matrix.base, np.memmap)
    assert len(engine.image_matrix.extra) == 0
    for position, vector in enumerate(vectors):
        np.testing.assert_array_equal(engine.image_matrix[position], _as_stored(vector, engine))
    assert list(engine._image_present()) == [True, True, True, False]


def _as_stored(vectors: np.ndarray, engine) -> np.ndarray:
    """Vectors as the engine's sidecars give them back: in the files' type, read as float32."""
    stored = getattr(engine.image_matrix, "base", None)
    dtype = stored.dtype if stored is not None else np.float32
    return np.asarray(vectors, dtype=dtype).astype(np.float32)


def test_paths_and_hashes_are_read_by_id_with_the_values_the_rows_hold(tmp_path):
    db = _catalogue(tmp_path, rows=3)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE media SET content_hash = 'h2', perceptual_hash = 'p2', thumb_hash = 't2',"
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
    from core.catalog import record_catalog

    db = _catalogue(tmp_path, rows=1)
    with sqlite3.connect(db) as conn:
        conn.executemany("INSERT INTO media (arquivo, caminho) VALUES (?, ?)", [(f"{n}.jpg", f"{n}.jpg") for n in range(1199)])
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
    from core.catalog import db_manager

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
    assert _mapped(engine.image_matrix)
    reads = [sql for sql in seen if "media_vectors" in sql and sql.lstrip().upper().startswith("SELECT")]
    assert reads and all("audio_embedding IS NOT NULL" in sql for sql in reads)
    assert list(engine._image_present()) == [True] * 6


def test_reopening_reads_no_vector_to_learn_a_width_the_files_hold(tmp_path, monkeypatch):
    """A column with no vector at all is written that way in its sidecar: reopening must trust it.

    Asking the whole column for its width is a scan of every vector (a few KB
    each, stored in the table's own pages): on a cold hard disk it was most of
    the time an open took.
    """
    from core.search import vector_sidecar

    db = _catalogue(tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE media_vectors SET desc_embedding = NULL")
    first = _engine(tmp_path, db)
    assert first.desc_matrix is None or not first._desc_present.any()

    asked: list[object] = []
    original = vector_sidecar.dominant_width

    def counting(conn, column, ids=None):
        asked.append(None if ids is None else len(ids))
        return original(conn, column) if ids is None else original(conn, column, ids)

    monkeypatch.setattr(vector_sidecar, "dominant_width", counting)
    again = _engine(tmp_path, db)
    assert None not in asked, asked
    np.testing.assert_array_equal(np.asarray(again.image_matrix), np.asarray(first.image_matrix))
    assert again.desc_matrix is None or not again._desc_present.any()
