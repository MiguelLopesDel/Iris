"""What changed in a catalogue since a given moment, without a log that grows.

Everything that keeps a derived copy of the catalogue -- the search engine's
columns, the vector sidecars -- used to learn that *something* changed and had
one way to catch up: read everything again. That made the cost of a small
change (one upload, one rename, one AI result) grow with the library.

The contract here is the one Android's MediaStore and Syncthing use, a
generation number per row:

- ``catalog_state['seq']`` counts changes; triggers bump it on every insert,
  update or delete of an item or of its vectors.
- ``memes.changed_seq`` holds the number of the item's last change. It is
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
_STAMP = f"UPDATE memes SET changed_seq = {_CURRENT} WHERE id = %s;"

# Trigger name -> (event, body). Any column of an item counts: what a reader
# keeps of an item is its business, and a reader asked to re-read one row it
# did not need has lost microseconds, where one that missed a change serves
# stale data.
_TRIGGERS = {
    "memes_seq_insert": ("AFTER INSERT ON memes", _NEXT + _STAMP % "NEW.id"),
    # The WHEN stops the stamp itself from counting as another change.
    "memes_seq_update": (
        "AFTER UPDATE ON memes WHEN NEW.changed_seq IS OLD.changed_seq",
        _NEXT + _STAMP % "NEW.id",
    ),
    "memes_seq_delete": (
        "AFTER DELETE ON memes",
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
# What the previous scheme left: one random version of all the vectors, which
# said that something changed and never what.
_RETIRED_TRIGGERS = (
    "media_vectors_version_insert",
    "media_vectors_version_delete",
    "media_vectors_version_update",
)


def ensure(conn: sqlite3.Connection) -> None:
    """Create the counters, the removal table and the triggers. Idempotent.

    Needs ``memes`` and ``media_vectors``; ``changed_seq`` is added when the
    table lacks it, and faces are followed when their table exists. Items
    present before this ran carry 0, which every reader that starts from
    scratch has read anyway.
    """
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "changed_seq" not in {row[1] for row in conn.execute("PRAGMA table_info(memes)")}:
        conn.execute("ALTER TABLE memes ADD COLUMN changed_seq INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS catalog_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS catalog_removed"
        " (seq INTEGER PRIMARY KEY, media_id INTEGER NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memes_changed_seq ON memes(changed_seq)")
    for key in ("seq", "faces"):
        conn.execute("INSERT OR IGNORE INTO catalog_state (key, value) VALUES (?, 0)", (key,))
    for name in _RETIRED_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute("DELETE FROM catalog_state WHERE key = 'vectors'")
    for name, (event, body) in _TRIGGERS.items():
        if name.startswith("faces_") and "faces" not in tables:
            continue
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {event} BEGIN {body} END")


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
                f"SELECT id FROM memes WHERE changed_seq > ?{cap}", (seen,)  # noqa: S608
            )
        )
        # An id deleted and then put back (a restore from the trash) is a change, not a removal.
        removed = sorted({
            int(row[0])
            for row in conn.execute(
                "SELECT r.media_id FROM catalog_removed r WHERE r.seq > ?"
                f" AND NOT EXISTS (SELECT 1 FROM memes m WHERE m.id = r.media_id){cap}",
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
    "origins_seq_memes_insert": (
        "memes", "AFTER INSERT ON memes WHEN COALESCE(NEW.source_path, '') != ''"
    ),
    "origins_seq_memes_update": ("memes", "AFTER UPDATE OF source_path ON memes"),
    "origins_seq_memes_delete": (
        "memes", "AFTER DELETE ON memes WHEN COALESCE(OLD.source_path, '') != ''"
    ),
}


def _origin_tables(conn: sqlite3.Connection) -> set[str]:
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name IN ('media_origins', 'device_sources', 'memes')"
        )
    }
    if "memes" in tables and "source_path" not in {
        row[1] for row in conn.execute("PRAGMA table_info(memes)")
    }:
        tables.discard("memes")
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
