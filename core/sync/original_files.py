"""Whether the library still holds a content: an item, and its original on disk."""
from __future__ import annotations

import sqlite3
from pathlib import Path


def held_media_id(connection: sqlite3.Connection, content_hash: str, media_root: Path) -> int | None:
    """An item with this content that still has its original, if there is one.

    An item that lost its file is no reason to refuse the bytes: they are what
    it lacks. Anything that skips or deletes a file as a copy must ask here.
    """
    ids = connection.execute(
        "SELECT id FROM media WHERE content_hash = ? ORDER BY id", (content_hash,)
    ).fetchall()
    for (media_id,) in ids:
        if not _original_is_missing(connection, int(media_id), media_root):
            return int(media_id)
    return None


def _original_is_missing(connection: sqlite3.Connection, media_id: int, media_root: Path) -> bool:
    """Whether the item's file is in none of the places the server looks for it.

    False when that cannot be told: a disk that is not mounted looks the same
    as a library that lost every file, and must not ask for all of it again.
    """
    row = connection.execute(
        "SELECT m.caminho, m.relative_path, m.storage_path, l.root_path FROM media m "
        "LEFT JOIN media_libraries l ON l.id = m.library_id WHERE m.id = ?",
        (media_id,),
    ).fetchone()
    if row is None:
        return False
    path, relative_path, storage_path, library_root = row
    places: list[Path] = []
    if storage_path and library_root:
        places.append(Path(library_root) / storage_path)
    if relative_path:
        places.append(media_root / relative_path)
    if path:
        places += [Path(path), media_root / Path(path).name]
    if not places or any(place.exists() for place in places):
        return False
    roots = [media_root, *([Path(library_root)] if library_root else [])]
    return all(root.is_dir() and any(root.iterdir()) for root in roots)
