"""Hot paths look records up by key instead of walking the library.

Three request handlers used to scan every record: `/media/` rebuilt the whole
allow-list (one resolve() syscall per record — 330 ms for a 17k library, on the
event loop, for every original opened), `/api/trash` scanned the library once
per selected id, and `/api/info` recounted extensions on every poll.

The risk introduced by caching them is staleness, so these tests pin both
halves: the index must be used, and it must disappear when the backend reloads.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import os
import random
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request

import server
from core.catalog.indexer_db import init_db
from core.features import smart_albums
from core.search.backend import create_backend
from core.search.search_types import IndexRecord, SearchOptions
from routers import search as search_routes


def _record(index: int, db_id: int, path: Path) -> IndexRecord:
    return IndexRecord(
        index=index,
        db_id=db_id,
        arquivo=path.name,
        caminho=str(path),
        texto_extraido="",
        descricao_ia="",
        tags="",
        embedding=None,
        desc_embedding=None,
        resolved_path=str(path),
    )


class _CountingBackend:
    """Backend that reports how often the full library was walked."""

    def __init__(self, records: list[IndexRecord]):
        self._records = records
        self.scans = 0

    def get_all_records(self) -> list[IndexRecord]:
        self.scans += 1
        return self._records

    def get_record(self, index: int) -> IndexRecord | None:
        return self._records[index] if 0 <= index < len(self._records) else None


@pytest.fixture
def backend(tmp_path, monkeypatch):
    files = []
    for i in range(3):
        path = tmp_path / f"photo{i}.jpg"
        path.write_bytes(b"bytes")
        files.append(path)
    instance = _CountingBackend([_record(i, i + 1, p) for i, p in enumerate(files)])
    monkeypatch.setattr(server, "_get_backend", lambda: instance)
    server._invalidate_view_caches()
    yield instance
    server._invalidate_view_caches()


def test_looking_up_many_ids_walks_the_library_once(backend):
    """This is the shape that made deleting a selection scan per item."""
    for db_id in (1, 2, 3, 1, 2, 3):
        assert server._record_for_db_id(db_id) is not None

    assert backend.scans == 1


def test_repeated_lookup_uses_the_cached_position(backend):
    assert server._record_for_db_id(2) is server._record_for_db_id(2)

    assert backend.scans == 1


def test_an_unknown_id_returns_nothing_without_a_rescan(backend):
    server._record_for_db_id(1)

    assert server._record_for_db_id(9999) is None
    assert backend.scans == 1


def test_the_media_allow_list_is_resolved_once(backend, tmp_path):
    first = server._allowed_media_paths()
    second = server._allowed_media_paths()

    assert first == second
    assert backend.scans == 1
    assert str((tmp_path / "photo0.jpg").resolve()) in first


def test_the_allow_list_still_refuses_a_file_outside_the_catalog(backend, tmp_path):
    """Caching must not widen what the route is willing to serve."""
    intruder = tmp_path / "secret.txt"
    intruder.write_text("nope")

    assert str(intruder.resolve()) not in server._allowed_media_paths()


def test_building_the_allow_list_does_not_touch_the_disk(backend, monkeypatch):
    """One lstat per path component per record froze the event loop.

    Seconds for a library of tens of thousands of items, and longer stalls on
    a cold disk, paid on the first original opened
    after every library change. Building the list is string work now.
    """
    def no_disk(*_args, **_kwargs):
        raise AssertionError("the allow-list must not touch the filesystem")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "resolve", no_disk)
        patched.setattr(os, "stat", no_disk)
        patched.setattr(os, "lstat", no_disk)
        allowed = server._allowed_media_paths()

    assert len(allowed) == 3


def _serve(file_path: str):
    request = Request({"type": "http", "method": "GET", "headers": []})
    return server.serve_media(request, file_path)


def test_the_media_route_serves_a_catalogued_original(backend, tmp_path):
    response = _serve(str(tmp_path / "photo1.jpg").lstrip("/"))

    assert Path(response.path) == tmp_path / "photo1.jpg"


@pytest.mark.parametrize(
    "spelling",
    [
        "{dir}/../{base}/photo1.jpg",  # climbs out and back into the library
        "{dir}/./photo1.jpg",
        "{dir}//photo1.jpg",
    ],
)
def test_the_media_route_refuses_a_path_that_only_normalises_into_the_catalog(
    backend, tmp_path, spelling
):
    """Normalisation is string-level, so only the exact catalogued spelling counts."""
    file_path = spelling.format(dir=str(tmp_path).lstrip("/"), base=tmp_path.name)

    with pytest.raises(HTTPException) as refused:
        _serve(file_path)

    assert refused.value.status_code == 404


def test_the_media_route_refuses_a_file_outside_the_catalog(backend, tmp_path):
    intruder = tmp_path / "secret.txt"
    intruder.write_text("nope")

    with pytest.raises(HTTPException) as refused:
        _serve(str(intruder).lstrip("/"))

    assert refused.value.status_code == 404


def test_extension_counts_are_not_recomputed_per_poll(backend):
    assert server._extension_counts(backend) == {".jpg": 3}
    assert server._extension_counts(backend) == {".jpg": 3}

    assert backend.scans == 1


def test_reloading_the_backend_drops_every_cached_index(backend, tmp_path):
    """A newly imported file must become servable without a restart.

    These caches join the invalidation contract `_sorted_records_cache` already
    relies on: cleared whenever the backend is rebuilt.
    """
    server._allowed_media_paths()
    server._record_for_db_id(1)
    server._extension_counts(backend)
    novo = tmp_path / "imported.png"
    novo.write_bytes(b"bytes")
    backend._records.append(_record(3, 4, novo))

    server._invalidate_view_caches()

    assert str(novo.resolve()) in server._allowed_media_paths()
    assert server._record_for_db_id(4) is not None
    assert server._extension_counts(backend) == {".jpg": 3, ".png": 1}


def test_coverage_separates_never_examined_from_no_hash_possible(tmp_path, monkeypatch):
    """A detector's quality and its coverage are different numbers.

    perceptual_hash is an additive column that had no backfill, so 79% of a real
    catalogue was null while the duplicate finder answered "460 groups" with no
    hint that four fifths of the library had never been examined. The column
    already carries three meanings and the report has to keep them apart.
    """
    import sqlite3

    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, perceptual_hash TEXT)")
    connection.executemany(
        "INSERT INTO media (perceptual_hash) VALUES (?)",
        [("ff00ff00ff00ff00",), ("ff00ff00ff00ff01",), ("",), (None,), (None,), (None,)],
    )
    engine = type("Engine", (), {"db": type("Db", (), {"get_connection": staticmethod(lambda: connection)})()})()
    backend = type("Backend", (), {"engine": engine})()
    server._invalidate_view_caches()

    coverage = server._fingerprint_coverage(backend)

    assert coverage["total"] == 6
    assert coverage["phash"] == {
        "evaluated": 2,
        "unavailable": 1,
        "pending": 3,
        "ratio": round(2 / 6, 4),
    }
    server._invalidate_view_caches()
    connection.close()


def test_coverage_is_empty_without_a_local_catalogue(monkeypatch):
    backend = type("Backend", (), {"engine": None})()
    server._invalidate_view_caches()

    assert server._fingerprint_coverage(backend) == {}


# -- what a hard disk pays for ---------------------------------------------------------


_ROUTES_THAT_READ_DISK = {
    "/media/{file_path:path}", "/thumbs/{index}/{filename}",
    "/thumbs/item/{db_id}/{filename}", "/thumbs/{filename}", "/api/info",
    "/api/records", "/api/records/{idx}", "/api/records/{idx}/metadata", "/api/records/{idx}/faces",
    "/api/records/timeline", "/api/favorites", "/api/collections", "/api/collections/{col_id}/members",
    "/api/concepts", "/api/faces/{face_id}/thumb",
}


def _endpoints(routes):
    """(path, function) of every GET route, those of included routers too."""
    for route in routes:
        router = getattr(route, "original_router", None)
        if router is not None:
            yield from _endpoints(router.routes)
        elif "GET" in (getattr(route, "methods", None) or ()):
            yield route.path, route.endpoint


def test_routes_that_wait_for_the_disk_stay_off_the_event_loop():
    """An async route runs on the event loop, where one slow read held every other request."""
    found = {
        path: inspect.iscoroutinefunction(endpoint)
        for path, endpoint in _endpoints(server.app.routes) if path in _ROUTES_THAT_READ_DISK
    }

    assert found == dict.fromkeys(_ROUTES_THAT_READ_DISK, False)


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A followed catalogue of 40 items: some kept by library folder, some by media folder or full path."""
    db = tmp_path / "iris.db"
    init_db(db).close()
    media, store = tmp_path / "media", tmp_path / "library"
    files = []
    with sqlite3.connect(db) as conn:
        library_id = conn.execute(
            "INSERT INTO media_libraries (name, root_path) VALUES ('default', ?)", (str(store),)
        ).lastrowid
        for i in range(40):
            name = f"IMG_{i:04}.jpg"
            relative = f"2026/{name}"
            row = {"arquivo": name, "caminho": f"/gone/{name}", "source_path": f"/DCIM/Camera/{name}"}
            if i % 3 == 0:
                path, row["storage_path"], row["library_id"] = store / relative, relative, library_id
            elif i % 3 == 1:
                path, row["relative_path"] = media / relative, relative
            else:
                path = row["caminho"] = tmp_path / "elsewhere" / name
                row["caminho"] = str(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"bytes")
            files.append(path)
            conn.execute(
                f"INSERT INTO media ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())
            )
    backend = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    monkeypatch.setattr(server, "_get_backend", lambda: backend)
    server._invalidate_view_caches()
    return SimpleNamespace(backend=backend, engine=backend.engine, files=files, db=db, root=tmp_path)


def test_opening_one_original_does_not_look_for_every_file(library, monkeypatch):
    """The first photo opened after a start looked for each file of the library on disk."""
    looked: list[str] = []
    resolve = type(library.engine).resolve_media_path
    monkeypatch.setattr(
        type(library.engine), "resolve_media_path",
        lambda self, caminho, *a, **k: looked.append(caminho) or resolve(self, caminho, *a, **k),
    )

    for path in library.files[:3]:  # by library folder, by media folder, by full path
        assert Path(_serve(str(path).lstrip("/")).path) == path

    assert len(looked) == 3


def test_an_uncatalogued_file_is_refused_wherever_it_is(library):
    for folder in ("library/2026", "media/2026", "elsewhere", "."):
        intruder = library.root / folder / "secret.txt"
        intruder.write_text("nope")
        with pytest.raises(HTTPException) as refused:
            _serve(str(intruder).lstrip("/"))
        assert refused.value.status_code == 404


def test_an_item_stored_elsewhere_does_not_open_the_file_its_old_path_names(library):
    """Only the file an item resolves to is served, not every path its row mentions."""
    old = library.root / "old" / "IMG_0000.jpg"
    old.parent.mkdir()
    old.write_bytes(b"another file")
    with sqlite3.connect(library.db) as conn:
        conn.execute("UPDATE media SET caminho = ? WHERE arquivo = 'IMG_0000.jpg'", (str(old),))
    library.engine.catch_up()

    with pytest.raises(HTTPException):
        _serve(str(old).lstrip("/"))


def test_a_path_stored_in_an_unusual_spelling_still_opens(library):
    path = library.files[2]
    with sqlite3.connect(library.db) as conn:
        conn.execute("UPDATE media SET caminho = ? WHERE arquivo = ?", (f"{path.parent}/./{path.name}", path.name))
    library.engine.catch_up()

    assert Path(_serve(str(path).lstrip("/")).path) == path


def test_a_page_of_records_is_read_in_one_query_and_unchanged(library):
    expected = [library.backend.get_record(i).resolved_path for i in range(40)]
    fresh = create_backend(db_path=str(library.db), media_root=str(library.root / "media"), load_model=False)
    queries: list[str] = []
    fresh.engine.db.get_connection().set_trace_callback(queries.append)

    fresh.prefetch_records(range(40))
    page = [fresh.get_record(i) for i in range(40)]
    [(r.texto_extraido, r.visual_json) for r in page]

    assert [r.resolved_path for r in page] == expected
    assert len([q for q in queries if "FROM media" in q]) <= 4  # paths, audio prints, text, details


def test_whole_library_reads_use_the_small_indexes(library):
    """From the table, they read every item's text too: seconds on a hard disk."""
    conn = library.engine.db.get_connection()
    columns = library.engine.db.table_columns("media")
    for query, index in (
        (f"{library.engine._row_sql(columns)} ORDER BY id", "idx_media_loaded"),
        (smart_albums.IMPORTED_PATHS_SQL, "idx_media_source_path"),
    ):
        plan = " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}"))
        if index == "idx_media_loaded" and sqlite3.sqlite_version_info < (3, 47, 0):
            # No expression from an index without the table: scan the table alone.
            assert plan == "SCAN media", plan
        else:
            assert f"USING COVERING INDEX {index}" in plan


def test_the_sidebar_does_not_read_a_column_of_every_item(library, monkeypatch):
    asked = []
    monkeypatch.setattr(server, "_fingerprint_coverage", lambda _b: asked.append(1) or {"total": 40})

    assert server.get_info(check_missing=0)["fingerprint_coverage"] == {}
    assert asked == []
    assert server.get_info(check_missing=1)["fingerprint_coverage"] == {"total": 40}


def test_a_page_reads_paths_and_hashes_from_the_small_index(library):
    fresh = create_backend(db_path=str(library.db), media_root=str(library.root / "media"), load_model=False)
    conn = fresh.engine.db.get_connection()
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    fresh.prefetch_records(range(10))
    conn.set_trace_callback(None)

    cold = [q for q in queries if "caminho" in q and "FROM media" in q]
    assert cold
    for query in cold:
        plan = " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}"))
        assert "COVERING INDEX idx_media_cold" in plan


def test_a_page_looks_for_audio_fingerprints_in_their_index_not_in_every_row(library):
    """Asked by id, SQLite read each item's table row (its text too) to find the few with one."""
    fresh = create_backend(db_path=str(library.db), media_root=str(library.root / "media"), load_model=False)
    conn = fresh.engine.db.get_connection()
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    fresh.prefetch_records(range(10), text=False)
    conn.set_trace_callback(None)

    prints = [q for q in queries if "audio_fingerprint" in q and "FROM media" in q]
    assert prints
    for query in prints:
        plan = " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}"))
        assert "INDEX idx_media_audio_fingerprint" in plan, plan


def test_an_audio_fingerprint_is_still_read_with_its_item(library):
    with sqlite3.connect(library.db) as conn:
        conn.execute("UPDATE media SET audio_fingerprint = 'AQAAfingerprint' WHERE arquivo = 'IMG_0004.jpg'")
    fresh = create_backend(db_path=str(library.db), media_root=str(library.root / "media"), load_model=False)
    fresh.prefetch_records(range(40))

    prints = {r.arquivo: r.audio_fingerprint for r in (fresh.get_record(i) for i in range(40))}
    assert prints["IMG_0004.jpg"] == "AQAAfingerprint"
    assert {v for k, v in prints.items() if k != "IMG_0004.jpg"} == {""}
    assert prints["IMG_0005.jpg"] == ""


def test_a_catalogue_without_the_small_index_still_reads_its_items(library):
    with sqlite3.connect(library.db) as conn:
        conn.execute("DROP INDEX idx_media_cold")
    fresh = create_backend(db_path=str(library.db), media_root=str(library.root / "media"), load_model=False)

    assert [fresh.get_record(i).caminho for i in range(3)] == [
        library.backend.get_record(i).caminho for i in range(3)
    ]


def test_listing_albums_reads_only_the_membership_index(library):
    conn = library.engine.db.get_connection()
    conn.execute("INSERT INTO collections (name, created_at) VALUES ('alice', '2026-01-01')")
    conn.commit()
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    library.backend.list_collections()
    conn.set_trace_callback(None)

    listing = [q for q in queries if "media_collections mc" in q]
    plan = " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {listing[0]}"))
    assert "mc USING COVERING INDEX idx_media_collections_members" in plan


def test_a_word_search_reads_its_results_together(library):
    """Each hit read its row on its own: a disk wait per result, one after another."""
    order = list(range(1, 41))
    random.Random(4).shuffle(order)  # best first is then not id order, as in a real search
    with sqlite3.connect(library.db) as conn:
        for rank, db_id in enumerate(order):
            text = " ".join(["praia"] * (rank % 7 + 1) + ["sol"] * (rank * 3 % 11))
            conn.execute("UPDATE media SET texto_extraido = ? WHERE id = ?", (text, db_id))
    fresh = create_backend(db_path=str(library.db), media_root=str(library.root / "media"), load_model=False)
    fresh.engine.search_words("aquecer")  # builds the word index once
    conn = fresh.engine.db.get_connection()
    queries: list[str] = []
    conn.set_trace_callback(queries.append)

    found = fresh.engine.search_words("praia", SearchOptions(top_k=30))

    conn.set_trace_callback(None)
    assert len(found) == 30
    assert all(r.caminho for r in found)
    reads = [q for q in queries if "caminho" in q and "FROM media" in q]
    assert len(reads) <= 2  # one batch (and its read-ahead), not one per result


def test_random_results_read_their_items_together(library):
    fresh = create_backend(db_path=str(library.db), media_root=str(library.root / "media"), load_model=False)
    conn = fresh.engine.db.get_connection()
    queries: list[str] = []
    conn.set_trace_callback(queries.append)

    found = fresh.engine.random_results(20)

    conn.set_trace_callback(None)
    assert len(found) == 20
    assert len([q for q in queries if "caminho" in q and "FROM media" in q]) == 1


def test_a_word_search_does_not_wait_behind_searches_by_content(library):
    """The model's queue holds two searches: a search by words waited behind other people's."""
    with sqlite3.connect(library.db) as conn:
        conn.execute("UPDATE media SET texto_extraido = 'praia'")
    library.engine.catch_up()
    busy, gate = ThreadPoolExecutor(1), threading.Event()
    busy.submit(gate.wait)  # every content search slot taken
    ops = dataclasses.replace(
        server.app.state.search_route_operations, get_backend=lambda: library.backend, search_executor=busy
    )
    search = search_routes.search_words(
        q="praia", fields="all", top_k=10, media_type="all", collection_ids="", concept_ids="",
        date_from="", date_to="", location="", source="", person_id=0, subject="", album="", ops=ops,
    )
    try:
        found = asyncio.run(asyncio.wait_for(search, 5))
    finally:
        gate.set()
        busy.shutdown()

    assert found["total"] == 10
