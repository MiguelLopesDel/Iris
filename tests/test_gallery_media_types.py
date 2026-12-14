"""The gallery's media types: photos, videos and audio.

The Android gallery shows chips "Tudo · Fotos · Vídeos · Áudios" under a
header that counts each kind. Audio used to be reported as an image and the
"audio" filter fell back to images, so choosing "Áudios" listed photos.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

from core.catalog.indexer_db import init_db
from core.search.search_engine import media_kind
from tests.catalog import insert_media

FILES = {
    "foto-a.png": "image",
    "foto-b.jpg": "image",
    "clipe.mp4": "video",
    "musica.mp3": "audio",
    "nota.m4a": "audio",
}


def _get(app, path: str) -> httpx.Response:
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await c.get(path)

    return asyncio.run(go())


def _seed(root: Path) -> Path:
    media = root / "media"
    media.mkdir(parents=True, exist_ok=True)
    db_path = root / "catalog.db"
    init_db(db_path).close()
    embedding = np.ones(768, dtype=np.float32)
    conn = sqlite3.connect(db_path)
    try:
        for offset, name in enumerate(FILES):
            path = media / name
            if FILES[name] == "image":
                Image.new("RGB", (16, 16), (10, 20, 30)).save(path)
            else:
                path.write_bytes(b"not-real-media")
            insert_media(conn,
                "INSERT INTO media (arquivo, caminho, relative_path, texto_extraido,"
                " descricao_ia, tags, file_mtime, embedding, desc_embedding)"
                " VALUES (?, ?, ?, '', '', '', ?, ?, ?)",
                (name, str(path), name, 1_780_000_000.0 - offset, embedding.tobytes(), embedding.tobytes()),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


@pytest.fixture
def app(tmp_path):
    import server
    from core.search.backend import create_backend

    previous = getattr(server, "_backend", None)
    server._backend = create_backend(
        db_path=str(_seed(tmp_path)), media_root=str(tmp_path / "media"), load_model=False
    )
    server._invalidate_view_caches()
    try:
        yield server.app
    finally:
        server._backend = previous
        server._invalidate_view_caches()


@pytest.mark.parametrize("name, kind", [
    ("a.PNG", "image"), ("a.mp4", "video"), ("a.ogg", "video"),
    ("a.mp3", "audio"), ("a.opus", "audio"), ("a.m4a", "audio"), ("a.psd", "image"),
])
def test_each_file_is_shown_as_its_kind(name, kind):
    assert media_kind(name) == kind


def test_records_report_audio_as_audio(app):
    records = _get(app, "/api/records?per_page=100").json()["records"]

    assert {r["arquivo"]: r["media_type"] for r in records} == FILES


@pytest.mark.parametrize("media_type", ["image", "video", "audio"])
def test_each_chip_lists_only_its_kind(app, media_type):
    body = _get(app, f"/api/records?per_page=100&media_type={media_type}").json()

    expected = sorted(name for name, kind in FILES.items() if kind == media_type)
    assert sorted(r["arquivo"] for r in body["records"]) == expected
    assert body["total"] == len(expected)


def test_the_header_counts_the_whole_library_whatever_the_filter(app):
    for media_type in ("all", "video"):
        body = _get(app, f"/api/records?per_page=12&media_type={media_type}").json()
        assert body["type_counts"] == {"image": 2, "video": 1, "audio": 2}


def test_filename_search_keeps_only_audio(app):
    body = _get(app, "/api/search/filename?q=a&media_type=audio").json()

    names = [r["arquivo"] for r in body.get("results", [])]
    assert names and all(FILES[n] == "audio" for n in names)


def test_media_type_filter_reuses_cached_positions(app, monkeypatch):
    import server

    mask_calls = 0
    original_mask = server._keep_mask

    def counted_mask(*args, **kwargs):
        nonlocal mask_calls
        mask_calls += 1
        return original_mask(*args, **kwargs)

    monkeypatch.setattr(server, "_keep_mask", counted_mask)

    first = _get(app, "/api/records?per_page=100&media_type=video").json()
    second = _get(app, "/api/records?per_page=100&media_type=video").json()
    assert first["total"] == 1
    assert second["records"] == first["records"]
    assert mask_calls == 1
