"""An album name is taken once: creating or renaming to it again is a 409, not a 500."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest

from core.catalog.db_manager import CollectionNameTaken, DatabaseManager
from core.catalog.indexer_db import init_db


def _post(app, path: str, **data) -> httpx.Response:
    async def go():
        # A server error is an answer here (500), as for a real client.
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(path, data=data)

    return asyncio.run(go())


@pytest.fixture
def db_path(tmp_path) -> Path:
    path = tmp_path / "catalog.db"
    init_db(path).close()
    return path


@pytest.fixture
def app(tmp_path, db_path):
    import server
    from core.search.backend import create_backend

    previous = getattr(server, "_backend", None)
    server._backend = create_backend(
        db_path=str(db_path), media_root=str(tmp_path / "media"), load_model=False
    )
    server._invalidate_view_caches()
    try:
        yield server.app
    finally:
        server._backend = previous
        server._invalidate_view_caches()


def _names(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        return [row[0] for row in conn.execute("SELECT name FROM collections ORDER BY name")]
    finally:
        conn.close()


def test_creating_an_album_with_a_taken_name_is_a_conflict(app, db_path):
    assert _post(app, "/api/collections", name="Trip").status_code == 200

    again = _post(app, "/api/collections", name=" Trip ")

    assert again.status_code == 409
    assert "Trip" in again.json()["detail"]
    assert _names(db_path) == ["Trip"]


def test_renaming_an_album_to_a_taken_name_is_a_conflict(app, db_path):
    _post(app, "/api/collections", name="Trip")
    other = _post(app, "/api/collections", name="Pets").json()["collection_id"]

    taken = _post(app, f"/api/collections/{other}/rename", name="Trip")

    assert taken.status_code == 409
    assert "Trip" in taken.json()["detail"]
    assert _names(db_path) == ["Pets", "Trip"]
    # Its own name is not taken by someone else.
    assert _post(app, f"/api/collections/{other}/rename", name="Pets").status_code == 200


def test_a_suggestion_still_reuses_the_album_of_that_name(app, db_path):
    album = _post(app, "/api/collections", name="Trip").json()["collection_id"]

    reused = _post(app, "/api/collections/from-suggestion", name="Trip", db_ids="1")

    assert reused.status_code == 200
    assert reused.json()["collection_id"] == album


@pytest.mark.parametrize("operation", ["create", "rename"])
def test_a_refused_name_leaves_the_catalogue_free_to_write(db_path, operation):
    """The refused statement had opened a transaction: kept open, every other writer waits."""
    db = DatabaseManager(db_path)
    db.create_collection("Trip")
    other = db.create_collection("Pets")

    with pytest.raises(CollectionNameTaken):
        if operation == "create":
            db.create_collection("Trip")
        else:
            db.rename_collection(other, "Trip")

    writer = sqlite3.connect(db_path, timeout=0)
    try:
        writer.execute("INSERT INTO collections (name, created_at) VALUES ('Food', 'x')")
        writer.commit()
    finally:
        writer.close()


def test_another_broken_constraint_is_not_a_taken_name(db_path):
    db = DatabaseManager(db_path)
    album = db.create_collection("Trip")
    conn = db.get_connection()
    conn.execute(
        "CREATE TRIGGER refuse_insert BEFORE INSERT ON collections"
        " BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )
    conn.execute(
        "CREATE TRIGGER refuse_rename BEFORE UPDATE ON collections"
        " BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )
    conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="refused"):
        db.create_collection("Pets")
    with pytest.raises(sqlite3.IntegrityError, match="refused"):
        db.rename_collection(album, "Pets")
    assert not conn.in_transaction


@pytest.mark.parametrize(("blank", "status"), [("", 422), ("   ", 400), ("\t\n", 400)])
def test_blank_album_name_is_rejected_on_create_and_rename(app, db_path, blank, status):
    assert _post(app, "/api/collections", name=blank).status_code == status
    assert _names(db_path) == []

    album = _post(app, "/api/collections", name="Trip").json()["collection_id"]
    assert _post(app, f"/api/collections/{album}/rename", name=blank).status_code == status
    assert _names(db_path) == ["Trip"]


def test_renaming_or_deleting_a_missing_album_is_not_found(app, db_path):
    assert _post(app, "/api/collections/999/rename", name="Trip").status_code == 404
    assert _post(app, "/api/collections/999/delete").status_code == 404

    album = _post(app, "/api/collections", name="Trip").json()["collection_id"]
    assert _post(app, f"/api/collections/{album}/delete").status_code == 200
    assert _post(app, f"/api/collections/{album}/delete").status_code == 404
    assert _post(app, f"/api/collections/{album}/rename", name="New").status_code == 404


def test_db_manager_rejects_blank_names_and_reports_missing_albums(db_path):
    db = DatabaseManager(db_path)
    with pytest.raises(ValueError):
        db.create_collection("   ")
    album = db.create_collection("Trip")
    with pytest.raises(ValueError):
        db.rename_collection(album, "  ")
    assert db.rename_collection(999, "Ghost") is False
    assert db.delete_collection(999) is False
    assert db.rename_collection(album, "Vacation") is True
    assert db.delete_collection(album) is True
    assert db.delete_collection(album) is False


def test_a_write_refused_by_a_busy_database_does_not_freeze_the_albums(db_path):
    """The thread's connection outlives the request: the next ones must work and see the present."""
    manager = DatabaseManager(db_path)
    album = manager.create_collection("Álbum Um")
    manager.get_connection().execute("PRAGMA busy_timeout=50")
    other = sqlite3.connect(db_path, isolation_level=None)
    try:
        other.execute("INSERT INTO media (arquivo) VALUES ('IMG_0001.jpg')")
        other.execute("BEGIN IMMEDIATE")
        for refused in (
            lambda: manager.add_records_to_collection([1], album),
            lambda: manager.remove_records_from_collection([1], album),
            lambda: manager.set_collection_cover(album, None),
            lambda: manager.delete_collection(album),
        ):
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                refused()
        other.execute("COMMIT")
        manager.list_collections()
        other.execute("INSERT INTO collections (name, created_at) VALUES ('Álbum Dois', '')")

        assert [row["name"] for row in manager.list_collections()] == ["Álbum Dois", "Álbum Um"]
        assert manager.add_records_to_collection([1], album) == 1
        assert {row["name"]: row["count"] for row in manager.list_collections()}["Álbum Um"] == 1
    finally:
        other.close()
        manager.close()
