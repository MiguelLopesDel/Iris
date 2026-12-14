"""Regression tests for HTTP caching, GZip exclusions, outbound pooling, and update checks."""
from __future__ import annotations

import threading
import urllib.error
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware

from core.imaging.http_cache import cached_bytes_response, cached_file_response
from core.indexing import indexer
from core.instance import updates
from core.search import query_translation


def test_cached_file_and_bytes_responses_support_304_not_modified(tmp_path: Path):
    media = tmp_path / "photo.jpg"
    media.write_bytes(b"\xff\xd8\xff" + b"a" * 2048)

    app = FastAPI()

    @app.get("/file")
    def get_file(request: Request):
        return cached_file_response(
            request, media, media_type="image/jpeg", cache_control="private, max-age=3600"
        )

    @app.get("/bytes")
    def get_bytes(request: Request):
        return cached_bytes_response(
            request, b"face-thumb-bytes", media_type="image/jpeg", cache_control="private, max-age=86400"
        )

    client = TestClient(app)

    first = client.get("/file")
    assert first.status_code == 200
    assert first.headers["cache-control"] == "private, max-age=3600"
    etag = first.headers["etag"]
    assert etag

    second = client.get("/file", headers={"If-None-Match": etag})
    assert second.status_code == 304
    assert second.content == b""

    weak = client.get("/file", headers={"If-None-Match": f"W/{etag}"})
    assert weak.status_code == 304

    b1 = client.get("/bytes")
    assert b1.status_code == 200
    assert b1.headers["cache-control"] == "private, max-age=86400"
    b2 = client.get("/bytes", headers={"If-None-Match": b1.headers["etag"]})
    assert b2.status_code == 304
    assert b2.content == b""


def test_gzip_middleware_skips_heic_and_raw_binary_originals(tmp_path: Path):
    heic = tmp_path / "IMG_0001.heic"
    heic.write_bytes(b"0" * (200 * 1024))
    raw = tmp_path / "IMG_0002.dng"
    raw.write_bytes(b"1" * (200 * 1024))

    app = FastAPI()
    app.add_middleware(
        GZipMiddleware,
        minimum_size=1024,
        compresslevel=6,
        exclude_content_types=(
            *DEFAULT_EXCLUDED_CONTENT_TYPES,
            "image/heic",
            "image/heif",
            "image/tiff",
            "image/bmp",
            "application/octet-stream",
        ),
    )

    @app.get("/heic")
    def get_heic(request: Request):
        return cached_file_response(request, heic, media_type="image/heic")

    @app.get("/raw")
    def get_raw(request: Request):
        return cached_file_response(request, raw, media_type="application/octet-stream")

    @app.get("/json")
    def get_json():
        return {"items": ["x" * 200] * 20}

    client = TestClient(app)

    r_heic = client.get("/heic", headers={"Accept-Encoding": "gzip"})
    assert r_heic.status_code == 200
    assert r_heic.headers.get("content-encoding") is None
    assert r_heic.headers.get("content-length") == str(200 * 1024)

    r_raw = client.get("/raw", headers={"Accept-Encoding": "gzip"})
    assert r_raw.status_code == 200
    assert r_raw.headers.get("content-encoding") is None
    assert r_raw.headers.get("content-length") == str(200 * 1024)

    r_json = client.get("/json", headers={"Accept-Encoding": "gzip"})
    assert r_json.status_code == 200
    assert r_json.headers.get("content-encoding") == "gzip"


def test_translate_online_caches_and_circuit_breaks_on_rate_limit(monkeypatch):
    query_translation.reset_online_translation_state()
    calls: list[str] = []
    now = [100.0]

    class FakeTranslator:
        def __init__(self, **_kwargs):
            pass

        def translate(self, text: str) -> str:
            calls.append(text)
            if text == "rate-limited":
                raise RuntimeError("HTTP 429 Too Many Requests")
            return f"en:{text}"

    assert query_translation.translate_online(
        "gato", source="pt", target="en", translator_cls=FakeTranslator, clock=lambda: now[0]
    ) == "en:gato"
    assert query_translation.translate_online(
        "gato", source="pt", target="en", translator_cls=FakeTranslator, clock=lambda: now[0]
    ) == "en:gato"
    assert calls == ["gato"]  # cached on second call

    # A 429 opens the circuit breaker so subsequent uncached texts do not hammer the network.
    assert query_translation.translate_online(
        "rate-limited", source="pt", target="en", translator_cls=FakeTranslator, clock=lambda: now[0]
    ) == "rate-limited"
    assert query_translation.translate_online(
        "cachorro", source="pt", target="en", translator_cls=FakeTranslator, clock=lambda: now[0]
    ) == "cachorro"
    assert calls == ["gato", "rate-limited"]

    # After cooldown expires, outbound calls resume.
    now[0] += 61.0
    assert query_translation.translate_online(
        "cachorro", source="pt", target="en", translator_cls=FakeTranslator, clock=lambda: now[0]
    ) == "en:cachorro"
    assert calls == ["gato", "rate-limited", "cachorro"]
    query_translation.reset_online_translation_state()


def test_indexer_translate_text_respects_privacy_toggle(monkeypatch):
    monkeypatch.setenv("IRIS_TRANSLATE_QUERIES", "0")

    class Boom:
        def __init__(self, **_kwargs):
            raise AssertionError("must not call GoogleTranslator when IRIS_TRANSLATE_QUERIES=0")

    monkeypatch.setattr(indexer, "GoogleTranslator", Boom)
    # Without the local model the text stays as read...
    monkeypatch.setattr(query_translation, "to_english", lambda text: "")
    assert indexer.translate_text("texto em portugues") == "texto em portugues"
    # ...and with it, it is translated here, still without the web service.
    monkeypatch.setattr(query_translation, "to_english", lambda text: "text in portuguese")
    assert indexer.translate_text("texto em portugues") == "text in portuguese"


def test_fetch_latest_release_closes_304_http_error_and_checker_does_not_block_callers():
    closed = []

    class Tracked304(urllib.error.HTTPError):
        def close(self):
            closed.append(True)
            super().close()

    def opener(_req, **_kwargs):
        raise Tracked304("https://api.github.com/repos/x/y/releases", 304, "Not Modified", {}, None)

    assert updates.fetch_latest_release("x/y", '"etag-1"', opener=opener) == (None, '"etag-1"')
    assert closed == [True]

    # Concurrent callers must not block waiting on a slow GitHub fetch.
    entered = threading.Event()
    release_fetch = threading.Event()

    def slow_fetch(_repo, _etag):
        entered.set()
        release_fetch.wait(timeout=5)
        return (
            {"tag_name": "v0.20.0", "assets": [{"name": "iris.apk", "browser_download_url": "https://example.com/a.apk"}]},
            '"e2"',
        )

    checker = updates.AppReleaseChecker(fetch=slow_fetch, enabled=True, every=900)
    first_result: list[object] = []
    worker = threading.Thread(target=lambda: first_result.append(checker.latest()))
    worker.start()
    assert entered.wait(timeout=2)

    # Returns cached value immediately without blocking for release_fetch.
    assert checker.latest() is None
    release_fetch.set()
    worker.join(timeout=2)
    assert len(first_result) == 1 and first_result[0].version == "0.20.0"
