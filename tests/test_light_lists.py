"""List responses asked with ``light=1`` read no item's row (only what a grid shows).

On a hard disk a page of items whose ids are not neighbours (an album, a search)
costs about one seek per item for the text alone, which a grid never shows: the
viewer asks for the item on its own. Without ``light`` the lists are unchanged,
because installed apps may read the text from them.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import sqlite3

import httpx
import numpy as np
import pytest

import server
from core.catalog import media_vectors
from core.catalog.indexer_db import init_db
from core.features import favorites
from core.search import phrase_index
from core.search.backend import create_backend
from core.search.search_types import SearchOptions
from routers import search as search_routes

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
                "INSERT INTO media (arquivo, caminho, content_hash, file_size, file_mtime, thumb_hash, texto_extraido,"
                " descricao_ia, tags, visual_json) VALUES (?, ?, ?, 5, ?, 'hash', ?, 'Visual: a beach', 'sea', ?)",
                (path.name, str(path), f"{i:064x}", 1.7e9 + i, f"praia {i}" + " nota fiscal eletronica" * (i % 2), '{"colors": ["blue"]}'),
            )
            vector = np.random.default_rng(i).standard_normal(768).astype(np.float32)
            media_vectors.store(conn, i + 1, {"embedding": vector.tobytes()})
        album = conn.execute("INSERT INTO collections (name, created_at) VALUES ('alice', '2026-01-01')").lastrowid
        conn.executemany(
            "INSERT INTO media_collections (meme_id, collection_id) VALUES (?, ?)",
            [(media_id, album) for media_id in range(1, 31, 3)],
        )
        favorites.ensure_table(conn)
        conn.executemany("INSERT INTO favorites VALUES (?, 'x')", [(media_id,) for media_id in range(1, 31, 2)])
        conn.execute("INSERT INTO persons (name, created_at, updated_at) VALUES ('bob', 'x', 'x')")
        conn.executemany(
            "INSERT INTO faces (meme_id, person_id, embedding, created_at) VALUES (?, 1, ?, 'x')",
            [(media_id, np.eye(1, 512, media_id % 5, dtype=np.float32).tobytes()) for media_id in range(1, 31, 2)],
        )
    backend = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    monkeypatch.setattr(server, "_backend", backend)
    monkeypatch.setattr(search_routes, "_require_search_model", lambda ops: None)  # by a stored face: no model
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


def _count_stats(monkeypatch) -> list[str]:
    """The originals looked for on disk from now on."""
    looked: list[str] = []
    stat = os.stat

    def counted(path, *args, **kwargs):
        if str(path).endswith(".jpg"):
            looked.append(str(path))
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", counted)
    return looked


def _read_text(statements: list[str], columns=TEXT) -> list[str]:
    return [s for s in statements if "FROM media " in s and any(name in s for name in columns)]


# The photos are of one evening of 2023, in whatever zone this runs.
A_YEAR_LATER = dt.date.fromtimestamp(1.7e9).replace(year=2024).isoformat()


def _grid(item: dict) -> list:
    """What a grid shows of an item, in either form of a list; scores without the text in their details."""
    details = {name: value for name, value in (item.get("score_details") or {}).items() if name not in TEXT}
    return [*(item[name] for name in GRID), item.get("score"), details]


LISTS = [
    ("/api/records", {"page": 1, "per_page": 12}, "records"),
    ("/api/collections/{album}/members", {}, "records"),
    ("/api/favorites", {"per_page": 12}, "records"),
    ("/api/documents/notas", {"per_page": 12}, "records"),
    ("/api/records/on-this-day", {"date": A_YEAR_LATER}, "years"),
    ("/api/persons/1/media", {}, "results"),
    ("/api/search/filename", {"q": "IMG"}, "results"),
    ("/api/search/random", {"n": 12}, "results"),
    ("/api/search/similar/0", {"threshold": -1}, "results"),
    ("/api/search/face/by-face/1", {}, "results"),
    ("/api/search/face/by-record/0", {}, "results"),
]


def _items(path: str, key: str, **params) -> list[dict]:
    found = _get(path, **params)[key]
    return [item for year in found for item in year["records"]] if key == "years" else found


@pytest.mark.parametrize(("path", "params", "key"), LISTS)
def test_a_light_list_reads_no_text_and_carries_the_grid(library, monkeypatch, path, params, key):
    album, statements = library
    if path.startswith("/api/documents"):
        _get("/api/documents")  # sorting the items into kinds reads their text, once
        statements.clear()
    looked = _count_stats(monkeypatch)
    items = _items(path.format(album=album), key, **params, light=1)

    assert len(items) >= (3 if "face" in path else 10)
    assert _read_text(statements) == []
    assert looked == []
    for item in items:
        assert all(item[name] is None for name in TEXT)
        assert not set(TEXT) & set(item.get("score_details") or {})
        assert item["resolved_path"] is None  # no file looked for (tests/test_thumbnail_keys.py)
        assert item["persons"] == []
        assert {name for name in GRID if item.get(name) is None} <= {"thumbnail_url"}
    assert items[0]["thumb_hash"] == "hash"
    assert items[0]["media_type"] == "image"
    assert items[0]["thumbnail_url"].startswith(f"/thumbs/item/{items[0]['db_id']}/")


@pytest.mark.parametrize(("path", "params", "key"), LISTS)
def test_without_light_a_list_still_carries_the_text(library, path, params, key):
    album, statements = library
    np.random.seed(5)
    items = _items(path.format(album=album), key, **params)

    assert _read_text(statements)
    assert items[0]["descricao_ia"] == "Visual: a beach"
    assert items[0]["visual_json"] == '{"colors": ["blue"]}'
    np.random.seed(5)
    light = _items(path.format(album=album), key, **params, light=1)
    assert [_grid(item) for item in light] == [_grid(item) for item in items]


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


@pytest.mark.parametrize(("query", "reads"), [("beach", False), ("beach -praia0", True)])
def test_a_light_search_by_meaning_reads_text_only_to_exclude(library, monkeypatch, query, reads):
    _album, statements = library
    engine = server._backend.engine
    monkeypatch.setattr(
        phrase_index, "search", lambda conn, vector, floor: iter([(db_id, 0.9) for db_id in range(1, 13)])
    )
    looked = _count_stats(monkeypatch)

    found = engine.search_phrases(query, np.zeros(4), SearchOptions(top_k=12, light=True))

    assert len(found) == 12
    assert bool(_read_text(statements)) is reads
    assert looked == []
