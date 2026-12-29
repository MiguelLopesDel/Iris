"""The albums the library makes by itself (Android "Álbuns" → "Fixado").

Câmera, Prints, WhatsApp and Downloads come from the phone folder a file was
backed up from, or from the path a computer import read it from; Vídeos,
Áudios and GIFs from the file's kind; Favoritos from the hearts.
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
from core.features.favorites import ensure_table as ensure_favorites
from core.features.smart_albums import SMART_ALBUMS, sources_of
from core.sync import sync_db
from tests.catalog import insert_media

# name, phone folder (or None), computer path (or ""), newest first
FILES = [
    ("cam-1.jpg", "DCIM/Camera/", ""),
    ("print-1.png", "DCIM/Screenshots/", ""),
    ("zap-1.jpg", "Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images/", ""),
    ("cam-old.jpg", None, "/home/someone/android/DCIM/Camera/IMG_1.jpg"),
    ("baixado.gif", "Download/", ""),
    ("clipe.mp4", "DCIM/Camera/", ""),
    ("musica.mp3", None, ""),
]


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
        sync_db.ensure_tables(conn)
        ensure_favorites(conn)
        for position, (name, folder, source_path) in enumerate(FILES):
            path = media / name
            if name.endswith((".jpg", ".png", ".gif")):
                Image.new("RGB", (16, 16), (10, 20, 30)).save(path)
            else:
                path.write_bytes(b"not-real-media")
            media_id = insert_media(
                conn,
                "INSERT INTO media (arquivo, caminho, relative_path, source_path, texto_extraido,"
                " descricao_ia, tags, file_mtime, embedding, desc_embedding)"
                " VALUES (?, ?, ?, ?, '', '', '', ?, ?, ?)",
                (name, str(path), name, source_path, 1_780_000_000.0 - position,
                 embedding.tobytes(), embedding.tobytes()),
            )
            if folder is not None:
                source_id = f"external_primary:{abs(hash(folder))}:image"
                conn.execute(
                    "INSERT OR IGNORE INTO device_sources (device_id, source_id, name, relative_path,"
                    " volume, media_kind, updated_at) VALUES ('phone', ?, '', ?, 'external_primary', 'image', 'x')",
                    (source_id, folder),
                )
                conn.execute(
                    "INSERT INTO media_origins (media_id, device_id, source_id, created_at)"
                    " VALUES (?, 'phone', ?, 'x')",
                    (media_id, source_id),
                )
        conn.execute("INSERT INTO favorites (meme_id, added_at) SELECT id, 'x' FROM media WHERE arquivo = 'zap-1.jpg'")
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


@pytest.mark.parametrize("path, expected", [
    ("DCIM/Camera/", {"camera"}),
    ("DCIM/Screenshots/", {"screenshots"}),
    ("Pictures/Screenshots/", {"screenshots"}),
    ("Download/Quick Share/Screenshot/", {"screenshots", "downloads"}),
    ("Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images/", {"whatsapp"}),
    ("Download/", {"downloads"}),
    ("C:\\Users\\x\\Downloads\\a.png", {"downloads"}),
    ("Pictures/Gallery/owner/memes/", set()),
    ("", set()),
])
def test_where_a_file_came_from(path, expected):
    assert sources_of(path) == expected


def test_each_smart_album_counts_its_files_and_shows_the_newest(app):
    albums = {a["key"]: a for a in _get(app, "/api/albums/smart").json()["albums"]}

    assert list(albums) == ["all", *SMART_ALBUMS]
    counts = {key: album["count"] for key, album in albums.items()}
    assert counts == {
        "all": len(FILES),
        "camera": 3,  # two from the phone, one from a computer's copy of DCIM/Camera
        "screenshots": 1,
        "videos": 1,
        "audio": 1,
        "whatsapp": 1,
        "favorites": 1,
        "downloads": 1,
        "gifs": 1,
    }
    assert albums["camera"]["cover_url"]
    newest_camera = _get(app, "/api/records?album=camera&sort_by=data&per_page=12").json()["records"][0]
    assert albums["camera"]["cover_url"] == newest_camera["thumbnail_url"]


@pytest.mark.parametrize("key, names", [
    ("camera", {"cam-1.jpg", "cam-old.jpg", "clipe.mp4"}),
    ("favorites", {"zap-1.jpg"}),
    ("gifs", {"baixado.gif"}),
    ("audio", {"musica.mp3"}),
])
def test_opening_a_smart_album_lists_its_files(app, key, names):
    body = _get(app, f"/api/records?album={key}&per_page=100").json()

    assert {r["arquivo"] for r in body["records"]} == names
    assert body["total"] == len(names)


def test_an_unknown_album_is_not_found(app):
    assert _get(app, "/api/records?album=nope").status_code == 404


def test_a_favourite_that_left_the_library_is_not_listed(app):
    """A stale row in favorites must not inflate counts or appear in listings."""
    import sqlite3

    import server
    from core.features import favorites

    db_path = server._backend.engine.db_path
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO favorites (meme_id, added_at) VALUES (999999, 'x')")
    favorites.forget(db_path)

    page = _get(app, "/api/favorites?per_page=12").json()
    assert page["total"] == 1
    assert 999999 not in [record["db_id"] for record in page["records"]]
    assert _get(app, "/api/records?album=favorites&per_page=12").json()["total"] == 1
    smart = {album["key"]: album["count"] for album in _get(app, "/api/albums/smart").json()["albums"]}
    assert smart["favorites"] == 1


def test_smart_albums_are_cached_and_invalidate_on_favorite_toggle(app, monkeypatch):
    import server
    from core.features import favorites, smart_albums

    calls = 0
    original = smart_albums.source_album_ids

    def counted(conn):
        nonlocal calls
        calls += 1
        return original(conn)

    monkeypatch.setattr(smart_albums, "source_album_ids", counted)

    first = _get(app, "/api/albums/smart").json()["albums"]
    second = _get(app, "/api/albums/smart").json()["albums"]
    assert first == second
    assert calls == 1  # second call served directly from smart-albums cache

    # Toggling a favourite changes the cache key and refreshes counts immediately.
    engine = server._backend.engine
    conn = engine.db.get_connection()
    first_id = int(conn.execute("SELECT id FROM media WHERE arquivo = 'cam-1.jpg'").fetchone()[0])
    favorites.set_favorite(conn, engine.db_path, first_id, True)
    third = {a["key"]: a["count"] for a in _get(app, "/api/albums/smart").json()["albums"]}
    assert third["favorites"] == 2
    assert calls == 2


def test_counts_opened_just_after_a_photo_arrives_do_not_stay_behind(app):
    """The database has the new photo a moment before the gallery follows it."""
    import server

    def counts():
        albums = {a["key"]: a["count"] for a in _get(app, "/api/albums/smart").json()["albums"]}
        years = {y["year"]: y["count"] for y in _get(app, "/api/search/facets").json()["years"]}
        return albums["all"], sum(years.values())

    before = counts()
    engine = server._backend.engine
    with sqlite3.connect(engine.db_path) as conn:
        insert_media(
            conn, "INSERT INTO media (arquivo, caminho, file_mtime) VALUES (?, ?, ?)",
            ("nova.jpg", "/nowhere/nova.jpg", 1.7e9),
        )
    assert counts() == before  # not followed yet
    engine.catch_up()
    assert counts() == (before[0] + 1, before[1] + 1)
