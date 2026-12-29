"""Whether the library has a content, and the one door to delete a copy of it.

Two different questions, easy to mistake for each other:

* does it *hold* it: an item, and that item's original on disk
  (:func:`held_media_id`, :func:`held_hashes`). Whoever refuses, skips or
  deletes a file because "it is already here" asks this one;
* does the catalogue *list* it (:func:`listed_media_id`, :func:`listed_hashes`):
  an item, with or without its file. It never justifies dropping a file.

Asked with a query of its own in each caller, the second passed for the first,
and the only copy of a photo could be deleted as a duplicate of itself.

Deciding wrongly must not be enough to lose a photo either, so received files
leave the disk only through :func:`discard_copy`, which checks the decision
against the disk, and :func:`discard_unfinished`.
``scripts/check_architecture.py`` keeps the queries and the deletions here.
"""
from __future__ import annotations

import hashlib
import logging
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path

_logger = logging.getLogger("iris.sync")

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


def discard_copy(db_path: Path, media_root: Path, path: Path) -> bool:
    """Delete ``path``, a copy of a photo the library holds; False when it had to stay.

    Whatever the caller believed, it goes only if an item has these very bytes
    in another file, read now. A spare file costs space; a deleted original is
    gone. Call it after the commit that settled the upload.
    """
    if not path.exists():
        return True
    content_hash = _sha256(path)
    with closing(sqlite3.connect(db_path, timeout=30)) as connection:
        originals = _originals_of(connection, content_hash, media_root)
    for original in originals:
        try:
            if original.resolve() != path.resolve() and _sha256(original) == content_hash:
                path.unlink(missing_ok=True)
                return True
        except OSError:
            continue  # not readable: no proof that the photo is safe there
    _logger.warning("sync_copy_kept reason=no_other_original")
    return False


def discard_unfinished(path: Path) -> None:
    """Delete a file whose bytes never became a photo: cut short, or not what was declared.

    The device was never told it is safe, so it still has the photo.
    """
    path.unlink(missing_ok=True)


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _originals_of(connection: sqlite3.Connection, content_hash: str, media_root: Path) -> list[Path]:
    """The files on disk that items of this content point to."""
    ids = connection.execute(
        "SELECT id FROM media WHERE content_hash = ? ORDER BY id", (content_hash,)
    ).fetchall()
    return [
        place for (media_id,) in ids
        for place in _places(connection, int(media_id), media_root)[0] if place.is_file()
    ]


def _places(
    connection: sqlite3.Connection, media_id: int, media_root: Path
) -> tuple[list[Path], list[Path]]:
    """Where the server looks for an item's file, in its order, and the folders those are in."""
    row = connection.execute(
        "SELECT m.caminho, m.relative_path, m.storage_path, l.root_path FROM media m "
        "LEFT JOIN media_libraries l ON l.id = m.library_id WHERE m.id = ?",
        (media_id,),
    ).fetchone()
    if row is None:
        return [], []
    path, relative_path, storage_path, library_root = row
    places: list[Path] = []
    if storage_path and library_root:
        places.append(Path(library_root) / storage_path)
    if relative_path:
        places.append(media_root / relative_path)
    if path:
        places += [Path(path), media_root / Path(path).name]
    return places, [media_root, *([Path(library_root)] if library_root else [])]


def _original_is_missing(connection: sqlite3.Connection, media_id: int, media_root: Path) -> bool:
    """Whether the item's file is in none of the places the server looks for it.

    False when that cannot be told: a disk that is not mounted looks the same
    as a library that lost every file, and must not ask for all of it again.
    """
    places, roots = _places(connection, media_id, media_root)
    if not places or any(place.exists() for place in places):
        return False
    return all(root.is_dir() and any(root.iterdir()) for root in roots)
