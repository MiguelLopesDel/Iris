"""Warming a library's vector files after a search by content."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest

from core.library import read_cost
from core.search import vector_sidecar
from routers import search as search_routes

PAGE = read_cost.PAGE


def _library(tmp_path: Path, pages: int) -> Path:
    db_path = tmp_path / "iris.db"
    vector_sidecar.sidecar_path(db_path, "embedding").write_bytes(b"\0" * PAGE * pages)
    return db_path


def _cached(pattern: str):
    """resident_pages stand-in: '#' cached, '.' not."""
    return lambda _array: (np.array([c == "#" for c in pattern]), 0)


@pytest.fixture
def slow_disk(monkeypatch):
    # A seek costs as much as reading two pages: cached runs of two pages or
    # fewer are read through.
    monkeypatch.setattr(read_cost, "profile_for", lambda _path: read_cost.DiskProfile(2 * PAGE / 1e6, 1e6))
    monkeypatch.setattr(read_cost, "available_memory_bytes", lambda: 1 << 40)


def test_only_the_pages_not_cached_are_read_and_short_cached_gaps_are_read_through(tmp_path, monkeypatch, slow_disk):
    db_path = _library(tmp_path, 12)
    monkeypatch.setattr(read_cost, "resident_pages", _cached("..##..###..."))
    path = vector_sidecar.sidecar_path(db_path, "embedding")
    # Pages 0-1 and 4-5 join across the two cached ones; the three cached
    # before 9 cost more than a seek, so pages 9-11 are a run of their own.
    assert vector_sidecar.cold_spans(db_path) == [(path, 0, 6 * PAGE), (path, 9 * PAGE, 3 * PAGE)]


def test_nothing_is_read_when_everything_is_cached(tmp_path, monkeypatch, slow_disk):
    db_path = _library(tmp_path, 4)
    monkeypatch.setattr(read_cost, "resident_pages", _cached("####"))
    assert vector_sidecar.cold_spans(db_path) == []


def test_nothing_is_read_when_it_would_not_fit_in_the_memory_available(tmp_path, monkeypatch, slow_disk):
    db_path = _library(tmp_path, 4)
    monkeypatch.setattr(read_cost, "resident_pages", _cached("...."))
    monkeypatch.setattr(read_cost, "available_memory_bytes", lambda: 3 * PAGE)
    assert vector_sidecar.cold_spans(db_path) == []


def test_nothing_is_read_when_the_platform_cannot_tell_what_is_cached(tmp_path, monkeypatch, slow_disk):
    db_path = _library(tmp_path, 4)
    monkeypatch.setattr(read_cost, "resident_pages", lambda _array: None)
    assert vector_sidecar.cold_spans(db_path) == []


def test_a_search_by_content_warms_its_library_and_a_search_by_words_does_not():
    warmed: list[str] = []
    ops = search_routes.SearchRouteOperations(
        get_backend=lambda: None,
        load_model=True,
        max_search_top_k=50,
        open_uploaded_image=lambda _upload: None,
        options_from_params=lambda **_kw: None,
        results_to_json=None,
        filter_ids=None,
        search_executor=ThreadPoolExecutor(1),
        searched_by_content=lambda: warmed.append("warmed"),
    )
    assert asyncio.run(search_routes._run_search(ops, lambda: "results")) == "results"
    assert warmed == ["warmed"]
    asyncio.run(search_routes._run_search(ops, lambda: "words", model=False))
    assert warmed == ["warmed"]
