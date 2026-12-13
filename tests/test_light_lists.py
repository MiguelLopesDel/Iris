"""List responses asked with ``light=1`` read no item's row (only what a grid shows).

On a hard disk a page of items whose ids are not neighbours (an album, a search)
costs about one seek per item for the text alone, which a grid never shows: the
viewer asks for the item on its own. Without ``light`` the lists are unchanged,
because installed apps may read the text from them.
"""

from __future__ import annotations

import asyncio
import sqlite3

import httpx
import pytest

import server
from core.backend import create_backend
from core.indexer_db import init_db

TEXT = ("texto_extraido", "descricao_ia", "tags", "visual_json", "objects", "style", "source_work", "humor", "context")
GRID = ("index", "db_id", "arquivo", "media_type", "thumbnail_url", "thumb_hash",
        "file_size", "file_mtime", "favorite")


def _get(path: str, **params) -> dict:
    async def run():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path, params=params)

    response = asyncio.run(run())
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def library(tmp_path, monkeypatch):
    """30 photos with text, an album of every third one; read by a backend opened cold per test."""
    db = tmp_path / "iris.db"
    init_db(db).close()
    media = tmp_path / "media"
    media.mkdir()
    with sqlite3.connect(db) as conn:
        for i in range(30):
            path = media / f"IMG_{i:04}.jpg"
            path.write_bytes(b"bytes")
            conn.execute(
                "INSERT INTO media (arquivo, caminho, file_size, file_mtime, thumb_hash, texto_extraido,"
                " descricao_ia, tags, visual_json) VALUES (?, ?, 5, ?, 'hash', ?, 'Visual: a beach', 'sea', ?)",
                (path.name, str(path), 1.7e9 + i, f"praia {i}", '{"colors": ["blue"]}'),
            )
        album = conn.execute("INSERT INTO collections (name, created_at) VALUES ('alice', '2026-01-01')").lastrowid
        conn.executemany(
            "INSERT INTO media_collections (meme_id, collection_id) VALUES (?, ?)",
            [(media_id, album) for media_id in range(1, 31, 3)],
        )
    backend = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    monkeypatch.setattr(server, "_backend", backend)
    server._invalidate_view_caches()
    statements: list[str] = []
    db_manager = backend.engine.db
    connect = db_manager.get_connection

    def traced():  # a connection per thread: the routes run on a pool
        conn = connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(db_manager, "get_connection", traced)
    yield album, statements
    server._invalidate_view_caches()


def _read_text(statements: list[str], columns=TEXT) -> list[str]:
    return [s for s in statements if "FROM media " in s and any(name in s for name in columns)]


LISTS = [
    ("/api/records", {"page": 1, "per_page": 12}, "records"),
    ("/api/collections/{album}/members", {}, "records"),
]


@pytest.mark.parametrize(("path", "params", "key"), LISTS)
def test_a_light_list_reads_no_text_and_carries_the_grid(library, path, params, key):
    album, statements = library
    items = _get(path.format(album=album), **params, light=1)[key]

    assert len(items) >= 10
    assert _read_text(statements) == []
    for item in items:
        assert all(item[name] is None for name in TEXT)
        assert item["resolved_path"] is None  # no file looked for (tests/test_thumbnail_keys.py)
        assert item["persons"] == []
        assert {name for name in GRID if item.get(name) is None} <= {"thumbnail_url"}
    assert items[0]["thumb_hash"] == "hash"
    assert items[0]["media_type"] == "image"
    assert items[0]["thumbnail_url"].startswith(f"/thumbs/{items[0]['index']}/")


@pytest.mark.parametrize(("path", "params", "key"), LISTS)
def test_without_light_a_list_still_carries_the_text(library, path, params, key):
    album, statements = library
    items = _get(path.format(album=album), **params)[key]

    assert _read_text(statements)
    assert items[0]["descricao_ia"] == "Visual: a beach"
    assert items[0]["visual_json"] == '{"colors": ["blue"]}'


def test_a_light_word_search_does_not_read_the_detail_column(library):
    """Ranking reads the text it scores; the detail (visual_json, half the bytes) is the response's."""
    _album, statements = library
    found = _get("/api/search/words", q="praia", top_k=10, light=1)["results"]

    assert len(found) == 10
    assert all(item["visual_json"] is None for item in found)
    assert _read_text(statements, ("visual_json",)) == []

    statements.clear()
    full = _get("/api/search/words", q="praia", top_k=10)["results"]
    assert full[0]["visual_json"] == '{"colors": ["blue"]}'


def test_a_light_word_search_ranks_without_reading_any_text(library):
    """The index ranks the hits and says which words each holds: no row of the items is read for it."""
    _album, statements = library
    _get("/api/search/words", q="aquecer", light=1)  # the first search indexes the items' text
    statements.clear()

    found = _get("/api/search/words", q="praia beach neve", top_k=20, light=1)

    assert found["total"] == 20
    assert _read_text(statements) == []
    for item in found["results"]:
        assert item["score"] == pytest.approx(2 / 3, abs=1e-3)
        assert item["score_details"]["matched"] == 2
        assert all(item[name] is None for name in TEXT)

    full = _get("/api/search/words", q="praia beach neve", top_k=20)
    assert full["results"][0]["descricao_ia"] == "Visual: a beach"
    grid = ("index", "score", "score_details")
    assert [[item[name] for name in grid] for item in full["results"]] == [
        [item[name] for name in grid] for item in found["results"]
    ]
