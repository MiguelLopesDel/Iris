"""Face thumbnails in a pack of their own, out of the catalogue.

A face row used to carry its thumbnail (a JPEG of about 2.6 KB) beside its
2 KB embedding. A row of almost 5 KB does not fit a 4 KB page, so every face
spilled onto a page of its own, and the thumbnails were about half of the
faces table in the catalogue and in every backup of it. A thumbnail is a crop
of the original by the face's box: a cache, like the photos' thumbnails, so it
lives in a pack like theirs (core.imaging.thumbnail_pack), keyed by face id
(face ids are never reused: AUTOINCREMENT).

Rows still written with a thumbnail (the indexer, the AI worker) keep it until
:func:`move_out` copies it into the pack and clears the column; the idle
rewrite of the catalogue (core.catalog.catalog_layout) then gives the pages
back. A thumbnail in neither place (a catalogue restored from a backup, which
holds no thumbnails) is built again from the original by ``rebuild``.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from pathlib import Path

from core.imaging.thumbnail_pack import ThumbnailPack, open_pack
from core.library import read_cost

# Inside a library's thumbnail folder.
FOLDER = "faces"

# (media id, bbox as stored, frame time) -> the JPEG, or None when it cannot be built.
Rebuild = Callable[[int, str, float | None], bytes | None]


def pack_in(thumbnail_dir: Path) -> ThumbnailPack:
    """The face pack of a library whose thumbnails are in ``thumbnail_dir``."""
    return open_pack(Path(thumbnail_dir) / FOLDER)


def thumbnail_key(face_id: int, media_id: int, bbox: str, frame_time: float | None) -> bytes:
    """What the thumbnail shows: a face detected again (new box) does not get the old crop."""
    return hashlib.md5(f"face:{face_id}:{media_id}:{bbox}:{frame_time}".encode()).digest()


def read(conn: sqlite3.Connection, pack: ThumbnailPack, face_id: int, rebuild: Rebuild | None = None) -> bytes | None:
    """The face's thumbnail: from the pack, else the catalogue, else built again (and kept)."""
    row = conn.execute(
        "SELECT meme_id, bbox, frame_time, thumbnail FROM faces WHERE id = ?", (int(face_id),)
    ).fetchone()
    if row is None:
        return None
    media_id, bbox, frame_time, blob = row
    key = thumbnail_key(face_id, media_id, bbox, frame_time)
    held = pack.get(face_id, key)
    if held:
        return held
    if blob:
        return bytes(blob)
    if held == b"" or rebuild is None:
        return None  # known to have none, or nothing to build it from
    data = rebuild(int(media_id), str(bbox), frame_time)
    pack.put(face_id, key, data or b"")
    return data or None


def move_out(conn: sqlite3.Connection, pack: ThumbnailPack, proceed: Callable[[], bool]) -> int:
    """Move the thumbnails still in the catalogue into the pack; the number moved.

    In id order, in batches of at least a seek's worth of bytes of the pack's
    disk (core.library.read_cost): each batch is one write and one sync of the
    pack, then one transaction clearing the column, so the sync never costs
    more than the bytes it covers. ``proceed`` is asked before each row; when
    it says stop, what was gathered is still written.
    """
    ids = [face_id for (face_id,) in conn.execute("SELECT id FROM faces WHERE thumbnail IS NOT NULL ORDER BY id")]
    if not ids:
        return 0
    pack.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Timed on the catalogue, beside the pack on the library's disk: the pack's
    # own files may not exist yet, and a directory cannot be timed.
    catalogue = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    batch_bytes = max(read_cost.profile_for(catalogue or pack.directory).break_even_bytes, 1.0)
    moved = 0
    batch: list[tuple[int, bytes, bytes]] = []
    gathered = 0

    def flush() -> None:
        nonlocal moved, batch, gathered
        if batch and pack.put_many(batch):
            with conn:
                conn.executemany(
                    "UPDATE faces SET thumbnail = NULL WHERE id = ? AND thumbnail IS NOT NULL",
                    [(face_id,) for face_id, _key, _data in batch],
                )
            moved += len(batch)
        batch, gathered = [], 0

    for face_id in ids:
        if not proceed():
            break
        row = conn.execute(
            "SELECT meme_id, bbox, frame_time, thumbnail FROM faces WHERE id = ?", (face_id,)
        ).fetchone()
        if row is None or not row[3]:
            continue
        media_id, bbox, frame_time, blob = row
        batch.append((face_id, thumbnail_key(face_id, media_id, bbox, frame_time), bytes(blob)))
        gathered += len(blob)
        if gathered >= batch_bytes:
            flush()
    flush()
    return moved
