"""An idle catalogue is rewritten in order, keeping every row, id and change number."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.catalog import catalog_layout
from core.catalog.indexer_db import init_db
from tests.catalog import insert_media_many

DAY = 86400.0
NOW = 1_800_000_000.0


def _catalogue(tmp_path: Path, items: int = 600) -> Path:
    """A catalogue whose media and faces pages were written interleaved, as months of uploads do."""
    db = tmp_path / "iris.db"
    init_db(db).close()
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body BLOB)")
        for start in range(0, items, 2):
            insert_media_many(conn,
                "INSERT INTO media (arquivo, caminho, embedding, texto_extraido) VALUES (?, ?, ?, ?)",
                [(f"IMG_{i:04d}.jpg", f"/media/IMG_{i:04d}.jpg", b"\0" * 16, f"word{i % 7} " * 200)
                 for i in range(start, start + 2)],
            )
            conn.executemany("INSERT INTO notes (body) VALUES (?)", [(os.urandom(1500),)] * 2)
        conn.execute("DELETE FROM notes WHERE id % 3 = 0")
    return db


def _out_of_order(db: Path, table: str) -> float:
    """Share of a table's leaf pages that do not follow the previous one in the file."""
    with sqlite3.connect(db) as conn:
        pages = [row[0] for row in conn.execute(
            "SELECT pageno FROM dbstat WHERE name = ? AND pagetype = 'leaf' ORDER BY path", (table,)
        )]
    jumps = sum(1 for a, b in zip(pages, pages[1:], strict=False) if b != a + 1)
    return jumps / max(len(pages) - 1, 1)


def _rows(db: Path) -> tuple[list, list, int]:
    with sqlite3.connect(db) as conn:
        media = conn.execute("SELECT id, changed_seq, arquivo, texto_extraido FROM media ORDER BY id").fetchall()
        notes = conn.execute("SELECT id, body FROM notes ORDER BY id").fetchall()
        seq = conn.execute("SELECT value FROM catalog_state WHERE key = 'seq'").fetchone()[0]
    return media, notes, seq


def test_a_scattered_catalogue_is_rewritten_in_order_and_keeps_every_row(tmp_path: Path) -> None:
    db = _catalogue(tmp_path)
    before = _rows(db)
    assert _out_of_order(db, "media") > 0.5

    outcome = catalog_layout.rewrite(db, now=NOW)

    assert outcome.rewritten, outcome.reason
    assert _rows(db) == before
    assert _out_of_order(db, "media") < 0.05
    assert outcome.bytes_after < outcome.bytes_before  # the deleted notes' pages are gone
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0


def test_a_rewrite_waits_for_the_interval_and_for_a_change(tmp_path: Path) -> None:
    db = _catalogue(tmp_path, items=40)
    assert catalog_layout.rewrite(db, now=NOW).rewritten
    # Nothing changed: never again, however long it waits.
    assert catalog_layout.rewrite(db, now=NOW + 100 * DAY).reason == "not due"
    with sqlite3.connect(db) as conn:
        insert_media_many(conn,
            "INSERT INTO media (arquivo, caminho, embedding) VALUES (?, ?, ?)",
            [("IMG_9999.jpg", "/media/IMG_9999.jpg", b"\0" * 16)],
        )
    assert catalog_layout.rewrite(db, now=NOW + 6 * DAY, every_days=7).reason == "not due"
    assert catalog_layout.rewrite(db, now=NOW + 7 * DAY, every_days=7).rewritten
    assert catalog_layout.rewrite(db, now=NOW + 99 * DAY, every_days=0).reason == "not due"


def test_a_database_that_is_not_a_catalogue_is_left_alone(tmp_path: Path) -> None:
    other = tmp_path / "users.db"
    with sqlite3.connect(other) as conn:
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    assert catalog_layout.rewrite(other, now=NOW).reason == "not due"
    with sqlite3.connect(other) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
    assert tables == {"users"}


def test_a_busy_catalogue_is_skipped_until_next_time(tmp_path: Path) -> None:
    db = _catalogue(tmp_path, items=40)
    writer = sqlite3.connect(db, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        outcome = catalog_layout.rewrite(db, now=NOW, busy_seconds=0.1)
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert not outcome.rewritten and outcome.reason.startswith("busy")
    assert catalog_layout.rewrite(db, now=NOW).rewritten


def test_a_disk_without_room_for_the_rewrite_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _catalogue(tmp_path, items=40)
    monkeypatch.setattr(catalog_layout.shutil, "disk_usage", lambda path: SimpleNamespace(free=1024))
    assert catalog_layout.rewrite(db, now=NOW).reason == "no room"


def test_readers_keep_reading_while_the_catalogue_is_rewritten(tmp_path: Path) -> None:
    db = _catalogue(tmp_path)
    expected = _rows(db)[0]
    errors: list[BaseException] = []
    stop = threading.Event()

    def read() -> None:
        try:
            with sqlite3.connect(db) as conn:
                while not stop.is_set():
                    got = conn.execute(
                        "SELECT id, changed_seq, arquivo, texto_extraido FROM media ORDER BY id"
                    ).fetchall()
                    assert got == expected
        except BaseException as exc:  # reported below
            errors.append(exc)

    reader = threading.Thread(target=read)
    reader.start()
    try:
        assert catalog_layout.rewrite(db, now=NOW).rewritten
    finally:
        stop.set()
        reader.join()
    assert errors == []


def test_the_server_rewrites_only_while_nobody_is_using_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from fastapi.testclient import TestClient

    import server

    users = [SimpleNamespace(db_path=tmp_path / f"{n}.db") for n in (1, 2)]
    monkeypatch.setattr(server, "list_users", lambda path: users)
    monkeypatch.setattr(server.instance_settings, "resolve_all",
                        lambda path: {"catalog_rewrite_every_days": SimpleNamespace(value=7)})
    monkeypatch.setattr(server.app.state, "backup_service", SimpleNamespace(running=False),
                        raising=False)
    rewritten: list[Path] = []

    def rewrite(db_path: Path, *, every_days: float) -> catalog_layout.Outcome:
        rewritten.append(db_path)
        # Someone opens Iris during the first rewrite: the second waits for next time.
        TestClient(server.app).get("/login")
        return catalog_layout.Outcome(db_path, True)

    monkeypatch.setattr(server.catalog_layout, "rewrite", rewrite)
    TestClient(server.app).get("/login")
    server._rewrite_idle_catalogues()
    assert rewritten == []  # just used

    monkeypatch.setattr(server, "_last_request", time.monotonic() - 16 * 60)
    TestClient(server.app).get("/healthz")  # a health probe is not a visitor
    server._rewrite_idle_catalogues()
    assert rewritten == [users[0].db_path]


def test_the_word_index_is_merged_before_the_rewrite(tmp_path: Path) -> None:
    from core.search import text_index

    db = _catalogue(tmp_path)
    with sqlite3.connect(db) as conn:
        text_index.ensure(conn)
        for start in range(1, 600, 25):  # followed a few items at a time
            text_index.reindex(conn, list(range(start, start + 25)))
        assert text_index.pieces(conn) > 1
        before = list(text_index.search(conn, ["word3"]))
    assert catalog_layout.rewrite(db, now=NOW).rewritten
    with sqlite3.connect(db) as conn:
        assert text_index.pieces(conn) == 1
        assert list(text_index.search(conn, ["word3"])) == before
