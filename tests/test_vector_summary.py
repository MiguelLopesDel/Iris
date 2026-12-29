"""The vector summary: nearest items found exactly without reading every vector.

A search scans each sidecar's compact copy and reads exactly only the rows
whose score could still reach the best ones. The answer must be the full
scan's, through any mix of changes, and the score statistics the description
calibration needs must match the ones taken over the whole column.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pytest

from core.catalog import media_vectors
from core.catalog.indexer_db import init_db
from core.catalog.record_catalog import AlignedVectors
from core.library import read_cost
from core.search import vector_sidecar
from core.search.search_engine import IrisEngine

WIDTH = 32
ITEMS = 1500


def _clustered(rng: np.random.Generator, count: int) -> np.ndarray:
    """Vectors in a few clusters, like real embeddings, scaled unevenly."""
    centres = rng.standard_normal((12, WIDTH)).astype(np.float32)
    picks = rng.integers(0, len(centres), size=count)
    vectors = centres[picks] + 0.35 * rng.standard_normal((count, WIDTH)).astype(np.float32)
    return vectors * rng.uniform(0.5, 3.0, size=(count, 1)).astype(np.float32)


def _catalogue(tmp_path: Path, seed: int = 0) -> Path:
    rng = np.random.default_rng(seed)
    db = tmp_path / "iris.db"
    conn = init_db(db)
    images = _clustered(rng, ITEMS)
    texts = _clustered(rng, ITEMS)
    images[100:110] = images[99]  # identical vectors: ties at any cut
    for index in range(ITEMS):
        informative = index % 9 != 0
        conn.execute(
            "INSERT INTO media (arquivo, descricao_ia) VALUES (?, ?)",
            (f"IMG_{index:05}.jpg", "Visual: a red bicycle" if informative else ""),
        )
        vectors = {"desc_embedding": texts[index].tobytes()}
        if index % 13 != 0:  # some items have only a description
            vectors["embedding"] = images[index].tobytes()
        media_vectors.store(conn, index + 1, vectors)
    conn.commit()
    conn.close()
    return db


def _engine(tmp_path: Path, db: Path) -> IrisEngine:
    return IrisEngine(db_path=db, media_root=tmp_path / "media", weights_path=tmp_path / "w.json", load_model=False)


@pytest.fixture
def scan_through_the_summary(monkeypatch):
    """Use the summary even for a catalogue this small, and count the rows read exactly."""
    monkeypatch.setattr(AlignedVectors, "_scan_is_cheaper", lambda self, rows, limit: False)
    reread: list[int] = []
    original = AlignedVectors._best_of

    def counting(self, positions, rows, *args, **kwargs):
        reread.append(len(rows))
        return original(self, positions, rows, *args, **kwargs)

    monkeypatch.setattr(AlignedVectors, "_best_of", counting)
    return reread


def _unit(vector: np.ndarray) -> np.ndarray:
    return (vector / np.linalg.norm(vector)).astype(np.float32)


def _assert_full_scan_answer(matrix: AlignedVectors, query: np.ndarray, limit: int, mask=None) -> None:
    """The positions a full scan picks, allowing only float noise to reorder exact ties."""
    got = matrix.nearest(query, limit, mask)
    scores = matrix.scores(query)
    if mask is not None:
        scores = np.where(mask, scores, -np.inf)
    finite = np.flatnonzero(np.isfinite(scores))
    want = finite[np.lexsort((finite, -scores[finite]))][:limit]
    assert len(got) == len(want)
    np.testing.assert_allclose(scores[got], scores[want], atol=1e-5)
    if len(want):
        cut = scores[want[-1]]
        assert set(want[scores[want] > cut + 1e-5]) <= set(got.tolist())


def _check_engine(engine: IrisEngine, rng: np.random.Generator) -> None:
    for kind in ("image_matrix", "desc_matrix"):
        matrix = getattr(engine, kind)
        assert matrix.summary is not None
        for _ in range(12):
            query = _unit(rng.standard_normal(WIDTH).astype(np.float32))
            for limit in (1, 10, 200):
                _assert_full_scan_answer(matrix, query, limit)
            mask = rng.random(len(matrix)) < 0.3
            _assert_full_scan_answer(matrix, query, 25, mask)


def _check_moments(matrix: AlignedVectors, query: np.ndarray) -> None:
    scores = matrix.scores(query)[matrix.present].astype(np.float64)
    mean, std = matrix.score_moments(query)
    assert mean == pytest.approx(scores.mean(), abs=1e-5)
    assert std == pytest.approx(scores.std(), abs=1e-5)


def test_the_summary_finds_what_the_full_scan_finds_and_reads_little(tmp_path, scan_through_the_summary):
    engine = _engine(tmp_path, _catalogue(tmp_path))
    rng = np.random.default_rng(1)
    _check_engine(engine, rng)

    scan_through_the_summary.clear()
    query = engine.image_matrix[5] / np.linalg.norm(engine.image_matrix[5])
    engine.image_matrix.nearest(query.astype(np.float32), 10)
    assert scan_through_the_summary[0] < ITEMS * 0.2  # most rows decided from the summary alone


def test_score_statistics_come_from_the_sums(tmp_path):
    engine = _engine(tmp_path, _catalogue(tmp_path))
    rng = np.random.default_rng(2)
    for _ in range(5):
        query = _unit(rng.standard_normal(WIDTH).astype(np.float32))
        _check_moments(engine.image_matrix, query)
        _check_moments(engine.desc_matrix, query)  # informative descriptions only


def test_the_calibration_is_the_one_taken_over_the_whole_column(tmp_path, monkeypatch):
    monkeypatch.setattr("core.search.search_engine._CALIBRATION_MIN", 10)
    engine = _engine(tmp_path, _catalogue(tmp_path))
    query = _unit(np.random.default_rng(3).standard_normal(WIDTH).astype(np.float32)).reshape(1, -1)
    desc_scores = engine.desc_matrix.scores(query[0])[:50].astype(np.float32)
    from_sums = engine._on_image_scale(desc_scores.copy(), query)
    monkeypatch.setattr(engine, "_score_moments", lambda _query: None)
    from_scan = engine._on_image_scale(desc_scores.copy(), query)
    np.testing.assert_allclose(from_sums, from_scan, atol=1e-5)


def test_the_summary_follows_changes_in_place(tmp_path, scan_through_the_summary):
    db = _catalogue(tmp_path)
    engine = _engine(tmp_path, db)
    path = vector_sidecar.summary_path(db, "embedding")
    inode = path.stat().st_ino
    rng = np.random.default_rng(4)

    conn = init_db(db)
    changed = _clustered(rng, 40)
    for offset, item_id in enumerate(range(200, 240)):  # vectors replaced
        media_vectors.store(conn, item_id, {"embedding": changed[offset].tobytes()})
    conn.execute("DELETE FROM media WHERE id BETWEEN 300 AND 320")
    conn.execute("UPDATE media SET descricao_ia = '' WHERE id BETWEEN 400 AND 420")  # no longer counted
    conn.execute("UPDATE media SET descricao_ia = 'Visual: a green kite' WHERE id = 1")  # counted again
    for index, vector in enumerate(_clustered(rng, 30)):
        item_id = conn.execute(
            "INSERT INTO media (arquivo, descricao_ia) VALUES (?, 'Visual: a blue door')", (f"new_{index}.jpg",)
        ).lastrowid
        media_vectors.store(conn, item_id, {"embedding": vector.tobytes(), "desc_embedding": vector.tobytes()})
    conn.commit()
    conn.close()

    assert engine.catch_up()
    assert path.stat().st_ino == inode  # written into, not written whole
    _check_engine(engine, rng)
    for _ in range(3):
        query = _unit(rng.standard_normal(WIDTH).astype(np.float32))
        _check_moments(engine.image_matrix, query)
        _check_moments(engine.desc_matrix, query)

    # A fresh read of the same catalogue agrees.
    fresh = _engine(tmp_path, db)
    query = _unit(rng.standard_normal(WIDTH).astype(np.float32))
    np.testing.assert_array_equal(
        engine.records.columns.db_id[engine.image_matrix.nearest(query, 50)],
        fresh.records.columns.db_id[fresh.image_matrix.nearest(query, 50)],
    )


def test_a_change_after_the_sidecars_is_counted_from_memory(tmp_path):
    """Vectors written after the sidecars live in memory; the statistics include them."""
    db = _catalogue(tmp_path)
    engine = _engine(tmp_path, db)
    conn = sqlite3.connect(db)
    vector = np.random.default_rng(5).standard_normal(WIDTH).astype(np.float32)
    media_vectors.store(conn, 7, {"embedding": vector.tobytes()})
    conn.commit()
    conn.close()
    # Follow the catalogue without bringing the sidecars up to date first.
    original = vector_sidecar.refresh
    vector_sidecar.refresh = lambda *args, **kwargs: False
    try:
        assert engine.catch_up()
    finally:
        vector_sidecar.refresh = original
    assert len(engine.image_matrix.extra_positions)
    query = _unit(vector)
    _check_moments(engine.image_matrix, query)
    assert int(engine.records.columns.db_id[engine.image_matrix.nearest(query, 1)[0]]) == 7


def test_a_missing_or_stale_summary_is_not_used_and_is_written_again(tmp_path):
    db = _catalogue(tmp_path)
    _engine(tmp_path, db)
    path = vector_sidecar.summary_path(db, "desc_embedding")
    path.unlink()
    conn = sqlite3.connect(db)
    mapped = vector_sidecar.open_set(conn, db)
    assert mapped.columns["desc_embedding"].summary is None
    assert mapped.columns["embedding"].summary is not None

    # A summary whose token is not its sidecar's is ignored too.
    image = vector_sidecar.summary_path(db, "embedding")
    header = np.fromfile(image, dtype=vector_sidecar._SUMMARY_HEADER, count=1)
    header[0]["token"] += 1
    with image.open("r+b") as handle:
        handle.write(header.tobytes())
    assert vector_sidecar.open_set(conn, db).columns["embedding"].summary is None
    conn.close()

    engine = _engine(tmp_path, db)  # loading refreshes the sidecars
    assert path.exists()
    assert engine.image_matrix.summary is not None and engine.desc_matrix.summary is not None
    _check_engine(engine, np.random.default_rng(6))


def _assert_rows_in_their_nearest_region(db: Path) -> None:
    conn = sqlite3.connect(db)
    for column in ("embedding", "desc_embedding"):
        summary = vector_sidecar.open_set(conn, db).columns[column].summary
        assert summary is not None and summary.centres is not None and len(summary.centres) > 1
        region = np.asarray(summary.region)
        alive = np.isfinite(np.asarray(summary.bound))
        np.testing.assert_array_equal(region[~alive], -1)
        expected = vector_sidecar._assign(np.asarray(summary.codes), summary.scale, summary.centres)
        np.testing.assert_array_equal(region[alive], expected[alive])
    conn.close()


def test_every_row_sits_in_its_nearest_region_after_a_build_and_after_changes(tmp_path):
    db = _catalogue(tmp_path)
    engine = _engine(tmp_path, db)
    _assert_rows_in_their_nearest_region(db)

    conn = init_db(db)
    rng = np.random.default_rng(7)
    for item_id in range(50, 80):
        media_vectors.store(conn, item_id, {"embedding": _clustered(rng, 1)[0].tobytes()})
    conn.execute("DELETE FROM media WHERE id BETWEEN 90 AND 95")
    conn.commit()
    conn.close()
    assert engine.catch_up()
    _assert_rows_in_their_nearest_region(db)


def test_a_first_answer_reads_only_the_nearest_regions(tmp_path, monkeypatch):
    monkeypatch.setattr(AlignedVectors, "_scan_is_cheaper", lambda self, rows, limit: False)
    engine = _engine(tmp_path, _catalogue(tmp_path))
    matrix = engine.image_matrix
    rng = np.random.default_rng(8)
    rows_of = matrix._row_positions()
    for _ in range(10):
        query = _unit(rng.standard_normal(WIDTH).astype(np.float32))
        region_rows = matrix.summary.nearest_regions(query, 0.2)
        assert 0 < len(region_rows) < len(matrix)
        got = matrix.nearest_first(query, 25, share=0.2)
        assert set(got.tolist()) <= set(rows_of[region_rows].tolist())
        mask = rng.random(len(matrix)) < 0.5
        assert mask[matrix.nearest_first(query, 25, mask, share=0.2)].all()


def test_a_first_answer_over_every_region_is_the_exact_one(tmp_path, monkeypatch):
    """Read whole, the approximate ranking puts each item's own vector first."""
    monkeypatch.setattr(AlignedVectors, "_scan_is_cheaper", lambda self, rows, limit: False)
    engine = _engine(tmp_path, _catalogue(tmp_path))
    matrix = engine.image_matrix
    for position in (1, 5, 200, 777):
        query = _unit(np.asarray(matrix[position], dtype=np.float32))
        assert matrix.nearest_first(query, 1, share=1.0)[0] == matrix.nearest(query, 1)[0] == position


def test_a_direct_scan_scores_the_mapped_rows_where_they_are(tmp_path, monkeypatch):
    """Scoring most of the file must not copy it, and must find what the gathered copy finds."""
    db = _catalogue(tmp_path)  # every 13th item has no image vector: the rows are not one run
    matrix = _engine(tmp_path, db).image_matrix
    query = _unit(np.asarray(matrix.base[7], dtype=np.float32))
    rows = matrix._base_rows[matrix.present[matrix._base_positions]]
    gathered = (np.asarray(matrix.base[np.sort(rows)], dtype=np.float32) @ query) / matrix.base_norms[np.sort(rows)]

    def no_copy(self, rows):
        raise AssertionError(f"gathered {len(rows)} rows into a copy")

    monkeypatch.setattr(AlignedVectors, "_take", no_copy)
    # On a busy machine a call measures slower than a short run of rows, which
    # is then rightly gathered: not what is tested here.
    monkeypatch.setattr(read_cost, "product_call_seconds", lambda *_: 0.0)
    shuffled = np.random.default_rng(1).permutation(rows)
    np.testing.assert_allclose(matrix._exact(np.sort(rows), query), gathered, rtol=0, atol=1e-6)
    np.testing.assert_allclose(
        matrix._exact(shuffled, query), gathered[np.argsort(np.argsort(shuffled))], rtol=0, atol=1e-6
    )
    # The direct scan itself, whichever way the measured costs would choose here.
    monkeypatch.setattr(AlignedVectors, "_scan_is_cheaper", lambda self, rows, limit: True)
    for limit in (1, 10, 200):
        _assert_full_scan_answer(matrix, query, limit)
