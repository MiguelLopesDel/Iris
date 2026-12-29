"""How a read is planned follows the disk, the cache and the CPU it runs on, measured.

Nothing in the plan is a row count written for one machine: on a hard disk a
gap is read through when that is cheaper than the seek over it; in memory, or
on pages the kernel already holds, nothing is read that was not asked for.
"""
from __future__ import annotations

import math
import sqlite3
import subprocess
import sys

import numpy as np
import pytest

from core.catalog.record_catalog import AlignedVectors
from core.library import read_cost
from core.library.read_cost import PAGE, DiskProfile

HDD = DiskProfile(seek_seconds=0.008, bytes_per_second=150e6)  # ~1.2 MB costs one seek
SSD = DiskProfile(seek_seconds=0.0001, bytes_per_second=2e9)
CPU = 4e9


def _rows(*rows: int, row_bytes: int = 3072) -> tuple[np.ndarray, np.ndarray]:
    starts = np.asarray(rows, dtype=np.int64) * row_bytes
    return starts, starts + row_bytes


def test_on_a_hard_disk_gaps_cheaper_than_a_seek_are_read_through():
    near = _rows(0, 100, 200)  # 300 KB apart: far cheaper to read than to seek over
    far = _rows(0, 2000, 4000)  # 6 MB apart: a seek is cheaper
    assert read_cost.plan(*near, None, 0, HDD, CPU).firsts.tolist() == [0]
    assert read_cost.plan(*far, None, 0, HDD, CPU).firsts.tolist() == [0, 1, 2]


def test_where_seeks_cost_little_only_what_is_asked_is_read():
    near = _rows(0, 100, 200)
    assert read_cost.plan(*near, None, 0, SSD, CPU).firsts.tolist() == [0, 1, 2]
    assert read_cost.plan(*near, None, 0, read_cost.MEMORY, CPU).firsts.tolist() == [0, 1, 2]


def test_cached_pages_cost_no_seek():
    near = _rows(0, 100, 200)
    cached = np.ones(200 * 3072 // PAGE + 2, dtype=bool)
    layout = read_cost.plan(*near, cached, 0, HDD, CPU)
    assert layout.firsts.tolist() == [0, 1, 2]
    assert layout.seconds < HDD.seek_seconds


def test_touching_rows_are_one_read_anywhere():
    for disk in (HDD, SSD, read_cost.MEMORY):
        assert read_cost.plan(*_rows(4, 5, 6, 7), None, 0, disk, CPU).firsts.tolist() == [0]


def test_a_device_that_cannot_be_measured_is_priced_as_memory(tmp_path):
    path = tmp_path / "rows.bin"
    path.write_bytes(b"\0" * (64 * PAGE))
    profile = read_cost.profile_for(path)
    assert profile.seek_seconds >= 0 and profile.bytes_per_second > 0
    assert read_cost.profile_for(tmp_path / "missing") == read_cost.MEMORY
    assert math.isfinite(read_cost.cpu_bytes_per_second(8)) and read_cost.cpu_bytes_per_second(8) > 0


@pytest.fixture
def vectors(tmp_path):
    rng = np.random.default_rng(2)
    rows = rng.standard_normal((4000, 64)).astype(np.float32)
    path = tmp_path / "base.vec"
    rows.tofile(path)
    base = np.memmap(path, dtype=np.float32, mode="r", shape=rows.shape)
    norms = np.linalg.norm(rows, axis=1).astype(np.float32)
    present = np.ones(len(rows), dtype=bool)
    return AlignedVectors(64, present, base=base, base_norms=norms), rows


def test_exact_scores_are_the_same_whatever_the_plan(vectors, monkeypatch):
    matrix, rows = vectors
    query = rows[7] / np.linalg.norm(rows[7])
    asked = np.random.default_rng(3).choice(len(rows), 300, replace=False)
    expected = (rows[asked] @ query) / np.linalg.norm(rows[asked], axis=1)
    for disk in (HDD, SSD, read_cost.MEMORY):
        monkeypatch.setattr(read_cost, "profile_for", lambda path, disk=disk: disk)
        np.testing.assert_allclose(matrix._exact(asked, query), expected, rtol=0, atol=1e-5)


def test_the_summary_is_used_only_where_it_reads_less(vectors, monkeypatch):
    matrix, _ = vectors

    codes = np.zeros((len(matrix.base), 64), dtype=np.int8)
    matrix.summary = type("Summary", (), {"codes": codes})()
    rows = np.arange(len(matrix.base))
    # In memory, where a code row costs as much to score as a vector row once
    # widened, the summary scores as many rows as the scan and rereads more: the scan wins.
    monkeypatch.setattr(read_cost, "profile_for", lambda path: read_cost.MEMORY)
    monkeypatch.setattr(
        AlignedVectors, "_costs",
        lambda self, array: (read_cost.MEMORY, CPU * array.dtype.itemsize / np.dtype(np.float32).itemsize),
    )
    assert matrix._scan_is_cheaper(rows, 10)
    monkeypatch.setattr(read_cost, "resident_pages", lambda array: None)
    # Uncached on a hard disk, a file this small (1 MB) is cheaper read whole than sought through.
    monkeypatch.setattr(AlignedVectors, "_costs", lambda self, array: (HDD if array is matrix.base else read_cost.MEMORY, CPU))
    assert matrix._scan_is_cheaper(rows, 1)
    # Where the whole file takes many seeks' time to stream, a few rows reread win.
    slow = DiskProfile(seek_seconds=0.008, bytes_per_second=10e6)
    monkeypatch.setattr(AlignedVectors, "_costs", lambda self, array: (slow if array is matrix.base else read_cost.MEMORY, CPU))
    assert not matrix._scan_is_cheaper(rows, 1)
    # Asked for most rows, nothing beats reading them all.
    assert matrix._scan_is_cheaper(rows, len(rows) // 2)


def _spy_reads(monkeypatch) -> list[tuple[int, int]]:
    """Record each (offset, length) read_cost.fetch asks of the disk."""
    reads: list[tuple[int, int]] = []
    real = read_cost.os.preadv

    def preadv(fd, buffers, offset):
        got = real(fd, buffers, offset)
        reads.append((offset, got))
        return got

    monkeypatch.setattr(read_cost.os, "preadv", preadv)
    return reads


def _mapped(tmp_path, pages: int) -> np.memmap:
    path = tmp_path / "rows.vec"
    path.write_bytes(np.arange(pages * PAGE, dtype=np.uint8).tobytes())
    return np.memmap(path, dtype=np.uint8, mode="r")


def test_a_cold_span_is_read_in_order_in_requests_of_a_seeks_worth(tmp_path, monkeypatch):
    array = _mapped(tmp_path, 1000)
    monkeypatch.setattr(read_cost, "resident_pages", lambda a: (np.zeros(1000, dtype=bool), 0))
    reads = _spy_reads(monkeypatch)
    assert read_cost.fetch(array, 0, array.nbytes, HDD) == array.nbytes
    # Not a request per page: one per seek's worth of bytes, each after the last.
    chunk = int(HDD.break_even_bytes) // PAGE * PAGE
    assert len(reads) == -(-array.nbytes // chunk)
    assert [offset for offset, _ in reads] == sorted(offset for offset, _ in reads)
    assert sum(length for _, length in reads) == array.nbytes


def test_cached_pages_are_not_read_and_short_cached_gaps_are_read_through(tmp_path, monkeypatch):
    array = _mapped(tmp_path, 3000)
    gap = int(HDD.break_even_bytes // PAGE)
    resident = np.zeros(3000, dtype=bool)
    resident[100:100 + gap] = True          # shorter than a seek's worth: read through
    resident[500:500 + 4 * gap] = True      # longer: skipped
    monkeypatch.setattr(read_cost, "resident_pages", lambda a: (resident, 0))
    reads = _spy_reads(monkeypatch)
    read = read_cost.fetch(array, 0, array.nbytes, HDD)
    assert read == (3000 - 4 * gap) * PAGE
    assert not any(500 * PAGE <= offset < (500 + 4 * gap) * PAGE for offset, _ in reads)


def test_only_the_asked_range_is_checked_and_read(tmp_path, monkeypatch):
    array = _mapped(tmp_path, 1000)
    asked: list[int] = []

    def cold(a):
        asked.append(a.nbytes)
        lead = a.ctypes.data % PAGE
        return np.zeros(-(-(lead + a.nbytes) // PAGE), dtype=bool), lead

    monkeypatch.setattr(read_cost, "resident_pages", cold)
    reads = _spy_reads(monkeypatch)
    first, last = 10 * PAGE + 100, 20 * PAGE + 5
    assert read_cost.fetch(array, first, last, HDD) == 11 * PAGE
    # mincore over the range, not the whole file; the reads cover its pages exactly.
    assert asked == [last - first]
    assert reads[0][0] == 10 * PAGE
    assert sum(length for _, length in reads) == 11 * PAGE


def test_nothing_is_read_when_cached_in_memory_or_unknown(tmp_path, monkeypatch):
    array = _mapped(tmp_path, 10)
    reads = _spy_reads(monkeypatch)
    monkeypatch.setattr(read_cost, "resident_pages", lambda a: (np.ones(10, dtype=bool), 0))
    assert read_cost.fetch(array, 0, array.nbytes, HDD) == 0
    monkeypatch.setattr(read_cost, "resident_pages", lambda a: (np.zeros(10, dtype=bool), 0))
    assert read_cost.fetch(array, 0, array.nbytes, read_cost.MEMORY) == 0
    monkeypatch.setattr(read_cost, "resident_pages", lambda a: None)
    assert read_cost.fetch(array, 0, array.nbytes, HDD) == 0
    assert reads == []


def test_a_scan_of_the_vectors_reads_its_cold_rows_in_order_before_scoring(vectors, monkeypatch):
    matrix, rows = vectors
    monkeypatch.setattr(read_cost, "profile_for", lambda path: HDD)
    monkeypatch.setattr(read_cost, "resident_pages", lambda a: (np.zeros(-(-a.nbytes // PAGE) + 1, dtype=bool), 0))
    fetched: list[tuple[int, int]] = []
    real = read_cost.fetch
    monkeypatch.setattr(read_cost, "fetch", lambda a, first, last, disk: fetched.append((first, last)) or real(a, first, last, disk))
    query = rows[3] / np.linalg.norm(rows[3])
    matrix._exact(np.arange(len(rows)), query)
    # Every row is in one span, read before it is scored.
    assert fetched == [(0, rows.nbytes)]


def test_cached_spans_of_a_few_rows_are_scored_together_and_ask_nothing_of_the_disk(vectors, monkeypatch):
    matrix, rows = vectors
    monkeypatch.setattr(read_cost, "profile_for", lambda path: HDD)
    monkeypatch.setattr(read_cost, "resident_pages", lambda a: (np.ones(-(-a.nbytes // PAGE) + 1, dtype=bool), 0))
    # A call costs as much as scoring 100 rows: the pairs are gathered, the long run is a span of its own.
    row_bytes = rows.shape[1] * rows.itemsize
    monkeypatch.setattr(read_cost, "cpu_bytes_per_second", lambda width, dtype: row_bytes * 1e6)
    monkeypatch.setattr(read_cost, "product_call_seconds", lambda width, dtype: 100 / 1e6)
    fetched: list[object] = []
    monkeypatch.setattr(read_cost, "fetch", lambda *args: fetched.append(args) or 0)
    products: list[int] = []
    real = read_cost.scored_product
    monkeypatch.setattr(read_cost, "scored_product", lambda m, v: products.append(len(m)) or real(m, v))

    pairs = np.arange(0, 3000, 10)
    asked = np.concatenate([pairs, pairs + 1, np.arange(3200, 3700)])
    query = rows[7] / np.linalg.norm(rows[7])
    scores = matrix._exact(asked, query)

    np.testing.assert_allclose(scores, (rows[asked] @ query) / np.linalg.norm(rows[asked], axis=1), atol=1e-5)
    assert products == [500]
    assert fetched == []


def test_what_cannot_be_timed_leaves_the_device_to_be_measured_later(tmp_path, monkeypatch):
    # A directory or a file of a page holds nothing to time: answered as memory,
    # but not remembered, or a hard disk would be priced as memory from then on.
    monkeypatch.setattr(read_cost, "_profiles", {})
    timed = []
    measure = read_cost._measure

    def recording(path):
        timed.append(path)
        return measure(path)

    monkeypatch.setattr(read_cost, "_measure", recording)
    (tmp_path / "page.bin").write_bytes(b"\0" * PAGE)
    assert read_cost.profile_for(tmp_path) == read_cost.MEMORY
    assert read_cost.profile_for(tmp_path / "page.bin") == read_cost.MEMORY
    assert read_cost._profiles == {}
    rows = tmp_path / "rows.bin"
    rows.write_bytes(b"\0" * (64 * PAGE))
    read_cost.profile_for(rows)
    assert timed[-1] == str(rows)


def test_cache_sizes_are_read_once(monkeypatch):
    read_cost._core_cache_bytes.cache_clear()
    read_cost._largest_cache_bytes.cache_clear()
    calls = []

    def sysconf(name):
        calls.append(name)
        raise ValueError(name)  # as on a CPU whose cache the C library does not report

    monkeypatch.setattr(read_cost.os, "sysconf", sysconf)
    monkeypatch.setattr(read_cost.os, "listdir", lambda path: [])
    try:
        read_cost.block_rows(768)
        first = len(calls)
        for _ in range(5):
            read_cost.block_rows(768)
        assert first > 0 and len(calls) == first
    finally:
        read_cost._core_cache_bytes.cache_clear()
        read_cost._largest_cache_bytes.cache_clear()


def test_measuring_ahead_leaves_nothing_for_the_first_search_to_time(vectors, monkeypatch):
    matrix, rows = vectors
    matrix.summary = type("Summary", (), {"codes": np.zeros((len(rows), 64), dtype=np.int8)})()
    timed: list[tuple] = []
    monkeypatch.setattr(read_cost, "_profiles", {})
    monkeypatch.setattr(read_cost, "_cpu_rates", {})
    monkeypatch.setattr(read_cost, "_call_seconds", {})
    real_measure = read_cost._measure
    monkeypatch.setattr(read_cost, "_measure", lambda path: timed.append(("disk",)) or real_measure(path))
    real_rate = read_cost.scored_product
    monkeypatch.setattr(read_cost, "scored_product", lambda m, v: timed.append(("cpu", m.dtype.str)) or real_rate(m, v))

    matrix.measure_costs()
    assert ("disk",) in timed
    assert {entry[1] for entry in timed if entry[0] == "cpu"} == {np.dtype(np.float32).str, np.dtype(np.int8).str}

    timed.clear()
    matrix._costs(matrix.base)
    matrix._costs(matrix.summary.codes)
    read_cost.product_call_seconds(matrix.width, matrix.base.dtype)
    assert timed == []


def test_measuring_on_a_database_keeps_the_locks_this_process_has_on_it(tmp_path):
    """Closing the measured file dropped them, and the WAL was removed under the server."""
    path = tmp_path / "iris.db"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE media (data BLOB)")
    connection.execute("INSERT INTO media VALUES (zeroblob(100000))")
    connection.execute("BEGIN IMMEDIATE")

    for _ in range(2):
        read_cost._measure(str(path))
        other = subprocess.run(
            [sys.executable, "-c",
             "import sqlite3, sys; sqlite3.connect(sys.argv[1], timeout=0).execute('BEGIN IMMEDIATE')", str(path)],
            capture_output=True, text=True, check=False,
        )
        assert "database is locked" in other.stderr
    connection.close()
