"""Regression tests for _search_executor reuse after lifespan shutdown."""

from __future__ import annotations

import asyncio

import server
from routers.search import _run_search


def test_search_executor_recovers_after_shutdown():
    ops = server.app.state.search_route_operations

    first = asyncio.run(_run_search(ops, lambda: "before"))
    assert first == "before"

    server._search_executor.shutdown(wait=True, cancel_futures=True)
    assert server._search_executor._pool is None

    second = asyncio.run(_run_search(ops, lambda: "after"))
    assert second == "after"
    assert server._search_executor._pool is not None


def test_searches_run_one_per_cpu_unless_a_number_is_set(monkeypatch):
    monkeypatch.setattr(server.os, "cpu_count", lambda: 6)
    for unset in (None, "", "not a number"):
        if unset is None:
            monkeypatch.delenv("IRIS_SEARCH_WORKERS", raising=False)
        else:
            monkeypatch.setenv("IRIS_SEARCH_WORKERS", unset)
        assert server._search_worker_count() == 6
    monkeypatch.setenv("IRIS_SEARCH_WORKERS", "3")
    assert server._search_worker_count() == 3
