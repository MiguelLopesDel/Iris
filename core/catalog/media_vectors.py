"""An item's vectors, kept apart from its row in ``media``.

The vectors are most of an item's bytes: two CLIP embeddings and, for audio, a
CLAP one, about 6 KB against a few hundred for everything else. Stored inside
the ``media`` row they made every row span a whole 4 KB page, so any scan of
the catalogue -- a facet, a count, a filter on one small column -- read the
vectors' pages too. Measured on a million items, summing one small column took
3.5 s with the vectors in the row and 0.13 s without them.

Here they live in their own table, one row per item that has any, keyed by the
item's id. Nothing scans it at startup: the sidecars (core/search/vector_sidecar.py)
say which items have a vector, and search reads the vectors from those maps.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping

VECTOR_COLUMNS = ("embedding", "desc_embedding", "audio_embedding")


def create_table(conn: sqlite3.Connection) -> None:
    """The vectors table and what keeps it in step with ``media``. Idempotent."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS media_vectors (
            media_id INTEGER PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE,
            embedding BLOB,
            desc_embedding BLOB,
            audio_embedding BLOB
        )"""
    )
    # Few items have audio, and the engine loads all of theirs at startup:
    # this finds them without reading a page per item of the whole table.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_media_vectors_audio ON media_vectors(media_id)"
        " WHERE audio_embedding IS NOT NULL"
    )
    # The foreign key only cascades on connections that enable foreign keys,
    # and most of them do not: the trigger removes the vectors on every one.
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS media_drop_vectors AFTER DELETE ON media"
        " BEGIN DELETE FROM media_vectors WHERE media_id = OLD.id; END"
    )


def store(conn: sqlite3.Connection, media_id: int, vectors: Mapping[str, object]) -> None:
    """Write the given vectors of one item, leaving its others as they are."""
    store_many(conn, [(media_id, vectors)])


def store_many(
    conn: sqlite3.Connection, items: Iterable[tuple[int, Mapping[str, object]]]
) -> None:
    """``store`` for many items; each one may set a different set of columns."""
    by_columns: dict[tuple[str, ...], list[tuple[object, ...]]] = {}
    for media_id, vectors in items:
        columns = tuple(name for name in VECTOR_COLUMNS if name in vectors)
        unknown = set(vectors) - set(VECTOR_COLUMNS)
        if unknown:
            raise ValueError(f"not vector columns: {sorted(unknown)}")
        if columns:
            by_columns.setdefault(columns, []).append(
                (media_id, *(vectors[name] for name in columns))
            )
    for columns, rows in by_columns.items():
        names = ", ".join(columns)
        marks = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{name} = excluded.{name}" for name in columns)
        conn.executemany(
            f"INSERT INTO media_vectors (media_id, {names}) VALUES (?, {marks})"  # noqa: S608
            f" ON CONFLICT(media_id) DO UPDATE SET {updates}",
            rows,
        )


def clear(conn: sqlite3.Connection, media_id: int, columns: Iterable[str] = VECTOR_COLUMNS) -> None:
    """Forget some (by default all) of one item's vectors."""
    store(conn, media_id, dict.fromkeys(columns))


def pending_split(conn: sqlite3.Connection) -> bool:
    """Whether ``media`` still holds the vectors, as catalogues before this table did."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
    return bool(columns & set(VECTOR_COLUMNS))


def copy_out_of_media(conn: sqlite3.Connection) -> int:
    """Copy the vectors an older ``media`` holds into the vectors table.

    Only rows with some vector get a row here. The caller then rebuilds
    ``media`` without the columns; returns the rows copied.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
    present = [name for name in VECTOR_COLUMNS if name in columns]
    if not present:
        return 0
    select = ", ".join(name if name in columns else "NULL" for name in VECTOR_COLUMNS)
    where = " OR ".join(f"{name} IS NOT NULL" for name in present)
    cursor = conn.execute(
        f"INSERT OR REPLACE INTO media_vectors (media_id, {', '.join(VECTOR_COLUMNS)})"  # noqa: S608
        f" SELECT id, {select} FROM media WHERE {where}"
    )
    return cursor.rowcount
