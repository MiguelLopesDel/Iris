"""Opening a record by database id survives catalogue position shifts (#323)."""

from __future__ import annotations

import asyncio
import sqlite3

import httpx
import pytest

import server
from core.catalog.indexer_db import init_db
from core.search.backend import create_backend


def _get(path: str, **params) -> httpx.Response:
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            return await client.get(path, params=params)

    return asyncio.run(run())


@pytest.fixture
def shifted_library(tmp_path, monkeypatch):
    db = tmp_path / "iris.db"
    init_db(db).close()
    media = tmp_path / "media"
    media.mkdir()
    with sqlite3.connect(db) as conn:
        for i in range(4):
            path = media / f"IMG_{i:04}.jpg"
            path.write_bytes(b"bytes")
            conn.execute(
                "INSERT INTO media (arquivo, caminho, content_hash, file_size, file_mtime)"
                " VALUES (?, ?, ?, 5, ?)",
                (path.name, str(path), f"{i:064x}", 1.7e9 + i),
            )
    backend = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    monkeypatch.setattr(server, "_backend", backend)
    server._invalidate_view_caches()
    yield db, backend
    server._invalidate_view_caches()


def test_opening_by_db_id_finds_the_same_item_after_positions_shift(shifted_library):
    db, backend = shifted_library
    before = _get("/api/records/2").json()
    assert before["arquivo"] == "IMG_0002.jpg"
    target_db_id = before["db_id"]

    # Delete item 0 so IMG_0002.jpg shifts from position 2 to position 1.
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM media WHERE arquivo = 'IMG_0000.jpg'")
    assert backend.engine.catch_up()

    # Using the stale position 2 with db_id still opens IMG_0002.jpg and returns its new index 1.
    via_query = _get("/api/records/2", db_id=target_db_id)
    assert via_query.status_code == 200
    body = via_query.json()
    assert body["db_id"] == target_db_id
    assert body["arquivo"] == "IMG_0002.jpg"
    assert body["index"] == 1

    # Direct by-id route returns the same item.
    via_path = _get(f"/api/records/by-id/{target_db_id}")
    assert via_path.status_code == 200
    assert via_path.json()["db_id"] == target_db_id
    assert via_path.json()["index"] == 1

    # A deleted db_id returns 404 even though position 0 now holds another photo.
    assert _get("/api/records/0", db_id=1).status_code == 404
    assert _get("/api/records/by-id/1").status_code == 404
