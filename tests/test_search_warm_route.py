"""POST /api/search/warm: the search box got the focus, the model starts loading (routers/search.py)."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import search


def _client(warm, *, load_model=True, off=False, vectors=lambda: None):
    app = FastAPI()
    app.include_router(search.router)
    app.state.search_route_operations = search.SearchRouteOperations(
        get_backend=lambda: "library", load_model=load_model, max_search_top_k=500,
        open_uploaded_image=None, options_from_params=None, results_to_json=None, filter_ids=None,
        search_executor=ThreadPoolExecutor(1), search_model_off=lambda: off, warm_search_model=warm,
        warm_search_vectors=vectors,
    )
    return TestClient(app)


def test_warming_answers_at_once_and_loads_in_the_background():
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    seen = []

    def warm(backend):
        seen.append(backend)
        started.set()
        release.wait(30)  # a load that takes seconds
        done.set()

    answer = _client(warm).post("/api/search/warm")
    assert answer.status_code == 202
    assert not done.is_set()  # answered while the load still runs
    assert started.wait(30) and seen == ["library"]
    release.set()
    assert done.wait(30)


def test_warming_does_nothing_when_content_search_is_off():
    calls = []
    assert _client(calls.append, off=True).post("/api/search/warm").status_code == 204
    assert _client(calls.append, load_model=False).post("/api/search/warm").status_code == 204
    assert calls == []


def test_a_failing_warm_up_never_reaches_the_client():
    failed = threading.Event()

    def warm(_backend):
        failed.set()
        raise RuntimeError("no memory")

    assert _client(warm).post("/api/search/warm").status_code == 202
    assert failed.wait(30)


def test_the_vectors_are_read_ahead_with_the_model_and_not_when_content_search_is_off():
    read = []
    vectors = lambda: read.append("vectors")  # noqa: E731
    assert _client(lambda _b: None, off=True, vectors=vectors).post("/api/search/warm").status_code == 204
    assert read == []
    assert _client(lambda _b: None, vectors=vectors).post("/api/search/warm").status_code == 202
    assert read == ["vectors"]
