"""Thumbnail addresses come from the catalogue's rows, not from a stat of each original.

On a cold hard disk a stat of an original costs about a seek, and the
originals of a page are spread over the disk: an album of 200 items paid about
200 of them only to name its thumbnails. The key is now the item's content
hash and size, which the catalogue already holds; thumbnails saved under the
older key (the original's path, mtime and size) are renamed, not rebuilt.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from pathlib import Path

import httpx
import pytest
from PIL import Image

import server
from core.backend import create_backend
from core.indexer_db import init_db
from core.search_types import IndexRecord
from core.thumbnail_warmer import Library, StoredOriginals, ThumbnailWarmer


def _get(path: str, **params) -> httpx.Response:
    async def run():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path, params=params)

    return asyncio.run(run())


@pytest.fixture
def library(tmp_path, monkeypatch):
    """12 hashed photos, an album of all of them, a backend opened cold, thumbnails in tmp."""
    db = tmp_path / "iris.db"
    init_db(db).close()
    media = tmp_path / "media"
    media.mkdir()
    with sqlite3.connect(db) as conn:
        for i in range(12):
            path = media / f"IMG_{i:04}.jpg"
            Image.new("RGB", (64, 48), (i * 20, 90, 160)).save(path)
            conn.execute(
                "INSERT INTO media (arquivo, caminho, relative_path, file_size, file_mtime, content_hash)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (path.name, str(path), path.name, path.stat().st_size, 1.7e9 + i, f"{i:064x}"),
            )
        album = conn.execute("INSERT INTO collections (name, created_at) VALUES ('alice', '2026-01-01')").lastrowid
        conn.executemany(
            "INSERT INTO media_collections (meme_id, collection_id) VALUES (?, ?)",
            [(media_id, album) for media_id in range(1, 13)],
        )
    backend = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    monkeypatch.setattr(server, "_backend", backend)
    thumbs = tmp_path / "thumbnails"
    thumbs.mkdir()
    monkeypatch.setattr(server, "_thumbnail_dir", lambda: thumbs)
    server._invalidate_view_caches()
    yield album, media, thumbs
    server._invalidate_view_caches()


@pytest.fixture
def original_stats(library, monkeypatch):
    """Every os.stat of a file under the library's media folder."""
    _album, media, _thumbs = library
    seen: list[str] = []
    real = os.stat

    def counting(path, *args, **kwargs):
        if str(path).startswith(str(media)):
            seen.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", counting)
    return seen


@pytest.mark.parametrize("path", ["/api/records", "/api/collections/{album}/members"])
def test_a_light_page_stats_no_original(library, original_stats, path):
    album, _media, _thumbs = library
    response = _get(path.format(album=album), light=1, per_page=12)

    assert response.status_code == 200
    items = response.json()["records"]
    assert len(items) == 12
    assert all(item["thumbnail_url"].startswith(f"/thumbs/{item['index']}/") for item in items)
    assert all(item["resolved_path"] is None for item in items)
    assert original_stats == []


def test_a_full_page_still_answers_where_each_file_is(library):
    _album, media, _thumbs = library
    items = _get("/api/records", per_page=12).json()["records"]

    assert {Path(item["resolved_path"]).parent for item in items} == {media}


def _record(content_hash: str | None, size: int, path: str = "/library/IMG_0001.jpg") -> IndexRecord:
    return IndexRecord(
        index=0, db_id=1, arquivo=Path(path).name, caminho=path, resolved_path=path,
        embedding=None, desc_embedding=None, content_hash=content_hash, file_size=size,
    )


def test_the_key_follows_the_content_and_survives_a_rename():
    key = server._record_thumbnail_key(_record("a" * 64, 100))

    assert server._record_thumbnail_key(_record("a" * 64, 100, "/library/renamed.jpg")) == key
    assert server._record_thumbnail_key(_record("b" * 64, 100)) != key
    assert server._record_thumbnail_key(_record("a" * 64, 101)) != key


def test_an_item_without_a_hash_keeps_the_key_of_its_file(tmp_path):
    source = tmp_path / "IMG_0001.jpg"
    source.write_bytes(b"one")
    record = _record(None, 3, str(source))
    before = server._record_thumbnail_key(record)

    assert before == server._thumbnail_key(str(source))
    source.write_bytes(b"other")
    os.utime(source, (1, 1))
    assert server._record_thumbnail_key(record) != before


def test_a_thumbnail_is_served_as_immutable_under_its_key(library):
    _album, _media, thumbs = library
    item = _get("/api/records", light=1, per_page=12).json()["records"][0]

    response = _get(item["thumbnail_url"])

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, max-age=86400, immutable"
    assert (thumbs / item["thumbnail_url"].rsplit("/", 1)[1]).is_file()


def test_a_thumbnail_saved_under_the_older_key_is_renamed_not_rebuilt(library, monkeypatch):
    _album, media, thumbs = library
    item = _get("/api/records", light=1, per_page=12).json()["records"][0]
    source = media / item["arquivo"]
    older = thumbs / f"{server._thumbnail_key(str(source))}.jpg"
    older.write_bytes(b"older thumbnail")
    monkeypatch.setattr(server, "_generate_thumbnail", lambda *_: pytest.fail("rebuilt"))

    response = _get(item["thumbnail_url"])

    assert response.status_code == 200
    assert response.content == b"older thumbnail"
    assert not older.exists()


def test_a_stale_address_is_refused(library):
    """The index now holds another item: its key differs, so nothing is served or built."""
    _album, _media, thumbs = library
    items = _get("/api/records", light=1, per_page=12).json()["records"]
    other_key = items[1]["thumbnail_url"].rsplit("/", 1)[1]

    response = _get(f"/thumbs/{items[0]['index']}/{other_key}")

    assert response.status_code == 404
    assert list(thumbs.iterdir()) == []


def test_the_warm_up_renames_older_thumbnails_and_markers_without_decoding(library, monkeypatch):
    _album, media, thumbs = library
    db = Path(server._backend.engine.db_path)
    sources = sorted(media.iterdir())
    for source in sources[:2]:
        (thumbs / f"{server._thumbnail_key(str(source))}.jpg").write_bytes(b"older")
    (thumbs / f"{server._thumbnail_key(str(sources[2]))}.none").touch()
    built: list[str] = []
    monkeypatch.setattr(server, "_generate_thumbnail", lambda source, target: built.append(source))
    records = StoredOriginals(db, lambda caminho, *_a, **_k: caminho)

    warmer = ThumbnailWarmer(
        lambda: [Library("alice", thumbs, lambda: records)],
        server._original_thumbnail_key, server._warm_thumbnail, pause=0,
    )
    warmer.run_once()

    assert sorted(built) == sorted(str(s) for s in sources[3:])
    names = {path.name for path in thumbs.iterdir()}
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT caminho, content_hash, file_size FROM media ORDER BY id").fetchall()
    keys = {caminho: server._content_thumbnail_key(h, size) for caminho, h, size in rows}
    assert {f"{keys[str(s)]}.jpg" for s in sources[:2]} <= names
    assert f"{keys[str(sources[2])]}.none" in names
    assert not any(server._thumbnail_key(str(s)) in name for s in sources[:3] for name in names)
