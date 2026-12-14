"""Albums the library makes by itself: by kind, by where a file came from, hearted.

The Android "Álbuns" tab pins them above the user's own albums, as a phone
gallery does (Câmera, Prints, Vídeos, WhatsApp...). Where a file came from is
the phone folder it was backed up from (``media_origins`` → ``device_sources``)
or, for files imported from a computer, the path it was read from
(``media.source_path``), which for a copied phone backup still holds
``DCIM/Camera`` or ``WhatsApp``.
"""

from __future__ import annotations

import sqlite3
import threading

from core.catalog.catalog_changes import (
    SOURCE_ALBUMS_QUEUE,
    SOURCE_ALBUMS_TABLE,
    origins_version,
    source_albums_followed,
)
from core.search.search_engine import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS

# The order the app shows them in.
SMART_ALBUMS = ("camera", "screenshots", "videos", "audio", "whatsapp", "favorites", "downloads", "gifs")

_BY_EXTENSION = {
    "videos": VIDEO_EXTENSIONS,
    "audio": AUDIO_EXTENSIONS,
    "gifs": frozenset({".gif"}),
}
# Spelt as the index idx_media_source_path is, so only that index is read.
IMPORTED_PATHS_SQL = "SELECT id, source_path FROM media WHERE COALESCE(source_path, '') != ''"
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


# Where a file came from changes rarely. The albums are kept in the catalogue
# (source_albums, a few bytes an item, written in order): triggers queue the
# items whose origin changed (core/catalog_changes), and only those are read
# again. Reading the origins whole meant a pass over a wide table that grows
# a little with every sync and ends up scattered over the disk. In memory the
# albums are kept until the count of origin changes moves.
_lock = threading.Lock()
_cache: dict[str, tuple[int, dict[str, frozenset[int]]]] = {}
_BUILT = "source_albums_built"
_BATCH = 500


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
    with _lock:
        albums = _followed_source_album_ids(conn)
    if albums is None:
        albums = _read_source_album_ids(conn)
    if version is not None and database:
        with _lock:
            _cache[database] = (version, albums)
    return albums


def _followed_source_album_ids(conn: sqlite3.Connection) -> dict[str, frozenset[int]] | None:
    """The kept albums, brought up to date; None when they are not kept or cannot be written."""
    if not _has_table(conn, SOURCE_ALBUMS_TABLE) or not source_albums_followed(conn):
        return None
    try:
        conn.execute("SAVEPOINT source_albums")
        try:
            built = conn.execute(
                "SELECT 1 FROM catalog_state WHERE key = ?", (_BUILT,)
            ).fetchone() is not None
            if built:
                _apply_queue(conn)
            else:
                _rebuild(conn)
            rows = conn.execute(f"SELECT album, media_id FROM {SOURCE_ALBUMS_TABLE}").fetchall()
        except BaseException:
            conn.execute("ROLLBACK TO source_albums")
            raise
        finally:
            conn.execute("RELEASE source_albums")
    except sqlite3.OperationalError:
        # Read-only or busy: the albums are worked out without keeping them.
        return None
    albums: dict[str, set[int]] = {key: set() for key in _BY_SOURCE}
    for album, media_id in rows:
        if album in albums:
            albums[album].add(int(media_id))
    return {key: frozenset(ids) for key, ids in albums.items()}


def _rebuild(conn: sqlite3.Connection) -> None:
    albums = _read_source_album_ids(conn)
    conn.execute(f"DELETE FROM {SOURCE_ALBUMS_QUEUE}")
    conn.execute(f"DELETE FROM {SOURCE_ALBUMS_TABLE}")
    conn.executemany(
        f"INSERT INTO {SOURCE_ALBUMS_TABLE} (album, media_id) VALUES (?, ?)",
        ((key, media_id) for key in sorted(albums) for media_id in sorted(albums[key])),
    )
    conn.execute("INSERT OR REPLACE INTO catalog_state (key, value) VALUES (?, 1)", (_BUILT,))


def _apply_queue(conn: sqlite3.Connection) -> None:
    """Read again the origins of the queued items only, and write their albums."""
    while True:
        ids = [int(row[0]) for row in conn.execute(
            f"SELECT media_id FROM {SOURCE_ALBUMS_QUEUE} ORDER BY media_id LIMIT ?", (_BATCH,)
        )]
        if not ids:
            return
        marks = ",".join("?" * len(ids))
        found: dict[str, set[int]] = {key: set() for key in _BY_SOURCE}
        for media_id, path in _origin_paths(conn, f"IN ({marks})", ids):
            for key in sources_of(path or ""):
                found[key].add(int(media_id))
        conn.execute(f"DELETE FROM {SOURCE_ALBUMS_TABLE} WHERE media_id IN ({marks})", ids)  # noqa: S608
        conn.executemany(
            f"INSERT INTO {SOURCE_ALBUMS_TABLE} (album, media_id) VALUES (?, ?)",
            ((key, media_id) for key in sorted(found) for media_id in sorted(found[key])),
        )
        conn.execute(f"DELETE FROM {SOURCE_ALBUMS_QUEUE} WHERE media_id IN ({marks})", ids)  # noqa: S608


def _origin_paths(
    conn: sqlite3.Connection, where: str = "", ids: list[int] | None = None
) -> list[tuple[int, str]]:
    """(media id, folder or path) of each origin, of every item or of the ids given."""
    params = ids or []
    paths: list[tuple[int, str]] = []
    if _has_table(conn, "media_origins") and _has_table(conn, "device_sources"):
        paths += conn.execute(
            "SELECT DISTINCT mo.media_id, ds.relative_path FROM media_origins mo"
            " JOIN device_sources ds ON ds.device_id = mo.device_id AND ds.source_id = mo.source_id"
            + (f" WHERE mo.media_id {where}" if where else ""),
            params,
        ).fetchall()
    if _has_column(conn, "media", "source_path"):
        if where:
            paths += conn.execute(
                f"SELECT id, source_path FROM media WHERE id {where}"  # noqa: S608
                " AND COALESCE(source_path, '') != ''",
                params,
            ).fetchall()
        else:
            paths += conn.execute(IMPORTED_PATHS_SQL).fetchall()
    return paths


def _read_source_album_ids(conn: sqlite3.Connection) -> dict[str, frozenset[int]]:
    albums: dict[str, set[int]] = {key: set() for key in _BY_SOURCE}
    for media_id, path in _origin_paths(conn):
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
