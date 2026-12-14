"""Rewrite an idle catalogue in order, so a hard disk reads it in long runs.

SQLite puts a new or changed row in whatever page is free, so after months of
small writes (an upload here, a face there) the pages of one table or index
lie all over the file. A scan that reads N pages then costs N seeks on a
hard disk instead of one long read. ``VACUUM`` rewrites the file table by
table and index by index, each in order, and drops the free pages; on a
copy-on-write filesystem (btrfs) the rewrite also lands in fresh extents
instead of the scattered ones months of in-place writes left behind. The
word index is merged into one segment first, so each word's list is one run.

The rewrite keeps every row, id and change number: the engine, the vector
sidecars and everything following ``changed_seq`` see no change. It blocks
other writers while it runs, so it runs only while the server is idle, at
most once per interval, and only when the catalogue changed since the last
rewrite. Free space is checked first: ``VACUUM`` needs room for a second copy.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from core.search import text_index

REWRITTEN_AT = "layout_rewritten_at"  # unix seconds of the last rewrite
REWRITTEN_SEQ = "layout_rewritten_seq"  # the catalogue's change number then
# VACUUM writes a temporary copy and then the file again (through the WAL).
_ROOM_FACTOR = 2.2


@dataclass(frozen=True)
class Outcome:
    path: Path
    rewritten: bool
    reason: str = ""
    seconds: float = 0.0
    bytes_before: int = 0
    bytes_after: int = 0


def _state(conn: sqlite3.Connection) -> dict[str, int]:
    try:
        rows = conn.execute(
            "SELECT key, value FROM catalog_state WHERE key IN ('seq', ?, ?)",
            (REWRITTEN_AT, REWRITTEN_SEQ),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {str(key): int(value) for key, value in rows}


def due(conn: sqlite3.Connection, now: float, every_days: float) -> bool:
    """True when the interval passed and the catalogue changed since the last rewrite."""
    if every_days <= 0:
        return False
    state = _state(conn)
    if "seq" not in state:  # not a catalogue (or one too old to follow changes)
        return False
    if REWRITTEN_AT in state:
        if state.get("seq") == state.get(REWRITTEN_SEQ):
            return False
        return now - state[REWRITTEN_AT] >= every_days * 86400
    return True


def _size(db_path: Path) -> int:
    """The file and its write-ahead log: recent writes live in the log until a checkpoint."""
    wal = db_path.with_name(db_path.name + "-wal")
    return db_path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)


def _room_for(db_path: Path) -> bool:
    needed = int(_size(db_path) * _ROOM_FACTOR)
    for folder in {db_path.parent, Path(tempfile.gettempdir())}:
        if shutil.disk_usage(folder).free < needed:
            return False
    return True


def rewrite(db_path: Path, *, now: float | None = None, every_days: float = 7.0,
            busy_seconds: float = 5.0) -> Outcome:
    """Rewrite ``db_path`` in order when :func:`due`; never raises for a busy catalogue."""
    db_path = Path(db_path)
    if not db_path.is_file():
        return Outcome(db_path, False, "missing")
    stamp = time.time() if now is None else now
    conn = sqlite3.connect(db_path, timeout=busy_seconds, isolation_level=None)
    try:
        if not due(conn, stamp, every_days):
            return Outcome(db_path, False, "not due")
        if not _room_for(db_path):
            return Outcome(db_path, False, "no room")
        before = _size(db_path)
        seq = _state(conn).get("seq")
        started = time.monotonic()
        try:
            # The word index first: one segment, so the VACUUM lays each word's
            # list of items out in one run (see text_index.optimize).
            conn.execute("BEGIN IMMEDIATE")
            try:
                text_index.optimize(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("VACUUM")
        except sqlite3.OperationalError as exc:  # another writer held on: next time
            return Outcome(db_path, False, f"busy: {exc}")
        # Move the rewritten pages from the WAL into the file now, while idle.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO catalog_state (key, value) VALUES (?, ?)",
                [(REWRITTEN_AT, int(stamp)), (REWRITTEN_SEQ, int(seq))],
            )
        except sqlite3.OperationalError as exc:
            return Outcome(db_path, True, f"rewritten, not recorded: {exc}",
                           time.monotonic() - started, before, _size(db_path))
        return Outcome(db_path, True, "", time.monotonic() - started, before,
                       _size(db_path))
    finally:
        conn.close()
