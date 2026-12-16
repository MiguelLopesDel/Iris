"""How a read is planned follows the disk, the cache and the CPU it runs on, measured.

Nothing in the plan is a row count written for one machine: on a hard disk a
gap is read through when that is cheaper than the seek over it; in memory, or
on pages the kernel already holds, nothing is read that was not asked for.
"""
from __future__ import annotations

import math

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
