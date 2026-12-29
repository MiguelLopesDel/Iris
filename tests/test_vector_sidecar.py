import sqlite3
from pathlib import Path

import numpy as np
import pytest

from core.catalog import media_vectors
from core.catalog.indexer_db import init_db
from core.catalog.record_catalog import AlignedVectors
from core.library import read_cost
from core.search import vector_sidecar


def test_catalogue_profile_agrees_with_the_per_column_queries():
    """One pass replaces four scans; it must reach the same numbers."""
    import sqlite3

    import numpy as np

    from core.search import vector_sidecar
    from tests.catalog import insert_media_many, vectors_table

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT)")
    vectors_table(conn)
    wide = np.ones(8, dtype=np.float32).tobytes()
    narrow = np.ones(4, dtype=np.float32).tobytes()
    rows = [
        (wide, wide), (wide, None), (wide, narrow), (narrow, narrow),
        (None, None), (b"abc", wide), (b"", None),
    ]
    insert_media_many(
        conn, "INSERT INTO media (arquivo, embedding, desc_embedding) VALUES ('x', ?, ?)", rows
    )

    profile = vector_sidecar.catalogue_profile(conn)

    def count(where):
        return conn.execute(f"SELECT COUNT(*) FROM media_vectors WHERE {where}").fetchone()[0]

    assert profile.records == conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]
    assert profile.embedded == count("embedding IS NOT NULL")
    assert profile.described == count("desc_embedding IS NOT NULL")
    assert profile.image_width == vector_sidecar.dominant_width(conn, "embedding") == 8
    assert profile.desc_width == vector_sidecar.dominant_width(conn, "desc_embedding")


# -- float16 sidecars ------------------------------------------------------------

F16_WIDTH = 32


def _random_catalogue(tmp_path: Path, rows: int, seed: int = 0) -> tuple[Path, np.ndarray]:
    """A catalogue of random float32 vectors (most not representable in float16), and the vectors."""
    rng = np.random.default_rng(seed)
    vectors = rng.standard_normal((rows, F16_WIDTH)).astype(np.float32)
    db = tmp_path / "iris.db"
    conn = init_db(db)
    for index in range(rows):
        conn.execute("INSERT INTO media (arquivo, descricao_ia) VALUES (?, 'Visual: a red bicycle')",
                     (f"IMG_{index:04}.jpg",))
    media_vectors.store_many(conn, [
        (index + 1, {"embedding": vectors[index].tobytes(), "desc_embedding": vectors[index].tobytes()})
        for index in range(rows)
    ])
    conn.commit()
    conn.close()
    return db, vectors


@pytest.fixture
def float16_files(monkeypatch):
    """Files written whole as float16, whatever this machine would choose (see _vector_dtype)."""
    monkeypatch.setattr(vector_sidecar, "_vector_dtype", lambda db_path, rows, widths: np.dtype("<f2"))


def _vectors_region(path: Path, layout) -> bytes:
    with path.open("rb") as handle:
        handle.seek(layout.vectors)
        return handle.read(layout.norms - layout.vectors)


def test_sidecars_hold_float16_vectors_with_float32_norms_of_the_catalogue(tmp_path, float16_files):
    db, vectors = _random_catalogue(tmp_path, 50)
    assert vector_sidecar.refresh(db)
    conn = sqlite3.connect(db)
    mapped = vector_sidecar.open_set(conn, db)
    column = mapped.columns["embedding"]
    assert column.vectors.dtype == np.float16
    np.testing.assert_array_equal(column.vectors, vectors.astype(np.float16))
    # The norms are the float32 vectors', not the rounded ones'.
    assert column.norms.dtype == np.float32
    np.testing.assert_allclose(column.norms, np.linalg.norm(vectors, axis=1), rtol=1e-6)

    path = vector_sidecar.sidecar_path(db, "embedding")
    header = vector_sidecar._read_header(path)
    assert bytes(header["magic"]) == b"IRISVEC5"
    layout = vector_sidecar._vector_layout(header)
    # Half the bytes float32 rows took, for the same capacity.
    assert len(_vectors_region(path, layout)) == int(header["capacity"]) * F16_WIDTH * 2
    assert path.stat().st_size == layout.size
    conn.close()


def test_float32_files_are_read_as_they_are_and_updates_keep_their_type(tmp_path, monkeypatch):
    # IRISVEC4 (float32) is the format float16 files sit beside: a library whose
    # files are float32 keeps them, and an update in place never changes the type.
    monkeypatch.setattr(vector_sidecar, "_vector_dtype", lambda db_path, rows, widths: np.dtype("<f4"))
    db, vectors = _random_catalogue(tmp_path, 20)
    assert vector_sidecar.refresh(db)
    path = vector_sidecar.sidecar_path(db, "embedding")
    assert bytes(vector_sidecar._read_header(path)["magic"]) == b"IRISVEC4"
    conn = sqlite3.connect(db)
    mapped = vector_sidecar.open_set(conn, db)
    assert mapped.columns["embedding"].vectors.dtype == np.float32
    np.testing.assert_array_equal(mapped.columns["embedding"].vectors, vectors)

    monkeypatch.setattr(vector_sidecar, "_vector_dtype", lambda db_path, rows, widths: np.dtype("<f2"))
    monkeypatch.setattr(vector_sidecar, "build", lambda conn, path: pytest.fail("written whole"))
    changed = np.random.default_rng(9).standard_normal(F16_WIDTH).astype(np.float32)
    media_vectors.store(conn, 3, {"embedding": changed.tobytes()})
    conn.commit()
    assert vector_sidecar.refresh(db, conn)
    mapped = vector_sidecar.open_set(conn, db)
    assert mapped.columns["embedding"].vectors.dtype == np.float32
    np.testing.assert_array_equal(mapped.columns["embedding"].vectors[2], changed)
    conn.close()


def _choice(monkeypatch, *, disk: read_cost.DiskProfile, available: int | None, widening: float):
    """The type chosen for 1000 rows of width 8, on ``disk``, with ``available`` bytes of memory,
    float16 rows scored ``widening`` times slower than float32 ones."""
    monkeypatch.setattr(read_cost, "profile_for", lambda path: disk)
    monkeypatch.setattr(read_cost, "available_memory_bytes", lambda: available)
    monkeypatch.setattr(
        read_cost, "cpu_bytes_per_second",
        lambda width, dtype=np.float32: 1e9 / (widening if np.dtype(dtype).itemsize == 2 else 1.0),
    )
    return vector_sidecar._vector_dtype(Path("iris.db"), 1000, {"embedding": 8, "desc_embedding": 8})


HARD_DISK = read_cost.DiskProfile(seek_seconds=0.01, bytes_per_second=1e6)


def test_files_that_stay_in_memory_are_float32(monkeypatch):
    # Read from memory, a scan pays only the CPU, where float32 is faster.
    assert _choice(monkeypatch, disk=HARD_DISK, available=10**9, widening=7.0) == np.float32
    assert _choice(monkeypatch, disk=read_cost.MEMORY, available=0, widening=7.0) == np.float32


def test_files_read_from_a_slow_disk_are_float16(monkeypatch):
    # No room to keep them: every scan reads them from disk, and half the bytes win.
    assert _choice(monkeypatch, disk=HARD_DISK, available=0, widening=7.0) == np.float16
    assert _choice(monkeypatch, disk=HARD_DISK, available=None, widening=7.0) == np.float16


def test_float16_is_chosen_only_where_it_costs_less(monkeypatch):
    # The rates are bytes of stored rows per second: float16 rows consumed at half
    # float32's byte rate take the same time, a tie, which keeps float32.
    assert _choice(monkeypatch, disk=read_cost.MEMORY, available=0, widening=1.5) == np.float16
    assert _choice(monkeypatch, disk=read_cost.MEMORY, available=0, widening=2.0) == np.float32


def test_a_change_followed_in_place_is_written_as_float16(tmp_path, monkeypatch, float16_files):
    db, vectors = _random_catalogue(tmp_path, 10)
    assert vector_sidecar.refresh(db)
    monkeypatch.setattr(vector_sidecar, "build", lambda conn, path: pytest.fail("written whole"))
    rng = np.random.default_rng(5)
    changed = rng.standard_normal(F16_WIDTH).astype(np.float32)
    added = rng.standard_normal(F16_WIDTH).astype(np.float32)
    conn = sqlite3.connect(db)
    media_vectors.store(conn, 3, {"embedding": changed.tobytes()})  # written over
    conn.execute("INSERT INTO media (arquivo) VALUES ('IMG_0100.jpg')")
    media_vectors.store(conn, 11, {"embedding": added.tobytes()})  # appended
    conn.commit()
    assert vector_sidecar.refresh(db, conn)

    mapped = vector_sidecar.open_set(conn, db)
    image = mapped.columns["embedding"]
    assert image.vectors.dtype == np.float16
    np.testing.assert_array_equal(image.vectors[2], changed.astype(np.float16))
    np.testing.assert_array_equal(image.vectors[10], added.astype(np.float16))
    np.testing.assert_array_equal(image.vectors[0], vectors[0].astype(np.float16))  # left as it was
    np.testing.assert_allclose(image.norms[[2, 10]], np.linalg.norm([changed, added], axis=1), rtol=1e-6)
    # The summary codes what the file holds, so its bounds hold for the rows read.
    summary = image.summary
    assert summary is not None
    units = image.vectors[[2, 10]].astype(np.float32) / image.norms[[2, 10], None]
    for unit, row in zip(units, (2, 10), strict=True):
        approximate = summary.approximate_rows(unit, np.array([row]))[0]
        assert abs(approximate - float(unit @ unit)) <= summary.bound[row]
    conn.close()


def test_nearest_on_float16_sidecars_is_the_float32_answer_without_near_ties(tmp_path, monkeypatch, float16_files):
    from core.search.search_engine import IrisEngine

    db, vectors = _random_catalogue(tmp_path, 1500, seed=3)
    engine = IrisEngine(db_path=db, media_root=tmp_path / "media", weights_path=tmp_path / "w.json",
                        load_model=False)
    matrix = engine.image_matrix
    assert isinstance(matrix, AlignedVectors) and matrix.base.dtype == np.float16
    units = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
    rng = np.random.default_rng(4)
    limit, compared = 10, 0
    for _ in range(60):
        query = rng.standard_normal(F16_WIDTH).astype(np.float32)
        query /= np.linalg.norm(query)
        exact = units @ query
        order = np.argsort(-exact, kind="stable")
        gaps = -np.diff(exact[order[: limit + 1]])
        if gaps.min() <= 5e-4:  # a near-tie float16 may swap: not this test's question
            continue
        compared += 1
        for scan in (True, False):  # the direct scan, and the summary with exact rereads
            monkeypatch.setattr(AlignedVectors, "_scan_is_cheaper", lambda self, rows, k, scan=scan: scan)
            assert matrix.nearest(query, limit).tolist() == order[:limit].tolist()
        np.testing.assert_allclose(matrix.scores(query), exact, atol=2e-3)
    assert compared >= 10


def test_read_plans_count_the_bytes_of_float16_rows(tmp_path, monkeypatch):
    rows = np.random.default_rng(6).standard_normal((300, F16_WIDTH)).astype(np.float16)
    path = tmp_path / "base.vec"
    rows.tofile(path)
    base = np.memmap(path, dtype=np.float16, mode="r", shape=rows.shape)
    norms = np.linalg.norm(rows.astype(np.float32), axis=1).astype(np.float32)
    matrix = AlignedVectors(F16_WIDTH, np.ones(len(rows), dtype=bool), base=base, base_norms=norms)
    planned: list[tuple[np.ndarray, np.ndarray]] = []
    original = read_cost.plan

    def recording(starts, ends, *args):
        planned.append((np.asarray(starts), np.asarray(ends)))
        return original(starts, ends, *args)

    monkeypatch.setattr(read_cost, "plan", recording)
    asked = np.array([3, 40, 41, 299])
    matrix._plan(asked)
    starts, ends = planned[-1]
    assert starts.tolist() == (asked * F16_WIDTH * 2).tolist()
    assert (ends - starts).tolist() == [F16_WIDTH * 2] * len(asked)

    query = rows[40].astype(np.float32) / norms[40]
    expected = (rows[asked].astype(np.float32) @ query) / norms[asked]
    np.testing.assert_allclose(matrix._exact(asked, query), expected, rtol=0, atol=1e-5)


def test_narrow_rows_are_scored_a_block_at_a_time(monkeypatch):
    rng = np.random.default_rng(7)
    matrix = rng.standard_normal((1000, F16_WIDTH)).astype(np.float16)
    other = rng.standard_normal((F16_WIDTH, 3)).astype(np.float32)
    widened: list[int] = []
    original = np.copyto

    def counting(dst, src, *args, **kwargs):
        widened.append(len(src))
        return original(dst, src, *args, **kwargs)

    monkeypatch.setattr(read_cost, "_loaded_torch", lambda: None)  # the numpy way
    monkeypatch.setattr(read_cost, "block_rows", lambda width: 64)
    monkeypatch.setattr(read_cost.np, "copyto", counting)
    got = read_cost.scored_product(matrix, other)
    monkeypatch.undo()
    assert max(widened) == 64 and sum(widened) == len(matrix)
    np.testing.assert_allclose(got, matrix.astype(np.float32) @ other, rtol=0, atol=1e-5)
    assert read_cost.scored_product(matrix[:0], other).shape == (0, 3)


def _float16_map(tmp_path: Path, rows: int, width: int, seed: int) -> np.memmap:
    values = np.random.default_rng(seed).standard_normal((rows, width)).astype(np.float16)
    path = tmp_path / "rows.vec"
    values.tofile(path)
    return np.memmap(path, dtype=np.float16, mode="r", shape=values.shape)


@pytest.mark.parametrize("columns", [(), (3,)])
def test_torch_and_numpy_score_float16_rows_alike(tmp_path, monkeypatch, columns):
    torch = pytest.importorskip("torch")
    matrix = _float16_map(tmp_path, 1000, 48, seed=8)
    other = np.random.default_rng(9).standard_normal((48, *columns)).astype(np.float32)
    monkeypatch.setattr(read_cost, "block_rows", lambda width: 37)  # several blocks, the last one short
    monkeypatch.setattr(read_cost, "_loaded_torch", lambda: None)
    by_numpy = read_cost.scored_product(matrix, other)
    widened_numpy = read_cost.widened(matrix[5:90])
    monkeypatch.setattr(read_cost, "_loaded_torch", lambda: torch)
    by_torch = read_cost.scored_product(matrix, other)
    np.testing.assert_allclose(by_torch, by_numpy, rtol=0, atol=1e-4)
    np.testing.assert_array_equal(read_cost.widened(matrix[5:90]), widened_numpy)
    np.testing.assert_allclose(by_numpy, matrix.astype(np.float32) @ other, rtol=0, atol=1e-4)


def test_scoring_never_imports_torch_itself():
    import subprocess
    import sys

    code = (
        "import sys, numpy as np\n"
        "from core.library import read_cost\n"
        "assert 'torch' not in sys.modules\n"
        "read_cost.scored_product(np.ones((10, 4), np.float16), np.ones(4, np.float32))\n"
        "read_cost.widened(np.ones((3, 4), np.float16))\n"
        "read_cost.cpu_bytes_per_second(4, np.float16)\n"
        "assert 'torch' not in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).resolve().parents[1])


@pytest.mark.parametrize("batch", [40, 7])
def test_a_small_library_keeps_its_vectors_when_it_moves_to_a_wider_model(tmp_path, batch):
    db, _ = _random_catalogue(tmp_path, 40)
    assert vector_sidecar.refresh(db)
    wide = np.random.default_rng(1).standard_normal((40, F16_WIDTH * 2)).astype(np.float32)

    conn = sqlite3.connect(db)
    for start in range(0, 40, batch):
        media_vectors.store_many(conn, [
            (index + 1, {"embedding": wide[index].tobytes(), "desc_embedding": wide[index].tobytes()})
            for index in range(start, min(40, start + batch))
        ])
        conn.commit()
        assert vector_sidecar.refresh(db)

    for column in vector_sidecar.open_set(conn, db).columns.values():
        assert column.vectors.shape == (40, F16_WIDTH * 2)
        np.testing.assert_allclose(column.vectors, wide, atol=1e-2)
    conn.close()


def test_one_vector_of_another_width_does_not_rewrite_the_files(tmp_path, monkeypatch):
    db, vectors = _random_catalogue(tmp_path, 40)
    assert vector_sidecar.refresh(db)
    conn = sqlite3.connect(db)
    media_vectors.store_many(conn, [(5, {"embedding": b"\x00" * 8, "desc_embedding": b"\x00" * 8})])
    conn.commit()

    monkeypatch.setattr(vector_sidecar, "build", lambda *args: pytest.fail("rewrote every vector"))
    assert vector_sidecar.refresh(db)
    conn.close()


def test_files_an_older_version_emptied_are_written_again(tmp_path):
    db, vectors = _random_catalogue(tmp_path, 40)
    assert vector_sidecar.refresh(db)
    # Up to date by their change number, and without one usable row.
    for column in vector_sidecar.COLUMNS:
        path = vector_sidecar.sidecar_path(db, column)
        header = vector_sidecar._headers(db)[column]
        layout = vector_sidecar._vector_layout(header)
        vector_sidecar._scatter(path, layout.flags, (layout.capacity,), np.dtype("u1"),
                                np.arange(40), np.zeros(40, dtype="u1"))
        vector_sidecar._write_header(path, count=40, layout=layout, seq=int(header["seq"]),
                                     token=int(header["token"]), dead=40, ordered=True)

    assert vector_sidecar.refresh(db)

    conn = sqlite3.connect(db)
    for column in vector_sidecar.open_set(conn, db).columns.values():
        assert np.count_nonzero(column.valid) == 40
    conn.close()
