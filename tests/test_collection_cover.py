"""Choosing an album's cover ("Usar como capa" in the Android app).

Without a choice the cover is the most recently added item. A chosen cover
lasts while the item is in the album; removed or deleted, the album falls back
to its newest item instead of showing nothing or something it no longer holds.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

from core.catalog.indexer_db import init_db
from tests.catalog import insert_media


def _call(app, method: str, path: str, **kw) -> httpx.Response:
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.request(method, path, **kw)

    return asyncio.run(go())


def _seed(root: Path) -> Path:
    media = root / "media"
    media.mkdir(parents=True, exist_ok=True)
    db_path = root / "catalog.db"
    init_db(db_path).close()
    embedding = np.ones(768, dtype=np.float32)
    conn = sqlite3.connect(db_path)
    try:
        for name in ("a.png", "b.png", "c.png", "fora.png"):
            Image.new("RGB", (16, 16), (10, 20, 30)).save(media / name)
            insert_media(conn,
                "INSERT INTO media (arquivo, caminho, relative_path, texto_extraido, descricao_ia, tags,"
                " file_mtime, embedding, desc_embedding) VALUES (?, ?, ?, '', '', '', 1, ?, ?)",
                (name, str(media / name), name, embedding.tobytes(), embedding.tobytes()),
            )
        conn.execute("INSERT INTO collections (id, name, created_at) VALUES (1, 'Viagem', 'x')")
        conn.executemany(
            "INSERT INTO media_collections (meme_id, collection_id, added_at) VALUES (?, 1, 'x')",
            [(1,), (2,), (3,)],
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


@pytest.fixture
def app(tmp_path):
    import server
    from core.search.backend import create_backend

    previous = getattr(server, "_backend", None)
    server._backend = create_backend(
        db_path=str(_seed(tmp_path)), media_root=str(tmp_path / "media"), load_model=False
    )
    server._invalidate_view_caches()
    try:
        yield server.app
    finally:
        server._backend = previous
        server._invalidate_view_caches()


def _album(app) -> dict:
    return _call(app, "GET", "/api/collections").json()["collections"][0]


def _cover_of(app, db_id: int) -> str:
    records = _call(app, "GET", "/api/records?per_page=100").json()["records"]
    return next(r["thumbnail_url"] for r in records if r["db_id"] == db_id)


def test_without_a_choice_the_newest_item_is_the_cover(app):
    album = _album(app)

    assert album["cover_url"] == _cover_of(app, 3)
    assert album["cover_chosen"] is False


def test_a_chosen_cover_replaces_it(app):
    assert _call(app, "POST", "/api/collections/1/cover", data={"db_id": "1"}).status_code == 200

    album = _album(app)
    assert album["cover_url"] == _cover_of(app, 1)
    assert album["cover_chosen"] is True


def test_an_item_outside_the_album_cannot_be_its_cover(app):
    response = _call(app, "POST", "/api/collections/1/cover", data={"db_id": "4"})

    assert response.status_code == 400
    assert _album(app)["cover_url"] == _cover_of(app, 3)


def test_removing_the_chosen_item_falls_back_to_the_newest(app):
    _call(app, "POST", "/api/collections/1/cover", data={"db_id": "1"})
    _call(app, "POST", "/api/collections/1/members/remove", data={"db_ids": "1"})

    assert _album(app)["cover_url"] == _cover_of(app, 3)


def test_zero_goes_back_to_the_automatic_cover(app):
    _call(app, "POST", "/api/collections/1/cover", data={"db_id": "2"})
    _call(app, "POST", "/api/collections/1/cover", data={"db_id": "0"})

    album = _album(app)
    assert album["cover_url"] == _cover_of(app, 3)
    assert album["cover_chosen"] is False


def test_an_older_database_gains_the_column(tmp_path):
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE collections (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,"
        " description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"
    )
    conn.commit()
    conn.close()

    init_db(db_path).close()

    conn = sqlite3.connect(db_path)
    assert "cover_meme_id" in {row[1] for row in conn.execute("PRAGMA table_info(collections)")}
    conn.close()
