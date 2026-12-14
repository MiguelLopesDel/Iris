"""The albums by origin are kept in the catalogue and follow only what changed.

Reading every origin means a pass over a wide table that grows a little with
each sync; on a hard disk that pass took tens of seconds after each restart.
"""

from __future__ import annotations

import random
import sqlite3
from pathlib import Path

import pytest

from core.catalog.indexer_db import init_db
from core.features import smart_albums
from core.sync import sync_db
from tests.catalog import insert_media

FOLDERS = ["DCIM/Camera/", "DCIM/Screenshots/", "WhatsApp/Media/WhatsApp Images/", "Download/", "Music/"]
PATHS = ["", "/home/alice/phone/DCIM/Camera/IMG_0001.jpg", "/home/alice/Downloads/x.png", "/home/bob/notes"]


def _connect(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "catalog.db"
    init_db(db_path).close()
    conn = sqlite3.connect(db_path)
    sync_db.ensure_tables(conn)
    for number, folder in enumerate(FOLDERS):
        conn.execute(
            "INSERT INTO device_sources (device_id, source_id, name, relative_path, volume,"
            " media_kind, updated_at) VALUES ('phone', ?, '', ?, 'external_primary', 'image', 'x')",
            (f"s{number}", folder),
        )
    conn.commit()
    smart_albums._cache.clear()
    return conn


def _add(conn: sqlite3.Connection, number: int, source_path: str = "", source: int | None = None) -> int:
    media_id = insert_media(
        conn,
        "INSERT INTO media (arquivo, caminho, source_path, texto_extraido, descricao_ia, tags)"
        " VALUES (?, ?, ?, '', '', '')",
        (f"IMG_{number:04d}.jpg", f"/media/IMG_{number:04d}.jpg", source_path),
    )
    if source is not None:
        conn.execute(
            "INSERT INTO media_origins (media_id, device_id, source_id, created_at)"
            " VALUES (?, 'phone', ?, 'x')",
            (media_id, f"s{source}"),
        )
    return media_id


def _restart() -> None:
    smart_albums._cache.clear()


@pytest.fixture
def full_reads(monkeypatch):
    reads: list[int] = []
    original = smart_albums._read_source_album_ids
    monkeypatch.setattr(
        smart_albums, "_read_source_album_ids", lambda conn: reads.append(1) or original(conn)
    )
    return reads


def test_after_a_restart_the_albums_are_not_read_from_every_origin(tmp_path, full_reads):
    conn = _connect(tmp_path)
    for number in range(30):
        _add(conn, number, PATHS[number % len(PATHS)], number % len(FOLDERS))
    conn.commit()
    first = smart_albums.source_album_ids(conn)
    assert full_reads == [1] and first["camera"]

    _restart()
    assert smart_albums.source_album_ids(conn) == first
    new = _add(conn, 99, source=0)
    conn.commit()
    _restart()
    assert new in smart_albums.source_album_ids(conn)["camera"]
    assert full_reads == [1]


def test_a_sync_that_only_stamps_a_source_queues_nothing(tmp_path):
    conn = _connect(tmp_path)
    for number in range(10):
        _add(conn, number, source=0)
    smart_albums.source_album_ids(conn)
    conn.execute("UPDATE device_sources SET updated_at = 'y'")
    assert conn.execute("SELECT COUNT(*) FROM source_albums_queue").fetchone()[0] == 0
    conn.execute("UPDATE device_sources SET relative_path = 'Download/' WHERE source_id = 's0'")
    assert conn.execute("SELECT COUNT(*) FROM source_albums_queue").fetchone()[0] == 10


def test_kept_albums_match_a_full_read_after_any_change(tmp_path):
    conn = _connect(tmp_path)
    rng = random.Random(11)
    ids = [_add(conn, number, rng.choice(PATHS), rng.choice([None, *range(len(FOLDERS))]))
           for number in range(40)]
    smart_albums.source_album_ids(conn)
    for step in range(120):
        action = rng.randrange(6)
        if action == 0:
            ids.append(_add(conn, 100 + step, rng.choice(PATHS), rng.choice([None, 0, 1, 2, 3])))
        elif action == 1 and ids:
            conn.execute("DELETE FROM media WHERE id = ?", (ids.pop(rng.randrange(len(ids))),))
        elif action == 2 and ids:
            conn.execute("UPDATE media SET source_path = ? WHERE id = ?", (rng.choice(PATHS), rng.choice(ids)))
        elif action == 3 and ids:
            conn.execute(
                "INSERT OR IGNORE INTO media_origins (media_id, device_id, source_id, created_at)"
                " VALUES (?, 'phone', ?, 'x')",
                (rng.choice(ids), f"s{rng.randrange(len(FOLDERS))}"),
            )
        elif action == 4:
            conn.execute("DELETE FROM media_origins WHERE rowid IN"
                         " (SELECT rowid FROM media_origins ORDER BY random() LIMIT 1)")
        else:
            conn.execute(
                "UPDATE device_sources SET relative_path = ? WHERE source_id = ?",
                (rng.choice(FOLDERS), f"s{rng.randrange(len(FOLDERS))}"),
            )
        if step % 7 == 0:
            _restart()
            assert smart_albums.source_album_ids(conn) == smart_albums._read_source_album_ids(conn)
    conn.commit()
    _restart()
    assert smart_albums.source_album_ids(conn) == smart_albums._read_source_album_ids(conn)


def test_a_read_only_catalogue_still_has_its_albums(tmp_path):
    conn = _connect(tmp_path)
    _add(conn, 1, source=0)
    conn.commit()
    conn.close()
    readonly = sqlite3.connect(f"file:{tmp_path / 'catalog.db'}?mode=ro", uri=True)
    assert smart_albums.source_album_ids(readonly)["camera"] == frozenset({1})
