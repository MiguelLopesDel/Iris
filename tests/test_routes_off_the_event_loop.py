"""No route does blocking work on the event loop, where it would stop every account.

An ``async def`` route that calls the catalogue directly waits for SQLite on
the loop: with one library locked for a moment, creating an album there froze
the answers to everybody else. Such a route is a plain ``def`` (FastAPI runs it
in the thread pool) or awaits ``run_in_threadpool``.
"""
from __future__ import annotations

import ast
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from core.instance.perf_probe import LoopLagProbe

ROUTERS = Path(__file__).resolve().parents[1] / "routers"
SLOW = 0.5


def _async_routes_that_never_await(source: str) -> list[str]:
    found = []
    for node in ast.parse(source).body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        routed = any(isinstance(d, ast.Call) and ast.unparse(d.func).startswith("router.") for d in node.decorator_list)
        waits = any(isinstance(n, ast.Await | ast.AsyncFor | ast.AsyncWith) for n in ast.walk(node))
        if routed and not waits:
            found.append(node.name)
    return found


@pytest.mark.parametrize("module", ["collections", "persons", "concepts", "enrichment"])
def test_catalogue_routes_are_not_run_on_the_loop(module: str) -> None:
    assert _async_routes_that_never_await((ROUTERS / f"{module}.py").read_text(encoding="utf-8")) == []


def test_a_library_that_is_busy_does_not_hold_the_loop() -> None:
    from routers import collections

    def busy(_name):
        time.sleep(SLOW)  # waiting for the library's write lock
        return 1

    app = FastAPI()
    app.include_router(collections.router)
    app.state.collection_route_operations = SimpleNamespace(
        get_backend=lambda: SimpleNamespace(create_collection=busy))

    async def lag() -> float:
        probe = LoopLagProbe(interval=0.01)
        task = asyncio.create_task(probe.run())
        await asyncio.sleep(0.05)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            answer = await client.post("/api/collections", data={"name": "Album"})
        task.cancel()
        assert answer.status_code == 200
        return probe.snapshot()["loop_lag_ms_max"]

    assert asyncio.run(lag()) < SLOW * 1000 / 2
