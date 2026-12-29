"""What changed in a catalogue since a given moment, without a log that grows.

Everything that keeps a derived copy of the catalogue -- the search engine's
columns, the vector sidecars -- used to learn that *something* changed and had
one way to catch up: read everything again. That made the cost of a small
change (one upload, one rename, one AI result) grow with the library.

The contract here is the one Android's MediaStore and Syncthing use, a
generation number per row:

- ``catalog_state['seq']`` counts changes; triggers bump it on every insert,
  update or delete of an item or of its vectors.
- ``media.changed_seq`` holds the number of the item's last change. It is
  overwritten, not appended: a thousand edits of one item are still one number,
  so nothing grows. An index on it answers "what changed since N" by reading
  only what changed.
- A deleted item has no row left to carry its number, so its id goes to
  ``catalog_removed``, a small table pruned by the same trigger: entries older
  than :data:`WINDOW` changes are dropped, and a reader that far behind starts
  over (:func:`can_follow`).

The number is written in the same row, in the same transaction, as the change
itself: no second write, no extra sync.

A counter can go back: restoring a backup brings back an older one, and later
changes then reach again numbers a reader has already seen, with other data.
Readers that persist what they saw (the sidecars) therefore also record a mark
in the catalogue (:func:`set_mark`): a backup older than the mark does not have
it, and a reader that cannot find its mark starts over.

This module is the contract between the processes that write a catalogue and
those that follow it. It imports nothing from the project.
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass

# How many changes a deleted id is remembered for. A reader further behind than
# this rebuilds; at about 16 bytes per entry the table stays a few MB at worst.
WINDOW = 1_000_000

_NEXT = "UPDATE catalog_state SET value = value + 1 WHERE key = 'seq';"
_CURRENT = "(SELECT value FROM catalog_state WHERE key = 'seq')"
_STAMP = f"UPDATE media SET changed_seq = {_CURRENT} WHERE id = %s;"

# Trigger name -> (event, body). Any column of an item counts: what a reader
# keeps of an item is its business, and a reader asked to re-read one row it
# did not need has lost microseconds, where one that missed a change serves
# stale data.
_TRIGGERS = {
    "media_seq_insert": ("AFTER INSERT ON media", _NEXT + _STAMP % "NEW.id"),
    # The WHEN stops the stamp itself from counting as another change.
    "media_seq_update": (
        "AFTER UPDATE ON media WHEN NEW.changed_seq IS OLD.changed_seq",
        _NEXT + _STAMP % "NEW.id",
    ),
    "media_seq_delete": (
        "AFTER DELETE ON media",
        _NEXT
        + f"INSERT OR REPLACE INTO catalog_removed (seq, media_id) VALUES ({_CURRENT}, OLD.id);"
        + f"DELETE FROM catalog_removed WHERE seq <= {_CURRENT} - {WINDOW};",
    ),
    # A vector arriving, changing or leaving is a change of its item.
    "media_vectors_seq_insert": ("AFTER INSERT ON media_vectors", _NEXT + _STAMP % "NEW.media_id"),
    "media_vectors_seq_update": ("AFTER UPDATE ON media_vectors", _NEXT + _STAMP % "NEW.media_id"),
    "media_vectors_seq_delete": ("AFTER DELETE ON media_vectors", _NEXT + _STAMP % "OLD.media_id"),
    # Faces are followed as a whole (the face index is rebuilt on its next use).
    "faces_seq_insert": (
        "AFTER INSERT ON faces",
        "UPDATE catalog_state SET value = value + 1 WHERE key = 'faces';",
    ),
    "faces_seq_update": (
        "AFTER UPDATE ON faces",
        "UPDATE catalog_state SET value = value + 1 WHERE key = 'faces';",
    ),
    "faces_seq_delete": (
        "AFTER DELETE ON faces",
        "UPDATE catalog_state SET value = value + 1 WHERE key = 'faces';",
    ),
}
# How many items there are and how many carry an image vector, kept by the
# same writes: the AI settings show both on every visit, and counting them read
# every item and the vector row behind it (seconds at a million items).
_COUNT = "UPDATE catalog_state SET value = value %s WHERE key = '%s';"
_HAS_VECTOR = "COALESCE(length(%s.embedding), 0) > 0"
_COUNT_TRIGGERS = {
    "count_items_insert": ("AFTER INSERT ON media", _COUNT % ("+ 1", "items")),
    "count_items_delete": ("AFTER DELETE ON media", _COUNT % ("- 1", "items")),
    "count_vectors_insert": (
        f"AFTER INSERT ON media_vectors WHEN {_HAS_VECTOR % 'NEW'}", _COUNT % ("+ 1", "with_vector")
    ),
    "count_vectors_delete": (
        f"AFTER DELETE ON media_vectors WHEN {_HAS_VECTOR % 'OLD'}", _COUNT % ("- 1", "with_vector")
    ),
    "count_vectors_update": (
        "AFTER UPDATE OF embedding ON media_vectors",
        _COUNT % (f"+ ({_HAS_VECTOR % 'NEW'}) - ({_HAS_VECTOR % 'OLD'})", "with_vector"),
    ),
}
# Counted once, when the counters are created; the triggers keep them after.
_COUNT_START = {
    "items": "SELECT COUNT(*) FROM media",
    "with_vector": (
        "SELECT COUNT(*) FROM media_vectors v JOIN media m ON m.id = v.media_id"
        f" WHERE {_HAS_VECTOR % 'v'}"
    ),
}
# What the previous scheme left: one random version of all the vectors, which
# said that something changed and never what.
_RETIRED_TRIGGERS = (
    "media_vectors_version_insert",
    "media_vectors_version_delete",
    "media_vectors_version_update",
)


def ensure(conn: sqlite3.Connection) -> None:
    """Create the counters, the removal table and the triggers. Idempotent.

    Needs ``media`` and ``media_vectors``; ``changed_seq`` is added when the
    table lacks it, and faces are followed when their table exists. Items
    present before this ran carry 0, which every reader that starts from
    scratch has read anyway.
    """
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "changed_seq" not in {row[1] for row in conn.execute("PRAGMA table_info(media)")}:
        try:
            conn.execute("ALTER TABLE media ADD COLUMN changed_seq INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError as exc:
            # Another connection opening the library added it in between.
            if "duplicate column name" not in str(exc):
                raise
    conn.execute(
        "CREATE TABLE IF NOT EXISTS catalog_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS catalog_removed"
        " (seq INTEGER PRIMARY KEY, media_id INTEGER NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_changed_seq ON media(changed_seq)")
    for key in ("seq", "faces"):
        conn.execute("INSERT OR IGNORE INTO catalog_state (key, value) VALUES (?, 0)", (key,))
    for name in _RETIRED_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute("DELETE FROM catalog_state WHERE key = 'vectors'")
    for name, (event, body) in _TRIGGERS.items():
        if name.startswith("faces_") and "faces" not in tables:
            continue
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {event} BEGIN {body} END")
    # Triggers first: a write between them and the first count lands in the
    # count, and one after it in the triggers, so none is lost or doubled.
    for name, (event, body) in _COUNT_TRIGGERS.items():
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {event} BEGIN {body} END")
    for key, count in _COUNT_START.items():
        conn.execute(
            f"INSERT OR IGNORE INTO catalog_state (key, value) SELECT ?, ({count})"  # noqa: S608
            " WHERE NOT EXISTS (SELECT 1 FROM catalog_state WHERE key = ?)",
            (key, key),
        )


def item_counts(conn: sqlite3.Connection) -> tuple[int, int] | None:
    """(items, items with an image vector), or None when the catalogue does not count them."""
    try:
        triggers = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'count_%'"
            )
        }
        values = dict(conn.execute(
            "SELECT key, value FROM catalog_state WHERE key IN ('items', 'with_vector')"
        ).fetchall())
    except sqlite3.OperationalError:
        return None
    if not set(_COUNT_TRIGGERS) <= triggers or len(values) != 2:
        return None
    return int(values["items"]), int(values["with_vector"])


def current(conn: sqlite3.Connection, key: str = "seq") -> int | None:
    """The catalogue's change counter, or None when it does not keep one."""
    try:
        row = conn.execute("SELECT value FROM catalog_state WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return int(row[0]) if row else None


def can_follow(conn: sqlite3.Connection, seen: int | None) -> bool:
    """Whether a reader that saw up to ``seen`` can catch up from the changes alone.

    Not when the counter went back (a restored backup) or when deletions it
    would need were already pruned.
    """
    now = current(conn)
    if seen is None or now is None:
        return False
    return seen <= now and seen >= now - WINDOW


@dataclass(frozen=True)
class Changes:
    """The ids an item-level reader must look at again, both sorted."""

    seq: int
    changed: list[int]
    removed: list[int]

    def __len__(self) -> int:
        return len(self.changed) + len(self.removed)


def since(conn: sqlite3.Connection, seen: int, *, limit: int | None = None) -> Changes | None:
    """What changed after ``seen``, read in one snapshot; None when it cannot be told.

    ``limit`` stops early: past it the caller rebuilds anyway, so reading the
    rest of a bulk change would be wasted. None is then returned too.
    """
    opened = not conn.in_transaction
    if opened:
        conn.execute("BEGIN")
    try:
        if not can_follow(conn, seen):
            return None
        now = current(conn)
        assert now is not None
        cap = "" if limit is None else f" LIMIT {int(limit) + 1}"
        # Sorted here, not by ORDER BY: asked to return ids in order, SQLite
        # walks the table by id and tests every row, where without it the
        # index on the change number hands over only the rows that changed.
        changed = sorted(
            int(row[0])
            for row in conn.execute(
                f"SELECT id FROM media WHERE changed_seq > ?{cap}", (seen,)  # noqa: S608
            )
        )
        # An id deleted and then put back (a restore from the trash) is a change, not a removal.
        removed = sorted({
            int(row[0])
            for row in conn.execute(
                "SELECT r.media_id FROM catalog_removed r WHERE r.seq > ?"
                f" AND NOT EXISTS (SELECT 1 FROM media m WHERE m.id = r.media_id){cap}",
                (seen,),
            )
        })
    finally:
        if opened:
            conn.execute("COMMIT")
    if limit is not None and len(changed) + len(removed) > limit:
        return None
    return Changes(now, changed, removed)


def set_mark(conn: sqlite3.Connection, name: str, seq: int) -> int:
    """Record that a persistent reader ``name`` holds the catalogue as of ``seq``.

    Returns the mark's token, to be stored with the reader's data and checked
    with :func:`has_mark`. Commits.
    """
    token = secrets.randbits(62)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS catalog_marks"
        " (name TEXT PRIMARY KEY, seq INTEGER NOT NULL, token INTEGER NOT NULL)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO catalog_marks (name, seq, token) VALUES (?, ?, ?)",
        (name, seq, token),
    )
    conn.commit()
    return token


def has_mark(conn: sqlite3.Connection, name: str, seq: int, token: int) -> bool:
    """Whether this catalogue is the one ``name`` was written from, at ``seq`` or later."""
    try:
        row = conn.execute(
            "SELECT seq, token FROM catalog_marks WHERE name = ?", (name,)
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if row is None or int(row[0]) != seq or int(row[1]) != token:
        return False
    return can_follow(conn, seq)


# Where each item came from (the phone folder it was backed up from, or the
# path it was imported from) is counted apart: it is read whole to make the
# albums by origin, and those change far less often than the items.
_ORIGINS_BUMP = "UPDATE catalog_state SET value = value + 1 WHERE key = 'origins';"
_ORIGIN_TRIGGERS = {
    "origins_seq_media_origins_insert": ("media_origins", "AFTER INSERT ON media_origins"),
    "origins_seq_media_origins_update": ("media_origins", "AFTER UPDATE ON media_origins"),
    "origins_seq_media_origins_delete": ("media_origins", "AFTER DELETE ON media_origins"),
    "origins_seq_device_sources_insert": ("device_sources", "AFTER INSERT ON device_sources"),
    "origins_seq_device_sources_update": ("device_sources", "AFTER UPDATE ON device_sources"),
    "origins_seq_device_sources_delete": ("device_sources", "AFTER DELETE ON device_sources"),
    "origins_seq_media_insert": (
        "media", "AFTER INSERT ON media WHEN COALESCE(NEW.source_path, '') != ''"
    ),
    "origins_seq_media_update": ("media", "AFTER UPDATE OF source_path ON media"),
    "origins_seq_media_delete": (
        "media", "AFTER DELETE ON media WHEN COALESCE(OLD.source_path, '') != ''"
    ),
}


# The albums by origin are kept in source_albums (core/features/smart_albums.py); these
# triggers queue the items whose origin changed, so only those are read again.
SOURCE_ALBUMS_TABLE = "source_albums"
SOURCE_ALBUMS_QUEUE = "source_albums_queue"
_QUEUE = f"INSERT OR IGNORE INTO {SOURCE_ALBUMS_QUEUE} (media_id) "
_SOURCE_MEDIA = "SELECT media_id FROM media_origins WHERE device_id = {0}.device_id AND source_id = {0}.source_id;"
_SOURCE_ALBUM_TRIGGERS = {
    "source_albums_media_origins_insert": (
        "media_origins", "AFTER INSERT ON media_origins", f"{_QUEUE}VALUES (NEW.media_id);"
    ),
    "source_albums_media_origins_update": (
        "media_origins", "AFTER UPDATE ON media_origins",
        f"{_QUEUE}VALUES (OLD.media_id); {_QUEUE}VALUES (NEW.media_id);",
    ),
    "source_albums_media_origins_delete": (
        "media_origins", "AFTER DELETE ON media_origins", f"{_QUEUE}VALUES (OLD.media_id);"
    ),
    "source_albums_device_sources_insert": (
        "device_sources", "AFTER INSERT ON device_sources", _QUEUE + _SOURCE_MEDIA.format("NEW")
    ),
    # A source is stamped on every sync; only a move of its folder matters.
    "source_albums_device_sources_update": (
        "device_sources",
        "AFTER UPDATE ON device_sources WHEN OLD.relative_path IS NOT NEW.relative_path"
        " OR OLD.device_id IS NOT NEW.device_id OR OLD.source_id IS NOT NEW.source_id",
        _QUEUE + _SOURCE_MEDIA.format("OLD") + " " + _QUEUE + _SOURCE_MEDIA.format("NEW"),
    ),
    "source_albums_device_sources_delete": (
        "device_sources", "AFTER DELETE ON device_sources", _QUEUE + _SOURCE_MEDIA.format("OLD")
    ),
    "source_albums_media_insert": (
        "media", "AFTER INSERT ON media WHEN COALESCE(NEW.source_path, '') != ''",
        f"{_QUEUE}VALUES (NEW.id);",
    ),
    "source_albums_media_update": (
        "media", "AFTER UPDATE OF source_path, id ON media",
        f"{_QUEUE}VALUES (OLD.id); {_QUEUE}VALUES (NEW.id);",
    ),
    "source_albums_media_delete": ("media", "AFTER DELETE ON media", f"{_QUEUE}VALUES (OLD.id);"),
}


def _origin_tables(conn: sqlite3.Connection) -> set[str]:
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name IN ('media_origins', 'device_sources', 'media')"
        )
    }
    if "media" in tables and "source_path" not in {
        row[1] for row in conn.execute("PRAGMA table_info(media)")
    }:
        tables.discard("media")
    return tables


def ensure_origins(conn: sqlite3.Connection) -> None:
    """Count origin changes with triggers, for the tables present. Idempotent."""
    tables = _origin_tables(conn)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS catalog_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
    )
    conn.execute("INSERT OR IGNORE INTO catalog_state (key, value) VALUES ('origins', 0)")
    for name, (table, event) in _ORIGIN_TRIGGERS.items():
        if table in tables:
            conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {event} BEGIN {_ORIGINS_BUMP} END")
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {SOURCE_ALBUMS_TABLE} (album TEXT NOT NULL,"
        " media_id INTEGER NOT NULL, PRIMARY KEY (album, media_id)) WITHOUT ROWID"
    )
    conn.execute(f"CREATE TABLE IF NOT EXISTS {SOURCE_ALBUMS_QUEUE} (media_id INTEGER PRIMARY KEY)")
    for name, (table, event, body) in _SOURCE_ALBUM_TRIGGERS.items():
        if table in tables:
            conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {event} BEGIN {body} END")


def source_albums_followed(conn: sqlite3.Connection) -> bool:
    """Whether every table that holds an origin queues its changes for source_albums."""
    tables = _origin_tables(conn)
    present = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'source_albums_%'"
        )
    }
    return all(
        table not in tables or name in present
        for name, (table, _event, _body) in _SOURCE_ALBUM_TRIGGERS.items()
    )


def origins_version(conn: sqlite3.Connection) -> int | None:
    """The count of origin changes; None when a table that matters is not counted.

    A restored backup can bring the count back; a cache that outlived the
    restore is only wrong if the count reaches its number again, with other
    data, before anyone reads it.
    """
    tables = _origin_tables(conn)
    present = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'origins_seq_%'"
        )
    }
    if any(table in tables and name not in present for name, (table, _e) in _ORIGIN_TRIGGERS.items()):
        return None
    return current(conn, "origins")
