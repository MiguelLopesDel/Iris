"""Search filters: period, place, origin and person (Android "Busca" → "Filtros").

They narrow the filename search and the gallery listing (a search with no
text); semantic search gets the same ids through ``SearchOptions`` (see
tests/test_search_engine.py). The period uses the date the gallery shows.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

from core.catalog.indexer_db import init_db
from core.features.faces import create_face_tables
from core.sync import sync_db
from tests.catalog import insert_media


def _epoch(day: str) -> float:
    return dt.datetime.combine(dt.date.fromisoformat(day), dt.time(12)).timestamp()


# name, shown date, place, phone folder, person
FILES = [
    ("praia-2024.jpg", "2024-01-15", "Paraty, BR", "DCIM/Camera/", 1),
    ("praia-2025.jpg", "2025-02-10", "Paraty, BR", "DCIM/Camera/", None),
    ("cidade-2024.jpg", "2024-12-31", "Guarulhos, BR", "DCIM/Screenshots/", 1),
    ("sem-local.jpg", "2023-06-01", "", "", None),
]


def _call(app, path: str) -> httpx.Response:
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.get(path)

    return asyncio.run(go())


def _seed(root: Path) -> Path:
    media = root / "media"
    media.mkdir(parents=True, exist_ok=True)
    db_path = root / "catalog.db"
    init_db(db_path).close()
    embedding = np.ones(768, dtype=np.float32)
    conn = sqlite3.connect(db_path)
    try:
        sync_db.ensure_tables(conn)
        create_face_tables(conn)
        conn.execute("INSERT INTO persons (id, name, created_at, updated_at) VALUES (1, 'Ana', 'x', 'x')")
        for name, day, place, folder, person in FILES:
            Image.new("RGB", (16, 16), (10, 20, 30)).save(media / name)
            metadata = json.dumps({"location_label": place}) if place else ""
            media_id = insert_media(
                conn,
                "INSERT INTO media (arquivo, caminho, relative_path, texto_extraido, descricao_ia, tags,"
                " file_mtime, metadata_json, embedding, desc_embedding) VALUES (?, ?, ?, '', '', '', ?, ?, ?, ?)",
                (name, str(media / name), name, _epoch(day), metadata, embedding.tobytes(), embedding.tobytes()),
            )
            if folder:
                conn.execute(
                    "INSERT OR IGNORE INTO device_sources (device_id, source_id, relative_path, updated_at)"
                    " VALUES ('phone', ?, ?, 'x')",
                    (folder, folder),
                )
                conn.execute(
                    "INSERT INTO media_origins (media_id, device_id, source_id, created_at) VALUES (?, 'phone', ?, 'x')",
                    (media_id, folder),
                )
            if person:
                conn.execute(
                    "INSERT INTO faces (meme_id, person_id, embedding, created_at) VALUES (?, ?, x'00', 'x')",
                    (media_id, person),
                )
        conn.commit()
    finally:
        conn.close()
    return db_path


@pytest.fixture
def app(tmp_path, monkeypatch):
    import server
    from core.search.backend import create_backend

    # The server's own pool ends with the first test in this process that shuts
    # the app down, and a pool cannot be started again.
    pool = ThreadPoolExecutor(max_workers=1)
    operations = dataclasses.replace(server.app.state.search_route_operations, search_executor=pool)
    monkeypatch.setattr(server.app.state, "search_route_operations", operations)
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
        pool.shutdown()


def _names(app, query: str) -> set[str]:
    response = _call(app, f"/api/records?per_page=100&{query}")
    assert response.status_code == 200, response.text
    return {r["arquivo"] for r in response.json()["records"]}


@pytest.mark.parametrize("query, expected", [
    ("date_from=2024-01-01&date_to=2024-12-31", {"praia-2024.jpg", "cidade-2024.jpg"}),
    ("date_from=2025-01-01", {"praia-2025.jpg"}),
    ("date_to=2023-12-31", {"sem-local.jpg"}),
    ("location=Paraty, BR", {"praia-2024.jpg", "praia-2025.jpg"}),
    ("source=screenshots", {"cidade-2024.jpg"}),
    ("person_id=1", {"praia-2024.jpg", "cidade-2024.jpg"}),
    # Filters combine: Paraty in 2024.
    ("location=Paraty, BR&date_from=2024-01-01&date_to=2024-12-31", {"praia-2024.jpg"}),
    ("location=Nowhere", set()),
    # The last and the first day there is.
    ("date_from=2025-01-01&date_to=9999-12-31", {"praia-2025.jpg"}),
    ("date_from=0001-01-01&date_to=2023-12-31", {"sem-local.jpg"}),
])
def test_the_gallery_listing_keeps_what_the_filters_allow(app, query, expected):
    assert _names(app, query) == expected


@pytest.fixture
def tagged(app, tmp_path):
    """The seeded library, its items tagged as Iris tags them."""
    tags = {
        "praia-2024.jpg": "human face, person, woman", "praia-2025.jpg": "Person, T-shirt",
        "cidade-2024.jpg": "personal computer, poster", "sem-local.jpg": "",
    }
    with sqlite3.connect(tmp_path / "catalog.db") as conn:
        conn.executemany("UPDATE media SET tags = ? WHERE arquivo = ?", [(v, k) for k, v in tags.items()])
        conn.execute("UPDATE media SET descricao_ia = 'a poster on a wall' WHERE arquivo = 'sem-local.jpg'")
    return app


@pytest.mark.parametrize("subject, expected", [
    ("person", {"praia-2024.jpg", "praia-2025.jpg"}),  # not "personal computer"
    ("human face", {"praia-2024.jpg"}),
    ("t-shirt", {"praia-2025.jpg"}),
    ("poster", {"cidade-2024.jpg"}),  # a tag, not a word of the description
    ("face human", set()),
    ('"', set()),
    ("person&date_from=2025-01-01", {"praia-2025.jpg"}),
])
def test_a_subject_lists_the_items_tagged_with_it(tagged, subject, expected):
    assert _names(tagged, f"subject={subject}") == expected


def test_a_subject_follows_a_tag_that_changes(tagged, tmp_path):
    assert _names(tagged, "subject=poster") == {"cidade-2024.jpg"}
    with sqlite3.connect(tmp_path / "catalog.db") as conn:
        conn.execute("UPDATE media SET tags = 'poster' WHERE arquivo = 'sem-local.jpg'")
        conn.execute("UPDATE media SET tags = 'street' WHERE arquivo = 'cidade-2024.jpg'")
    assert _names(tagged, "subject=poster") == {"sem-local.jpg"}


def test_the_listing_says_which_subject_it_applied(tagged):
    """An app tells by it an older server, which ignores the filter and lists everything."""
    assert _call(tagged, "/api/records?subject=poster").json()["subject"] == "poster"
    assert _call(tagged, "/api/records").json()["subject"] == ""


def test_a_search_keeps_to_the_subject(tagged):
    body = _call(tagged, "/api/search/filename?q=praia&subject=woman").json()
    assert [r["arquivo"] for r in body["results"]] == ["praia-2024.jpg"]


def test_a_day_of_an_earlier_year_is_shown_by_its_camera_photos(app):
    """The card's covers: a screenshot stands for the day only when there is no other photo."""
    year = _call(app, "/api/records/on-this-day?date=2026-12-31").json()["years"][0]
    assert [r["arquivo"] for r in year["covers"]] == ["cidade-2024.jpg"]


def test_memory_covers_prefer_the_camera_and_spread_along_the_day(monkeypatch):
    from types import SimpleNamespace

    from routers import records

    monkeypatch.setattr(records, "_position_db_ids", lambda backend: lambda index: index)
    monkeypatch.setattr(records.smart_albums, "source_album_ids", lambda conn: {
        "camera": frozenset(range(10, 20)), "screenshots": frozenset(range(10))})
    backend = SimpleNamespace(engine=SimpleNamespace(db=SimpleNamespace(get_connection=lambda: None)))

    assert records._memory_covers(backend, list(range(20)), 3) == [10, 13, 16]
    assert records._memory_covers(backend, [0, 1, 12, 30], 3) == [12, 30, 0]
    assert records._memory_covers(backend, [0, 1], 3) == [0, 1]
    assert records._memory_covers(backend, [], 3) == []


def test_filename_search_takes_the_same_filters(app):
    body = _call(app, "/api/search/filename?q=praia&date_from=2025-01-01").json()

    assert [r["arquivo"] for r in body["results"]] == ["praia-2025.jpg"]


def test_word_search_takes_the_same_filters_and_needs_no_model(app):
    body = _call(app, "/api/search/words?q=praia&date_from=2025-01-01").json()

    assert [r["arquivo"] for r in body["results"]] == ["praia-2025.jpg"]


def test_word_search_refuses_an_unknown_field_set(app):
    assert _call(app, "/api/search/words?q=praia&fields=everything").status_code == 422


@pytest.mark.parametrize("query", ["date_from=ontem", "source=nope"])
def test_a_malformed_filter_is_refused(app, query):
    assert _call(app, f"/api/records?{query}").status_code == 422


def test_the_panel_offers_years_places_and_origins_with_counts(app):
    facets = _call(app, "/api/search/facets").json()

    assert facets["years"] == [
        {"year": 2025, "count": 1}, {"year": 2024, "count": 2}, {"year": 2023, "count": 1},
    ]
    assert facets["locations"] == [{"label": "Paraty, BR", "count": 2}, {"label": "Guarulhos, BR", "count": 1}]
    assert facets["sources"] == [{"key": "camera", "count": 2}, {"key": "screenshots", "count": 1}]


def test_facets_cache_reuses_result_until_catalogue_changes(tmp_path):
    from core.catalog import catalog_changes
    from core.search import search_filters

    db_path = _seed(tmp_path)
    conn = sqlite3.connect(db_path)
    try:
        catalog_changes.ensure(conn)
        catalog_changes.ensure_origins(conn)
        conn.commit()
        search_filters.invalidate_facets_cache()

        first = search_filters.facets(conn, [], days=np.array([20240115, 20250210], dtype=np.int32))
        assert first["locations"] == [{"label": "Paraty, BR", "count": 2}, {"label": "Guarulhos, BR", "count": 1}]

        # Re-calling with the same change counters hits the cache even if we pass different days.
        second = search_filters.facets(conn, [], days=np.array([], dtype=np.int32))
        assert second == first

        # Inserting a new item bumps the catalogue change counter and invalidates the cache.
        insert_media(
            conn,
            "INSERT INTO media (arquivo, caminho, relative_path, texto_extraido, descricao_ia, tags,"
            " file_mtime, metadata_json, embedding, desc_embedding) VALUES (?, ?, ?, '', '', '', ?, ?, ?, ?)",
            (
                "nova-2026.jpg",
                str(tmp_path / "media" / "nova-2026.jpg"),
                "nova-2026.jpg",
                _epoch("2026-03-01"),
                json.dumps({"location_label": "Curitiba, BR"}),
                np.ones(768, dtype=np.float32).tobytes(),
                np.ones(768, dtype=np.float32).tobytes(),
            ),
        )
        conn.commit()
        third = search_filters.facets(conn, [], days=np.array([20240115, 20250210, 20260301], dtype=np.int32))
        assert {"label": "Curitiba, BR", "count": 1} in third["locations"]
    finally:
        conn.close()
        search_filters.invalidate_facets_cache()


def test_phrase_index_and_text_index_prefilter_by_allowed_ids(tmp_path):
    from core.catalog import catalog_changes
    from core.search import phrase_index, text_index

    db_path = _seed(tmp_path)
    conn = sqlite3.connect(db_path)
    try:
        # 1. text_index pre-filtering via rowid IN (...)
        text_index.ensure(conn)
        text_index.follow(conn, catalog_changes.current, catalog_changes.since)
        conn.commit()
        all_hits = [mid for mid, _ in text_index.search(conn, ["praia"])]
        assert len(all_hits) == 2
        restricted = [mid for mid, _ in text_index.search(conn, ["praia"], allowed_ids=frozenset({all_hits[0]}))]
        assert restricted == [all_hits[0]]
        assert list(text_index.search(conn, ["praia"], allowed_ids=frozenset())) == []

        # 2. phrase_index pre-filtering (both SQLite and sidecar paths)
        phrase_index.ensure(conn, "fake-phrase-model")
        v = np.zeros(32, dtype=np.float32)
        v[0] = 1.0
        q_vec = np.round(v * 127).astype(np.int8).tobytes()
        for mid in all_hits:
            conn.execute(
                f"INSERT OR REPLACE INTO {phrase_index.TABLE} (media_id, vector) VALUES (?, ?)",
                (mid, q_vec),
            )
        conn.commit()
        all_phrase = [mid for mid, _ in phrase_index.search(conn, v, 0.5)]
        assert set(all_phrase) == set(all_hits)

        target_id = all_hits[1]
        filtered_sidecar = [mid for mid, _ in phrase_index.search(conn, v, 0.5, allowed_ids=frozenset({target_id}))]
        assert filtered_sidecar == [target_id]
        assert phrase_index.search(conn, v, 0.5, allowed_ids=frozenset()) == []

        filtered_sqlite = [
            mid for mid, _ in phrase_index._search_sqlite(conn, v, 0.5, allowed_ids=frozenset({target_id}))
        ]
        assert filtered_sqlite == [target_id]
        assert phrase_index._search_sqlite(conn, v, 0.5, allowed_ids=frozenset()) == []
    finally:
        conn.close()


def test_similar_search_applies_filters_before_scoring(app):
    # Search similar to item 0 restricted to Guarulhos, BR: only cidade-2024.jpg lives there.
    res = _call(app, "/api/search/similar/0?location=Guarulhos,%20BR")
    assert res.status_code == 200
    assert [item["arquivo"] for item in res.json()["results"]] == ["cidade-2024.jpg"]


@pytest.mark.parametrize("album, expected", [
    ("camera", {"praia-2024.jpg", "praia-2025.jpg"}),
    ("camera&date_from=2025-01-01", {"praia-2025.jpg"}),
    ("screenshots", set()),
    ("videos", set()),
    ("all", {"praia-2024.jpg", "praia-2025.jpg"}),
])
@pytest.mark.parametrize("route", ["filename", "words"])
def test_a_search_keeps_to_the_album(app, route, album, expected):
    body = _call(app, f"/api/search/{route}?q=praia&album={album}").json()
    assert {r["arquivo"] for r in body["results"]} == expected


def test_a_search_in_an_unknown_album_is_refused(app):
    assert _call(app, "/api/search/filename?q=praia&album=nowhere").status_code == 404


@pytest.mark.parametrize("query, expected", [
    ("praia-2024", {"praia-2024.jpg"}),
    ("PRAIA_2025", {"praia-2025.jpg"}),
    ("praia-2024.jpg", {"praia-2024.jpg"}),
    ("t-shirt", {"praia-2025.jpg"}),
    ("praia -praia-2024", {"praia-2025.jpg"}),
])
def test_a_word_written_with_signs_inside_is_found(tagged, query, expected):
    body = _call(tagged, f"/api/search/words?q={query}").json()
    assert {r["arquivo"] for r in body["results"]} == expected
