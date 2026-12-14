"""Values derived from the catalogue follow its changes instead of being worked out again.

After a catch-up, the gallery's orders, the counts by extension, the paths
/media/ may serve and the missing files are carried along the step that made
the new catalogue state, working out only the items that came in or changed.
Carried along any mix of changes, each must equal the same value worked out
from the whole catalogue.
"""

from __future__ import annotations

import os
import random
import sqlite3
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import server
from core.catalog import catalog_views
from core.catalog.catalog_views import CatalogStep, PositionOrder, steps_from
from core.catalog.indexer_db import init_db
from core.catalog.record_catalog import IdPositions
from core.search.search_engine import IrisEngine
from routers import records as record_routes

SORTS = ("data", "nome", "tamanho", "tipo", "importacao")
NAMES = ("IMG_0001.jpg", "img_0002.JPG", "clip.mp4", "Nota.png", "song.mp3", "semextensao", "b.jpg")


def _engine(tmp_path: Path, db: Path) -> IrisEngine:
    return IrisEngine(db_path=db, media_root=tmp_path / "media", weights_path=tmp_path / "w.json", load_model=False)


def _insert(conn, rng: random.Random, item_id: int | None = None) -> None:
    name = rng.choice(NAMES)
    mtime = rng.choice((None, 1_700_000_000.0, 1_700_000_100.0, 1_600_000_000.0))
    size = rng.choice((-1, 0, 10, 10, 2048))
    conn.execute(
        "INSERT INTO media (id, arquivo, caminho, file_mtime, file_size) VALUES (?, ?, ?, ?, ?)",
        (item_id, name, f"/library/{rng.randrange(10**6)}-{name}", mtime, size),
    )


def _expected_order(records, sort_by: str, asc: int) -> list[int]:
    """What sorting the whole catalogue gives (a stable sort of positions)."""
    columns = records.columns

    def key(index: int):
        if sort_by == "nome":
            return str(columns.arquivo[index]).lower()
        if sort_by == "data":
            value = float(columns.file_mtime[index])
            return 0.0 if value != value else value
        if sort_by == "tamanho":
            return max(int(columns.file_size[index]), 0)
        if sort_by == "tipo":
            return os.path.splitext(str(columns.arquivo[index]))[1].lower()
        return int(columns.db_id[index]) or index

    return sorted(range(len(records)), key=key, reverse=not asc)


def _expected_timeline(records) -> list[dict]:
    """The timeline walked over the newest-first order, as the endpoint used to."""
    buckets: list[dict] = []
    for position in _expected_order(records, "data", 0):
        value = float(records.columns.file_mtime[position])
        month = record_routes._month_of(None if value != value else value)
        if not buckets or buckets[-1]["month"] != month:
            buckets.append({"month": month, "count": 0, "offset": sum(b["count"] for b in buckets)})
        buckets[-1]["count"] += 1
    return buckets


def _expected_extensions(records) -> Counter:
    counts: Counter = Counter()
    for name in records.columns.arquivo:
        extension = os.path.splitext(str(name))[1].lower()
        counts[(extension if extension != "." else "") or "(sem extensão)"] += 1
    return counts


@pytest.fixture
def library(tmp_path):
    db = tmp_path / "iris.db"
    conn = init_db(db)
    rng = random.Random(7)
    for _ in range(40):
        _insert(conn, rng)
    conn.commit()
    engine = _engine(tmp_path, db)
    backend = SimpleNamespace(engine=engine, get_all_records=lambda: engine.records)
    server._invalidate_view_caches()
    yield SimpleNamespace(db=db, conn=conn, engine=engine, backend=backend, rng=rng)
    server._invalidate_view_caches()
    conn.close()


def _change_something(library) -> None:
    conn, rng = library.conn, library.rng
    for _ in range(rng.randint(1, 4)):
        ids = [row[0] for row in conn.execute("SELECT id FROM media")]
        action = rng.choice(("insert", "rename", "touch", "delete", "restore"))
        if action == "insert":
            _insert(conn, rng)
        elif action == "rename" and ids:
            conn.execute("UPDATE media SET arquivo = ? WHERE id = ?", (rng.choice(NAMES), rng.choice(ids)))
        elif action == "touch" and ids:
            conn.execute(
                "UPDATE media SET file_mtime = ?, file_size = ? WHERE id = ?",
                (rng.choice((None, 1_700_000_000.0, 1_800_000_000.0)), rng.choice((0, 10, 99)), rng.choice(ids)),
            )
        elif action == "delete" and len(ids) > 5:
            gone = rng.choice(ids)
            conn.execute("DELETE FROM media WHERE id = ?", (gone,))
        elif action == "restore":
            # Back from the trash: an old id, so it lands between the others.
            free = sorted(set(range(1, max(ids, default=1))) - set(ids))
            if free:
                _insert(conn, rng, rng.choice(free))
    conn.commit()


def test_followed_views_equal_views_worked_out_from_the_whole_catalogue(library, monkeypatch):
    backend, engine = library.backend, library.engine
    for sort_by in SORTS:
        for asc in (0, 1):
            server._sorted_records(backend, sort_by, asc)
    server._extension_counts(backend)

    builds: list[str] = []
    original = PositionOrder.build.__func__
    monkeypatch.setattr(
        PositionOrder, "build", classmethod(lambda cls, *a, **k: builds.append("order") or original(cls, *a, **k))
    )

    asked = random.Random(3)
    for _ in range(60):
        _change_something(library)
        if not engine.catch_up():
            continue  # the draw changed nothing
        assert engine.records.step is not None
        if asked.random() < 0.4:
            continue  # left for a later request, which follows several steps at once
        records = engine.records
        for sort_by in SORTS:
            for asc in (0, 1):
                assert list(server._sorted_records(backend, sort_by, asc)) == _expected_order(records, sort_by, asc), (
                    sort_by,
                    asc,
                )
        assert server._extension_counts(backend) == _expected_extensions(records)
        assert record_routes._month_buckets(backend) == _expected_timeline(records)

    assert builds == []  # every order followed the steps


def test_views_follow_several_steps_they_were_not_asked_about(library, monkeypatch):
    backend, engine = library.backend, library.engine
    server._sorted_records(backend, "data", 0)
    for _ in range(5):
        _change_something(library)
        engine.catch_up()
    builds: list[str] = []
    original = PositionOrder.build.__func__
    monkeypatch.setattr(
        PositionOrder, "build", classmethod(lambda cls, *a, **k: builds.append("order") or original(cls, *a, **k))
    )

    assert list(server._sorted_records(backend, "data", 0)) == _expected_order(engine.records, "data", 0)
    assert builds == []


def test_the_media_allow_list_lets_go_of_items_that_left(library):
    backend, engine, conn = library.backend, library.engine, library.conn
    server._get_backend, previous = (lambda: backend), server._get_backend
    try:
        row = conn.execute("SELECT id FROM media ORDER BY id LIMIT 1").fetchone()
        position = engine.records.id_positions[row[0]]
        before = engine.records.columns.resolved_path[position]
        key = server._media_path_key(before, os.getcwd()) if before else None
        assert key is None or key in server._allowed_media_paths()

        conn.execute("DELETE FROM media WHERE id = ?", (row[0],))
        conn.execute("INSERT INTO media (arquivo, caminho) VALUES ('new.jpg', '/library/new.jpg')")
        conn.commit()
        assert engine.catch_up()

        allowed = server._allowed_media_paths()
        records = engine.records
        expected = Counter(
            server._media_path_key(path, os.getcwd())
            for path in (records.columns.resolved_path[i] for i in range(len(records)))
            if path
        )
        assert len(allowed) == sum(expected.values())
        assert all(path in allowed for path in expected)
        if key is not None and key not in expected:
            assert key not in allowed
    finally:
        server._get_backend = previous


def test_missing_files_are_checked_again_only_for_new_items(library, monkeypatch):
    backend, engine, conn = library.backend, library.engine, library.conn
    total = len(engine.records)
    assert server._missing_count(backend, total) == total  # none of the synthetic files exists
    checked: list[str] = []
    real_exists = os.path.exists
    monkeypatch.setattr(server.os.path, "exists", lambda path: checked.append(path) or real_exists(path))

    conn.execute("INSERT INTO media (arquivo, caminho) VALUES ('new.jpg', '/library/new.jpg')")
    conn.commit()
    assert engine.catch_up()

    assert server._missing_count(backend, total + 1) == total + 1
    assert len(checked) <= 1


def test_the_import_order_of_an_id_ordered_catalogue_needs_no_sort(library):
    records = library.engine.records
    assert isinstance(records.id_positions, IdPositions)
    newest = server._sorted_records(library.backend, "importacao", 0)
    assert isinstance(newest, range)
    assert list(newest) == _expected_order(records, "importacao", 0)


def test_id_positions_find_items_by_binary_search():
    positions = IdPositions(np.array([2, 5, 9, 40], dtype=np.int64))
    assert positions.get(9) == 2
    assert positions.get(3) is None and 3 not in positions
    assert positions[40] == 3
    assert list(positions) == [2, 5, 9, 40] and len(positions) == 4
    assert positions.positions([40, 1, 2]).tolist() == [3, -1, 0]
    with pytest.raises(KeyError):
        positions[7]


def _step(base: int, previous=None) -> CatalogStep:
    return CatalogStep(
        base, base + 1, 3, 3, None, np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
    ).with_previous(previous)


def test_a_catalogue_keeps_a_bounded_chain_of_steps():
    step = None
    for version in range(1, 40):
        step = _step(version, step)
    records = SimpleNamespace(step=step, version=step.version)

    assert [s.base_version for s in steps_from(records, 37)] == [37, 38, 39]
    assert steps_from(records, 39 - catalog_views.MAX_STEPS) is None  # further back than kept
    assert steps_from(records, 39 - catalog_views.MAX_STEPS + 1) is not None
    assert steps_from(SimpleNamespace(step=None, version=5), 4) is None


def test_a_catalogue_read_whole_again_starts_the_views_over(library, monkeypatch):
    from core.search import search_engine

    backend, engine, conn = library.backend, library.engine, library.conn
    server._sorted_records(backend, "nome", 1)
    monkeypatch.setattr(search_engine, "_FOLLOW_MIN", 1)
    conn.execute("UPDATE media SET tags = 'all'")
    conn.commit()

    assert engine.catch_up()
    assert engine.records.step is None
    assert list(server._sorted_records(backend, "nome", 1)) == _expected_order(engine.records, "nome", 1)


def test_the_fingerprint_coverage_follows_changes(library):
    backend, engine, conn = library.backend, library.engine, library.conn
    conn.execute("UPDATE media SET perceptual_hash = 'ff00' WHERE id % 3 = 0")
    conn.execute("UPDATE media SET perceptual_hash = '' WHERE id % 3 = 1")
    conn.commit()
    engine.catch_up()
    server._fingerprint_coverage(backend)

    conn.execute("UPDATE media SET perceptual_hash = 'abcd' WHERE id = (SELECT MIN(id) FROM media WHERE perceptual_hash IS NULL)")
    conn.execute("INSERT INTO media (arquivo) VALUES ('new.jpg')")
    conn.commit()
    assert engine.catch_up()

    expected = dict(
        conn.execute(
            "SELECT CASE WHEN perceptual_hash IS NULL THEN 'pending' WHEN perceptual_hash = '' THEN 'unavailable'"
            " ELSE 'evaluated' END, COUNT(*) FROM media GROUP BY 1"
        ).fetchall()
    )
    coverage = server._fingerprint_coverage(backend)
    assert coverage["total"] == sum(expected.values())
    for state in ("evaluated", "unavailable", "pending"):
        assert coverage["phash"][state] == expected.get(state, 0)


def test_a_new_backend_for_the_same_library_does_not_reuse_its_views(library, tmp_path):
    backend = library.backend
    first = list(server._sorted_records(backend, "nome", 1))
    library.conn.execute("INSERT INTO media (arquivo) VALUES ('aaa.jpg')")
    library.conn.commit()
    engine = _engine(tmp_path, library.db)
    other = SimpleNamespace(engine=engine, get_all_records=lambda: engine.records)

    listed = list(server._sorted_records(other, "nome", 1))
    assert len(listed) == len(first) + 1
    assert listed == _expected_order(engine.records, "nome", 1)


def test_nothing_is_derived_from_a_catalogue_that_is_not_followed():
    """A legacy list of records is worked out whole, once per backend."""
    records = [
        SimpleNamespace(arquivo=name, db_id=i + 1, index=i, file_mtime=None, file_size=0, resolved_path=None)
        for i, name in enumerate(("b.jpg", "a.png"))
    ]
    calls: list[int] = []
    backend = SimpleNamespace(get_all_records=lambda: calls.append(1) or records)
    server._invalidate_view_caches()

    assert list(server._sorted_records(backend, "nome", 1)) == [1, 0]
    assert list(server._sorted_records(backend, "nome", 1)) == [1, 0]
    assert server._extension_counts(backend) == {".jpg": 1, ".png": 1}
    assert len(calls) <= 2
    server._invalidate_view_caches()


def test_sqlite_has_the_rows_the_fixture_wrote(library):
    """Guards the fixture: a schema change must not leave these tests checking nothing."""
    assert library.conn.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 40
    assert len(library.engine.records) == 40
    assert isinstance(library.conn, sqlite3.Connection)


def test_document_kinds_classify_only_the_items_that_came_in(library, monkeypatch):
    from core.indexing import documents
    from routers import records as record_routes

    backend, engine, conn = library.backend, library.engine, library.conn
    conn.execute(
        "UPDATE media SET texto_extraido = 'Comprovante de transferência Pix  R$ 10,00'"
        " WHERE id = (SELECT MIN(id) FROM media)"
    )
    conn.commit()
    engine.catch_up()
    labels = record_routes._document_kinds(backend)
    assert sorted(label for label in labels.labels.tolist() if label) == ["comprovantes"]

    classified: list[int] = []
    original = documents.classify
    monkeypatch.setattr(
        documents, "classify", lambda vectors, present, prompts, texts: classified.append(
            len(vectors) if vectors is not None else len(texts)
        ) or original(vectors, present, prompts, texts)
    )
    conn.execute(
        "INSERT INTO media (arquivo, texto_extraido) VALUES ('nota.jpg', 'DANFE NFC-e consumidor')"
    )
    conn.commit()
    assert engine.catch_up()

    labels = record_routes._document_kinds(backend)
    assert sorted(label for label in labels.labels.tolist() if label) == ["comprovantes", "notas"]
    assert classified == [1]
    newest = record_routes._documents_newest_first(None, backend, "notas")
    assert [int(engine.records.columns.db_id[p]) for p in newest] == [
        conn.execute("SELECT MAX(id) FROM media").fetchone()[0]
    ]


def test_packed_texts_follow_moves_departures_and_arrivals():
    def texts_of(records, positions):
        return [records[p] for p in np.asarray(positions).tolist()]

    old = ["alpha", "beta", "", "gama ção", "delta", "eps"]
    texts = catalog_views.PositionTexts.build(old, texts_of, chunk=4)
    assert [texts.text_at(p) for p in range(len(old))] == old
    assert texts.containing(["a"]).tolist() == [0, 1, 3, 4]
    assert texts.containing(["ção", "eps"]).tolist() == [3, 5]
    assert texts.containing(["ae"]).tolist() == []  # never across two texts

    # "beta" left, "delta" changed, two items came in at the end.
    moved = np.array([0, -1, 1, 2, -1, 4], dtype=np.int64)
    new = ["alpha", "", "gama ção", "DELTA", "eps", "zeta", "eta"]
    step = CatalogStep(
        1, 2, len(old), len(new), moved,
        np.array([1, 4], dtype=np.int64), np.array([3, 5, 6], dtype=np.int64),
    )
    followed = texts.advance(step, new, texts_of)
    assert [followed.text_at(p) for p in range(len(new))] == new
    assert followed.buffer == catalog_views.PositionTexts.build(new, texts_of).buffer
    assert followed.containing(["eta"]).tolist() == [5, 6]
    assert [texts.text_at(p) for p in range(len(old))] == old  # the old value is untouched
