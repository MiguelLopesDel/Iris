"""Albums the library makes by itself: by kind, by where a file came from, hearted.

The Android "Álbuns" tab pins them above the user's own albums, as a phone
gallery does (Câmera, Prints, Vídeos, WhatsApp...). Where a file came from is
the phone folder it was backed up from (``media_origins`` → ``device_sources``)
or, for files imported from a computer, the path it was read from
(``memes.source_path``), which for a copied phone backup still holds
``DCIM/Camera`` or ``WhatsApp``.
"""

from __future__ import annotations

import sqlite3
import threading

from core.catalog_changes import origins_version
from core.search_engine import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS

# The order the app shows them in.
SMART_ALBUMS = ("camera", "screenshots", "videos", "audio", "whatsapp", "favorites", "downloads", "gifs")

_BY_EXTENSION = {
    "videos": VIDEO_EXTENSIONS,
    "audio": AUDIO_EXTENSIONS,
    "gifs": frozenset({".gif"}),
}
_BY_SOURCE = ("camera", "screenshots", "whatsapp", "downloads")


def album_extensions(key: str) -> frozenset[str] | None:
    """The extensions an album by kind keeps; None for the other albums."""
    return _BY_EXTENSION.get(key)


def sources_of(path: str) -> set[str]:
    """Which source albums a folder or file path belongs to (possibly none)."""
    folder = "/" + (path or "").replace("\\", "/").lower().lstrip("/")
    found: set[str] = set()
    if "/dcim/camera/" in folder:
        found.add("camera")
    if "screenshot" in folder:
        found.add("screenshots")
    if "whatsapp" in folder:
        found.add("whatsapp")
    if "/download/" in folder or "/downloads/" in folder:
        found.add("downloads")
    return found


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))


# Where a file came from changes rarely; reading it means a pass over the
# origins and over every imported path, so the albums are kept until the
# count of origin changes (core/catalog_changes.origins_version) moves.
_lock = threading.Lock()
_cache: dict[str, tuple[int, dict[str, frozenset[int]]]] = {}


def _database_file(conn: sqlite3.Connection) -> str:
    return next((str(row[2]) for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")


def source_album_ids(conn: sqlite3.Connection) -> dict[str, frozenset[int]]:
    """Media ids of each source album, from phone folders and imported paths.

    Kept per database until a write to the origins or to an imported path
    moves the counter; without the triggers it is read every time.
    """
    version = origins_version(conn)
    database = _database_file(conn)
    if version is not None and database:
        with _lock:
            cached = _cache.get(database)
        if cached is not None and cached[0] == version:
            return cached[1]
    albums = _read_source_album_ids(conn)
    if version is not None and database:
        with _lock:
            _cache[database] = (version, albums)
    return albums


def _read_source_album_ids(conn: sqlite3.Connection) -> dict[str, frozenset[int]]:
    albums: dict[str, set[int]] = {key: set() for key in _BY_SOURCE}
    paths: list[tuple[int, str]] = []
    if _has_table(conn, "media_origins") and _has_table(conn, "device_sources"):
        paths += conn.execute(
            "SELECT DISTINCT mo.media_id, ds.relative_path FROM media_origins mo"
            " JOIN device_sources ds ON ds.device_id = mo.device_id AND ds.source_id = mo.source_id"
        ).fetchall()
    if _has_column(conn, "memes", "source_path"):
        paths += conn.execute(
            "SELECT id, source_path FROM memes WHERE COALESCE(source_path, '') != ''"
        ).fetchall()
    for media_id, path in paths:
        for key in sources_of(path or ""):
            albums[key].add(int(media_id))
    return {key: frozenset(ids) for key, ids in albums.items()}


def favorite_ids(conn: sqlite3.Connection) -> set[int]:
    if not _has_table(conn, "favorites"):
        return set()
    return {int(row[0]) for row in conn.execute("SELECT meme_id FROM favorites")}


def album_ids(conn: sqlite3.Connection, key: str) -> set[int] | frozenset[int] | None:
    """Media ids of a source album or of the favourites; None for an album by kind."""
    if key == "favorites":
        return favorite_ids(conn)
    if key in _BY_SOURCE:
        return source_album_ids(conn)[key]
    return None
