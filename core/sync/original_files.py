"""Whether the library has a content, the one place that answers it.

Two different questions, easy to mistake for each other:

* does it *hold* it: an item, and that item's original on disk
  (:func:`held_media_id`, :func:`held_hashes`). Whoever refuses, skips or
  deletes a file because "it is already here" asks this one;
* does the catalogue *list* it (:func:`listed_media_id`, :func:`listed_hashes`):
  an item, with or without its file. It never justifies dropping a file.

Asked with a query of its own in each caller, the second passed for the first,
and the only copy of a photo could be deleted as a duplicate of itself.
``scripts/check_architecture.py`` keeps the queries here.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from pathlib import Path

_MAX_VARIABLES = 500  # of one query, under SQLite's limit


def held_media_id(connection: sqlite3.Connection, content_hash: str, media_root: Path) -> int | None:
    """An item with this content that still has its original, if there is one.

    An item that lost its file is no reason to refuse the bytes: they are what
    it lacks.
    """
    ids = connection.execute(
        "SELECT id FROM media WHERE content_hash = ? ORDER BY id", (content_hash,)
    ).fetchall()
    for (media_id,) in ids:
        if not _original_is_missing(connection, int(media_id), media_root):
            return int(media_id)
    return None


def held_hashes(connection: sqlite3.Connection, hashes: Iterable[str], media_root: Path) -> set[str]:
    """Which of these contents the library holds."""
    return {
        content_hash for content_hash in listed_hashes(connection, hashes)
        if held_media_id(connection, content_hash, media_root) is not None
    }


def listed_media_id(
    connection: sqlite3.Connection, content_hash: str, *, latest: bool = False
) -> int | None:
    """The item the catalogue lists for this content, even if its file is gone."""
    row = connection.execute(
        f"SELECT {'MAX' if latest else 'MIN'}(id) FROM media WHERE content_hash = ?", (content_hash,)
    ).fetchone()
    return int(row[0]) if row[0] is not None else None


def listed_hashes(connection: sqlite3.Connection, hashes: Iterable[str]) -> set[str]:
    """Which of these contents the catalogue lists, even if their files are gone."""
    wanted = list(hashes)
    found: set[str] = set()
    for start in range(0, len(wanted), _MAX_VARIABLES):
        part = wanted[start:start + _MAX_VARIABLES]
        found.update(str(row[0]) for row in connection.execute(
            f"SELECT content_hash FROM media WHERE content_hash IN ({','.join('?' * len(part))})", part,
        ))
    return found


def media_id_of_file(
    connection: sqlite3.Connection, content_hash: str, file_path: Path, media_root: Path
) -> int | None:
    """The item whose original is ``file_path`` itself, if there is one.

    An attempt that stopped after cataloging leaves such an item behind. To
    the hash alone it looks like another copy of the same content, and
    deleting "the other copy" would delete the only one.
    """
    for media_id, path, storage_path in connection.execute(
        "SELECT id, caminho, storage_path FROM media WHERE content_hash = ? ORDER BY id",
        (content_hash,),
    ):
        places = [Path(path)] if path else []
        if storage_path:
            places.append(media_root / storage_path)
        if any(_same_file(place, file_path) for place in places):
            return int(media_id)
    return None


def _same_file(one: Path, other: Path) -> bool:
    try:
        return one.samefile(other)
    except OSError:
        return one == other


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
