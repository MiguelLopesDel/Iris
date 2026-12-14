"""An older catalogue keeps its items in ``memes``; opening it renames the table to ``media``."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from core.catalog import catalog_table
from core.catalog.indexer_db import init_db, needs_rebuild
from core.library import library_attach
from core.search.backend import create_backend

FIXTURE = Path(__file__).parent / "fixtures" / "catalog_before_media_rename.sql"


def _vector(value: float) -> bytes:
    return np.full(8, value, dtype=np.float32).tobytes()


def _older_catalogue(path: Path) -> Path:
    """A catalogue as the previous version left it: three items, one deleted, one album."""
    with sqlite3.connect(path) as conn:
        conn.executescript(FIXTURE.read_text())
        conn.executemany(
            "INSERT INTO catalog_state (key, value) VALUES (?, 0)",
            [("seq",), ("faces",), ("items",), ("with_vector",), ("origins",)],
        )
        for i in (1, 2, 3):
            conn.execute(
                "INSERT INTO memes (arquivo, caminho, relative_path, content_hash, file_size,"
                " file_mtime, texto_extraido) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"IMG_000{i}.jpg", f"/media/IMG_000{i}.jpg", f"IMG_000{i}.jpg", f"hash{i}",
                 1000 * i, 1700000000 + i, f"word{i}"),
            )
            conn.execute(
                "INSERT INTO media_vectors (media_id, embedding) VALUES (?, ?)", (i, _vector(i))
            )
        conn.execute("DELETE FROM memes WHERE id = 3")
        conn.execute("INSERT INTO collections (name, created_at) VALUES ('alice', '2026-01-01')")
        conn.execute("INSERT INTO media_collections (meme_id, collection_id) VALUES (1, 1), (2, 1)")
    return path


def _names(conn: sqlite3.Connection, kind: str) -> set[str]:
    return {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = ? AND sql IS NOT NULL", (kind,)
        )
    }


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_opening_an_older_catalogue_renames_its_table_and_keeps_every_item(tmp_path):
    db = _older_catalogue(tmp_path / "iris.db")

    init_db(db).close()

    with sqlite3.connect(db) as conn:
        assert not catalog_table.has_legacy_name(conn)
        assert conn.execute("SELECT id, arquivo, texto_extraido FROM media ORDER BY id").fetchall() == [
            (1, "IMG_0001.jpg", "word1"), (2, "IMG_0002.jpg", "word2"),
        ]
        assert conn.execute(
            "SELECT meme_id FROM media_collections WHERE collection_id = 1 ORDER BY meme_id"
        ).fetchall() == [(1,), (2,)]
        # The id of the deleted item is never handed out again.
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'media'").fetchone() == (3,)
        assert conn.execute("SELECT 1 FROM sqlite_sequence WHERE name = 'memes'").fetchone() is None
        leftovers = conn.execute(
            "SELECT type, name FROM sqlite_master WHERE instr(name, 'memes') > 0"
            " OR instr(sql, 'memes') > 0"
        ).fetchall()
        assert leftovers == []
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        renamed = (_names(conn, "index"), _names(conn, "trigger"))

    fresh = tmp_path / "fresh.db"
    init_db(fresh).close()
    with sqlite3.connect(fresh) as conn:
        # The same schema a new catalogue gets, nothing missing.
        assert renamed[0] >= _names(conn, "index")
        assert renamed[1] >= _names(conn, "trigger")


def test_the_renamed_table_still_follows_its_changes(tmp_path):
    db = _older_catalogue(tmp_path / "iris.db")
    init_db(db).close()

    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        before = conn.execute("SELECT value FROM catalog_state WHERE key = 'seq'").fetchone()[0]
        conn.execute("INSERT INTO media (arquivo, caminho) VALUES ('IMG_0009.jpg', '/media/IMG_0009.jpg')")
        new_id, stamped = conn.execute(
            "SELECT id, changed_seq FROM media WHERE arquivo = 'IMG_0009.jpg'"
        ).fetchone()
        assert new_id == 4
        assert stamped > before
        conn.execute("DELETE FROM media WHERE id = 1")
        assert conn.execute("SELECT 1 FROM media_vectors WHERE media_id = 1").fetchone() is None
        assert conn.execute(
            "SELECT 1 FROM media_collections WHERE meme_id = 1"
        ).fetchone() is None
        assert conn.execute("SELECT value FROM catalog_state WHERE key = 'items'").fetchone() == (2,)


def test_the_server_sees_the_rename_coming_and_the_library_opens(tmp_path):
    db = _older_catalogue(tmp_path / "iris.db")
    assert needs_rebuild(db)

    init_db(db).close()
    assert not needs_rebuild(db)
    init_db(db).close()

    backend = create_backend(db_path=str(db), media_root=str(tmp_path), load_model=False)
    assert sorted(r.arquivo for r in backend.get_all_records()) == [
        "IMG_0001.jpg", "IMG_0002.jpg",
    ]


def test_an_older_catalogue_is_read_as_it_is(tmp_path):
    db = _older_catalogue(tmp_path / "iris.db")
    before = _digest(db)

    with catalog_table.connect_read_only(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM media").fetchone() == (2,)
    with catalog_table.connect_read_only(db, options="mode=ro&immutable=1") as conn:
        assert conn.execute("SELECT arquivo FROM media WHERE id = 2").fetchone() == ("IMG_0002.jpg",)
    library_attach.catalog_models(db)

    assert _digest(db) == before
    with sqlite3.connect(db) as conn:
        assert catalog_table.has_legacy_name(conn)


def test_an_empty_table_under_the_new_name_gives_way_to_the_items(tmp_path):
    db = _older_catalogue(tmp_path / "iris.db")
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT)")

    init_db(db).close()

    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM media").fetchone() == (2,)


def test_items_under_both_names_are_left_alone(tmp_path):
    db = _older_catalogue(tmp_path / "iris.db")
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT)")
        conn.execute("INSERT INTO media (arquivo) VALUES ('IMG_0100.jpg')")

    with pytest.raises(RuntimeError, match="both"):
        init_db(db).close()

    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM memes").fetchone() == (2,)
        assert conn.execute("SELECT COUNT(*) FROM media").fetchone() == (1,)
