"""Requests whose answer is small do work in proportion to it, not to the library.

Each test pins one path that used to walk every item (building its record,
reading its cold columns from SQLite) to answer with a page or a handful.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from core.catalog.indexer_db import init_db
from core.catalog.record_catalog import RecordCatalog
from core.search.backend import LocalBackend
from core.search.search_types import SearchOptions
from routers import search as search_routes

NAMES = ("IMG_0001.jpg", "Praia Férias.png", "praia.mp4", "nota.png", "song.mp3", "IMG_0002.JPG")


@pytest.fixture()
def library(tmp_path: Path):
    db = tmp_path / "iris.db"
    conn = init_db(db)
    for number in range(300):
        name = NAMES[number % len(NAMES)]
        conn.execute(
            "INSERT INTO media (arquivo, caminho, file_mtime) VALUES (?, ?, ?)",
            (name, f"/library/{number}-{name}", 1_700_000_000.0 + number),
        )
    conn.commit()
    conn.close()
    backend = LocalBackend(db_path=db, media_root=tmp_path / "media", load_model=False)
    return db, backend


@pytest.fixture()
def built(monkeypatch):
    """How many records were materialised."""
    calls = []
    original = RecordCatalog.record_at

    def counting(self, index):
        calls.append(index)
        return original(self, index)

    monkeypatch.setattr(RecordCatalog, "record_at", counting)
    return calls


@pytest.mark.parametrize("query", ["praia", "img", "ferias png", "nada aqui", "IMG_0002.JPG"])
@pytest.mark.parametrize("media_type", ["all", "image"])
def test_filename_search_builds_records_for_results_only(library, built, query, media_type):
    _db, backend = library
    records = backend.get_all_records()
    options = SearchOptions(top_k=7, media_type=media_type)

    expected = search_routes._filename_results_from_records(backend, list(records), query, options, None)
    built.clear()
    got = search_routes._filename_results_from_columns(backend, records, query, options, None)

    assert [(r.index, r.score) for r in got] == [(r.index, r.score) for r in expected]
    assert len(built) == len(got)


def test_folded_names_follow_the_catalogue(library, monkeypatch):
    db, backend = library
    from core.search import search_engine

    search_engine.folded_file_names(backend.engine, backend.get_all_records())
    folded = []
    original = search_engine._folded_name_labels
    monkeypatch.setattr(
        search_engine,
        "_folded_name_labels",
        lambda records, positions: folded.append(len(positions)) or original(records, positions),
    )
    conn = init_db(db)
    conn.execute("INSERT INTO media (arquivo, caminho) VALUES ('Aniversário.jpg', '/library/x.jpg')")
    conn.commit()
    conn.close()
    assert backend.engine.catch_up()

    records = backend.get_all_records()
    got = search_routes._filename_results_from_columns(
        backend, records, "aniversario", SearchOptions(top_k=5), None
    )
    assert [r.arquivo for r in got] == ["Aniversário.jpg"]
    assert folded == [1]


def test_favourites_are_found_by_id_in_gallery_order(library):
    import server
    from routers import records as record_routes

    db, backend = library
    conn = init_db(db)
    # Ties and items without a date, so the order's tie rule is exercised.
    conn.execute("UPDATE media SET file_mtime = 1700000000.0 WHERE id % 3 = 0")
    conn.execute("UPDATE media SET file_mtime = NULL WHERE id % 7 = 0")
    conn.commit()
    conn.close()
    assert backend.engine.catch_up()

    records = backend.get_all_records()
    hearts = frozenset(range(1, 301, 4)) | {9999}
    expected = [
        p for p in server._sorted_records(backend, "data", 0) if int(records.columns.db_id[p]) in hearts
    ]

    class NoFullOrder:
        def sorted_records(self, *args):
            raise AssertionError("favourites walked the whole gallery order")

    assert record_routes._favorite_positions(NoFullOrder(), backend, hearts) == expected


def test_a_persons_name_is_read_by_key(library):
    _db, backend = library
    conn = backend.engine.db.get_connection()
    conn.execute("INSERT INTO persons (id, name, created_at, updated_at) VALUES (5, 'alice', 'x', 'x')")
    conn.commit()
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        assert backend.person_name(5) == "alice"
        assert backend.person_name(6) is None
    finally:
        conn.set_trace_callback(None)
    assert not any("faces" in sql and "persons" in sql and "GROUP BY" in sql for sql in statements)


def test_known_sizes_use_the_size_index(tmp_path):
    from routers.sync import held_sizes

    conn = init_db(tmp_path / "sizes.db")
    conn.executemany(
        "INSERT INTO media (arquivo, caminho, file_size, content_hash) VALUES (?, ?, ?, ?)",
        [("IMG_0001.jpg", "/a", 10, "a" * 64), ("IMG_0002.jpg", "/b", 20, None), ("IMG_0003.jpg", "/c", 30, "c" * 64)],
    )
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        assert held_sizes(conn, {10, 20, 30, 40}) == {"known": [10, 30], "complete": True}
    finally:
        conn.set_trace_callback(None)
    for sql in statements:
        plan = " | ".join(str(row[-1]) for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", ()))
        assert "SCAN media" not in plan and "SCAN m " not in plan, f"{plan}\n  for: {sql}"

    conn.execute("INSERT INTO media (arquivo, caminho, file_size, content_hash) VALUES ('x', '/x', NULL, ?)", ("d" * 64,))
    assert held_sizes(conn, {10}) == {"known": [10], "complete": False}
    conn.close()


@pytest.mark.parametrize("today", ["2026-03-01", "2025-02-28", "2026-12-31", "2024-02-28"])
def test_on_this_day_compares_followed_days(library, today):
    import datetime as dt

    import numpy as np

    from core.features.memories import on_this_day
    from routers import records as record_routes

    db, backend = library
    conn = init_db(db)
    # A spread of past days, a leap day and an item without a date.
    for stamp in (dt.datetime(2020, 2, 29, 12), dt.datetime(2021, 3, 1, 9), dt.datetime(2019, 12, 31, 23)):
        conn.execute("INSERT INTO media (arquivo, caminho, file_mtime) VALUES ('x.jpg', '/x', ?)", (stamp.timestamp(),))
    conn.execute("INSERT INTO media (arquivo, caminho, file_mtime) VALUES ('y.jpg', '/y', NULL)")
    conn.commit()
    conn.close()
    assert backend.engine.catch_up()
    records = backend.get_all_records()
    day = dt.date.fromisoformat(today)
    mtimes = np.asarray(records.columns.file_mtime, dtype=np.float64)

    every = [(p, None if v != v else v) for p, v in enumerate(mtimes.tolist())]
    narrowed = [(p, None if mtimes[p] != mtimes[p] else float(mtimes[p]))
                for p in record_routes._same_day_positions(backend, day)]
    assert on_this_day(narrowed, day) == on_this_day(every, day)


@pytest.fixture()
def mixed(library):
    """The library with origins, hearts, ties and undated items."""
    db, backend = library
    conn = init_db(db)
    conn.execute("UPDATE media SET source_path = '/sdcard/DCIM/Camera/' || arquivo WHERE id % 5 = 0")
    conn.execute("UPDATE media SET source_path = '/sdcard/WhatsApp/Media/' || arquivo WHERE id % 11 = 0")
    conn.execute("UPDATE media SET file_mtime = 1700000000.0 WHERE id % 3 = 0")
    conn.execute("UPDATE media SET file_mtime = NULL WHERE id % 13 = 0")
    conn.execute("INSERT INTO media (arquivo, caminho, file_mtime) VALUES ('a.gif', '/g', 1.0), ('b.', '/b', 2.0)")
    conn.execute("CREATE TABLE IF NOT EXISTS favorites (meme_id INTEGER PRIMARY KEY, added_at TEXT NOT NULL)")
    conn.executemany("INSERT INTO favorites VALUES (?, 'x')", [(i,) for i in range(2, 300, 9)])
    conn.commit()
    conn.close()
    assert backend.engine.catch_up()
    return backend


@pytest.mark.parametrize("key", ["all", "camera", "screenshots", "videos", "audio", "whatsapp", "favorites", "gifs"])
def test_smart_album_masks_match_the_item_by_item_filter(mixed, key):
    import server
    from routers import records as record_routes

    newest_first = server._sorted_records(mixed, "data", 0)
    belongs = record_routes._album_filter(mixed, key)
    expected = [p for p in newest_first if belongs(p)]
    mask = record_routes._album_mask(mixed, key)

    assert record_routes.narrowed(newest_first, mask) == expected
    assert record_routes._newest_in(mixed, mask) == (expected[0] if expected else None)


@pytest.mark.parametrize("media_type", ["all", "image", "video", "audio", "gif"])
@pytest.mark.parametrize("sort", [("data", 0), ("nome", 1), ("importacao", 0)])
def test_filtered_gallery_and_timeline_match_the_walk(mixed, monkeypatch, media_type, sort):
    import datetime as dt

    import server
    from routers import records as record_routes

    options = SearchOptions(media_type=media_type)
    order = server._sorted_records(mixed, *sort)
    got = server._filter_records(order, mixed, options)
    monkeypatch.setattr(server, "_keep_mask", lambda *a, **k: None)
    assert got == server._filter_records(order, mixed, options)

    dated = server._filter_records(server._sorted_records(mixed, "data", 0), mixed, options)
    mtimes = mixed.get_all_records().columns.file_mtime
    walked: list[dict] = []
    for position in dated:
        value = float(mtimes[position])
        month = dt.datetime.fromtimestamp(value).strftime("%Y-%m") if value and value == value else "desconhecido"
        if not walked or walked[-1]["month"] != month:
            walked.append({"month": month, "count": 0, "offset": sum(b["count"] for b in walked)})
        walked[-1]["count"] += 1
    assert record_routes._month_runs(record_routes._day_numbers(mixed), dated) == walked


def test_source_albums_are_kept_until_an_origin_changes(mixed, monkeypatch):
    from core.features import smart_albums

    conn = mixed.engine.db.get_connection()
    first = smart_albums.source_album_ids(conn)
    reads = []
    original = smart_albums._read_source_album_ids
    monkeypatch.setattr(smart_albums, "_read_source_album_ids", lambda c: reads.append(1) or original(c))

    assert smart_albums.source_album_ids(conn) == first
    conn.execute("UPDATE media SET descricao_ia = 'x' WHERE id = 1")  # not an origin
    assert smart_albums.source_album_ids(conn) == first and not reads

    conn.execute("UPDATE media SET source_path = '/sdcard/Download/x.jpg' WHERE id = 1")
    # Only the changed item is read again, never the whole library.
    assert 1 in smart_albums.source_album_ids(conn)["downloads"] and not reads
    conn.execute("DELETE FROM media WHERE id = 1")
    assert 1 not in smart_albums.source_album_ids(conn)["downloads"] and not reads
    conn.commit()


def test_identity_duplicates_read_hashes_not_the_library(tmp_path, monkeypatch):
    import os

    import numpy as np

    from core.features import duplicates
    from tests.catalog import insert_media

    media = tmp_path / "media"
    media.mkdir()
    rng = np.random.default_rng(7)
    base = rng.standard_normal(8).astype(np.float32)
    other = rng.standard_normal(8).astype(np.float32)
    # (name, content hash, perceptual hash, vector, on disk)
    items = [
        ("IMG_0001.jpg", "a" * 64, "", base, True),
        ("IMG_0002.jpg", "a" * 64, "", base + 0.001, True),
        ("IMG_0003.jpg", "c" * 64, "ffff0000ffff0000", other, True),
        ("IMG_0004.jpg", "d" * 64, "ffff0000ffff0001", -other, True),
        ("IMG_0005.jpg", "a" * 64, "", base, False),
        ("IMG_0006.jpg", "e" * 64, "", rng.standard_normal(8).astype(np.float32), True),
        ("clip.mp4", "f" * 64, "ffff0000ffff0000", other, True),
    ] + [
        (f"IMG_1{n:03}.jpg", f"{n:064x}", "", rng.standard_normal(8).astype(np.float32), True)
        for n in range(40)
    ]
    db = tmp_path / "iris.db"
    conn = init_db(db)
    for name, content, phash, vector, on_disk in items:
        path = media / name
        if on_disk:
            path.write_bytes(b"x")
        insert_media(conn,
            "INSERT INTO media (arquivo, caminho, content_hash, perceptual_hash, embedding)"
            " VALUES (?, ?, ?, ?, ?)",
            (name, str(path), content, phash, vector.tobytes()),
        )
    conn.commit()
    conn.close()
    backend = LocalBackend(db_path=db, media_root=media, load_model=False)

    stats = []
    real_exists = os.path.exists
    monkeypatch.setattr(duplicates.os.path, "exists", lambda p: stats.append(p) or real_exists(p))
    got = duplicates.find_duplicate_groups(backend.engine, threshold=0.985, max_neighbors=12)
    checked = len(stats)
    monkeypatch.setattr(duplicates, "_identity_candidates", lambda *a: None)
    expected = duplicates.find_duplicate_groups(backend.engine, threshold=0.985, max_neighbors=12)

    def shape(groups):
        return [[(i.index, i.arquivo, round(i.score_to_anchor, 4)) for i in g.items] for g in groups]

    assert shape(got) == shape(expected)
    assert {item.arquivo for g in got for item in g.items} == {
        "IMG_0001.jpg", "IMG_0002.jpg", "IMG_0003.jpg", "IMG_0004.jpg"
    }
    # Only items that have a partner were looked for on disk.
    assert checked <= 6


def test_similar_pairs_are_compared_once_per_catalogue_state(tmp_path, monkeypatch):
    import numpy as np

    from core.features import duplicates
    from tests.catalog import insert_media

    media = tmp_path / "media"
    media.mkdir()
    rng = np.random.default_rng(3)
    base = rng.standard_normal(8).astype(np.float32)
    db = tmp_path / "iris.db"
    conn = init_db(db)
    vectors = [base, base + 0.01, base * 1.0001, rng.standard_normal(8).astype(np.float32)]
    hashes = ["a" * 64, "b" * 64, "a" * 64, "d" * 64]
    for n, (vector, content) in enumerate(zip(vectors, hashes, strict=True)):
        path = media / f"IMG_000{n}.jpg"
        path.write_bytes(b"x")
        insert_media(conn,
            "INSERT INTO media (arquivo, caminho, content_hash, embedding) VALUES (?, ?, ?, ?)",
            (path.name, str(path), content, vector.tobytes()),
        )
    conn.commit()
    conn.close()
    engine = LocalBackend(db_path=db, media_root=media, load_model=False).engine

    scans = []
    real = duplicates._similar_pairs_scan
    monkeypatch.setattr(duplicates, "_similar_pairs_scan", lambda *a: scans.append(1) or real(*a))
    first = duplicates.find_similar_pairs(engine, threshold=0.98)
    # 0-2 share a content hash: only the pairs it does not explain are shown.
    assert {(p.left_arquivo, p.right_arquivo) for p in first} == {
        ("IMG_0000.jpg", "IMG_0001.jpg"), ("IMG_0001.jpg", "IMG_0002.jpg")
    }
    assert duplicates.find_similar_pairs(engine, threshold=0.98) == first
    assert len(scans) == 1

    # A file that left the disk drops out without comparing again.
    (media / "IMG_0001.jpg").unlink()
    assert duplicates.find_similar_pairs(engine, threshold=0.98) == []
    assert len(scans) == 1


def test_ranking_similar_items_builds_records_for_results_only(tmp_path, built):
    """Thousands of candidates are ranked by their text alone; only the answer is built."""
    import numpy as np

    from core.catalog import media_vectors
    from core.search.search_engine import IrisEngine

    rng = np.random.default_rng(0)
    db = tmp_path / "iris.db"
    conn = init_db(db)
    for number in range(400):
        item_id = conn.execute(
            "INSERT INTO media (arquivo, caminho, descricao_ia) VALUES (?, ?, 'Visual: a red kite')",
            (f"IMG_{number:04}.jpg", f"/library/IMG_{number:04}.jpg"),
        ).lastrowid
        vectors = rng.standard_normal((2, 16)).astype(np.float32)
        media_vectors.store(conn, item_id, {"embedding": vectors[0].tobytes(), "desc_embedding": vectors[1].tobytes()})
    conn.commit()
    conn.close()
    engine = IrisEngine(db_path=db, media_root=tmp_path / "media", weights_path=tmp_path / "w.json", load_model=False)

    built.clear()
    results = engine.search_similar(0, SearchOptions(top_k=5))

    assert len(results) == 5
    assert len(built) <= 2 * len(results)


@pytest.mark.parametrize("other_has_vectors", [True, False])
def test_only_vectors_of_another_model_are_refused(tmp_path, other_has_vectors):
    import numpy as np

    from core.catalog import media_vectors
    from core.search.search_engine import IrisEngine

    db = tmp_path / "iris.db"
    conn = init_db(db)
    rng = np.random.default_rng(1)
    for number in range(20):
        item_id = conn.execute("INSERT INTO media (arquivo) VALUES (?)", (f"IMG_{number:04}.jpg",)).lastrowid
        media_vectors.store(conn, item_id, {"embedding": rng.standard_normal(16).astype(np.float32).tobytes()})
    conn.commit()
    conn.close()
    engine = IrisEngine(db_path=db, media_root=tmp_path / "media", weights_path=tmp_path / "w.json", load_model=False)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE media SET model_name = ?", (engine.model_name,))
    other = conn.execute("INSERT INTO media (arquivo, model_name) VALUES ('IMG_9999.jpg', 'other-model')").lastrowid
    if other_has_vectors:
        media_vectors.store(conn, other, {"embedding": rng.standard_normal(16).astype(np.float32).tobytes()})
    conn.commit()
    conn.close()

    engine = IrisEngine(db_path=db, media_root=tmp_path / "media", weights_path=tmp_path / "w.json", load_model=False)
    if other_has_vectors:
        with pytest.raises(ValueError, match="other-model"):
            engine.search_similar(0, SearchOptions(top_k=5))
    else:
        assert len(engine.search_similar(0, SearchOptions(top_k=5))) == 5
