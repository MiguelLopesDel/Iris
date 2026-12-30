"""A search nobody waits for any more leaves the queue (routers/search._run_search)."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request

from routers.search import _run_search


@pytest.fixture
def served():
    """A real server with one search thread: the first search holds it until released."""
    release = threading.Event()
    started = threading.Event()
    ran: list[str] = []
    executor = ThreadPoolExecutor(max_workers=1)
    ops = SimpleNamespace(search_executor=executor, word_search_executor=executor, warm_search_vectors=lambda: None)
    app = FastAPI()

    @app.middleware("http")
    async def as_in_the_server(request: Request, call_next):
        return await call_next(request)

    @app.get("/search")
    async def search(q: str, request: Request = None):  # type: ignore[assignment]
        def run() -> str:
            ran.append(q)
            if q == "first":
                started.set()
                release.wait(10)
            return q

        return {"found": await _run_search(ops, run, model=False, request=request)}

    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    yield SimpleNamespace(url=f"http://127.0.0.1:{port}/search", ran=ran, release=release, started=started)
    release.set()
    server.should_exit = True
    thread.join(10)
    executor.shutdown()


def test_abandoned_searches_do_not_run(served):
    async def type_and_move_on() -> str:
        async with httpx.AsyncClient(timeout=10) as client:
            first = asyncio.create_task(client.get(served.url, params={"q": "first"}))
            await asyncio.to_thread(served.started.wait, 5)
            for text in ("be", "bea", "beac"):
                with contextlib.suppress(httpx.TimeoutException):
                    await client.get(served.url, params={"q": text}, timeout=0.2)
            last = asyncio.create_task(client.get(served.url, params={"q": "beach"}))
            await asyncio.sleep(0.3)
            served.release.set()
            await first
            return (await last).json()["found"]

    assert asyncio.run(type_and_move_on()) == "beach"
    assert served.ran == ["first", "beach"]
