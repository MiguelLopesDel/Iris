"""What AI processing ran on each item, so nothing looks done that is not (ADR 0002).

Whether an item had a step used to be read from its columns: a vector means it
was processed. Faces could not be read that way -- no faces is both "nobody in
this photo" and "detection never ran or failed" -- so items imported with a
description but without faces were never offered again. A row here says a
step ran (``done``, even when it found nothing), failed (``failed``, with how
often and why) or was asked for again (``requested``).

Only ``faces`` is read from this table to decide what is pending; vectors and
captions are still read from their columns, which already tell. ``full`` is a
request to process an item again as a whole ("Analyse again").

The module imports nothing heavy: the indexer, the worker and the server all
write here.
"""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable

FACES = "faces"
FULL = "full"

DONE = "done"
FAILED = "failed"
REQUESTED = "requested"

#: Raised when a step's pipeline improves: every item becomes pending for it again.
VERSIONS = {FACES: 1}

#: Failed this often, a step stops being offered for the item.
MAX_FAILURES = 3

# Priority among pending steps: an item someone asked about, a step never
# run, a whole library asked again.
PRIORITY_ITEM = 1
PRIORITY_MISSING = 2
PRIORITY_LIBRARY = 3

PRODUCER_SERVER = "server"

# Files with no picture to find faces in. .ogg is left out: it may be a video.
_NO_PICTURE_SUFFIXES = (".mp3", ".opus", ".flac", ".wav", ".aac", ".m4a", ".svg")


def ensure_table(conn: sqlite3.Connection) -> None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ai_steps'"
    ).fetchone()
    if exists:
        return
    with conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS ai_steps (
                   meme_id INTEGER NOT NULL,
                   step TEXT NOT NULL,
                   status TEXT NOT NULL,
                   version INTEGER NOT NULL DEFAULT 0,
                   attempts INTEGER NOT NULL DEFAULT 0,
                   error TEXT NOT NULL DEFAULT '',
                   priority INTEGER NOT NULL DEFAULT 2,
                   producer TEXT NOT NULL DEFAULT '',
                   device_id TEXT NOT NULL DEFAULT '',
                   via TEXT NOT NULL DEFAULT '',
                   found INTEGER NOT NULL DEFAULT 0,
                   updated_at REAL NOT NULL,
                   PRIMARY KEY (meme_id, step),
                   FOREIGN KEY (meme_id) REFERENCES memes(id) ON DELETE CASCADE
               )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_steps_step ON ai_steps(step, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_steps_device ON ai_steps(device_id)")
        # What the columns already prove: an item with faces had detection run.
        # Items without faces stay without a row, pending: it cannot be told
        # whether detection ran on them.
        has_faces = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'faces'"
        ).fetchone()
        if has_faces:
            conn.execute(
                """INSERT OR IGNORE INTO ai_steps (meme_id, step, status, version, found, updated_at)
                   SELECT meme_id, ?, ?, ?, COUNT(*), ? FROM faces GROUP BY meme_id""",
                (FACES, DONE, VERSIONS[FACES], time.time()),
            )


def record(
    conn: sqlite3.Connection, meme_id: int, step: str, status: str, *, error: str = "",
    producer: str = PRODUCER_SERVER, device_id: str = "", via: str = "", found: int = 0,
) -> None:
    """Write what a step did. A failure counts towards MAX_FAILURES; success resets it."""
    ensure_table(conn)
    version = VERSIONS.get(step, 0)
    conn.execute(
        """INSERT INTO ai_steps (meme_id, step, status, version, attempts, error, priority,
                                 producer, device_id, via, found, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(meme_id, step) DO UPDATE SET
               status = excluded.status, version = excluded.version,
               attempts = CASE WHEN excluded.status = 'failed' THEN ai_steps.attempts + 1 ELSE 0 END,
               error = excluded.error, producer = excluded.producer, device_id = excluded.device_id,
               via = excluded.via, found = excluded.found, updated_at = excluded.updated_at""",
        (meme_id, step, status, version, 1 if status == FAILED else 0, error[:300],
         PRIORITY_MISSING, producer, device_id, via, found, time.time()),
    )


def request(conn: sqlite3.Connection, step: str, meme_ids: Iterable[int] | None = None,
            *, priority: int = PRIORITY_ITEM) -> int:
    """Ask for a step again, on some items or (``None``) every item with a picture.

    A failed step asked again starts over. Returns how many items it covers.
    """
    ensure_table(conn)
    now = time.time()
    with conn:
        if meme_ids is None:
            cursor = conn.execute(
                f"""INSERT INTO ai_steps (meme_id, step, status, priority, updated_at)
                    SELECT m.id, ?, ?, ?, ? FROM memes m WHERE {has_picture_sql()}
                    ON CONFLICT(meme_id, step) DO UPDATE SET status = excluded.status,
                        priority = excluded.priority, attempts = 0, error = '',
                        updated_at = excluded.updated_at""",
                (step, REQUESTED, priority, now),
            )
            return cursor.rowcount
        ids = list(meme_ids)
        conn.executemany(
            """INSERT INTO ai_steps (meme_id, step, status, priority, updated_at) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(meme_id, step) DO UPDATE SET status = excluded.status,
                   priority = MIN(ai_steps.priority, excluded.priority), attempts = 0, error = '',
                   updated_at = excluded.updated_at""",
            [(meme_id, step, REQUESTED, priority, now) for meme_id in ids],
        )
        return len(ids)


def clear(conn: sqlite3.Connection, meme_id: int, step: str) -> None:
    """Drop a finished request (``full``): the item is as any other again."""
    conn.execute("DELETE FROM ai_steps WHERE meme_id = ? AND step = ?", (meme_id, step))


def has_picture_sql(alias: str = "m") -> str:
    """SQL: the item may show faces (not an audio file or a drawing)."""
    name = f"lower(COALESCE({alias}.arquivo, ''))"
    return "(" + " AND ".join(f"{name} NOT LIKE '%{suffix}'" for suffix in _NO_PICTURE_SUFFIXES) + ")"


def faces_pending_sql(alias: str = "m") -> str:
    """SQL: face detection is still to run on this item (see the module docstring)."""
    return (
        f"({has_picture_sql(alias)} AND NOT EXISTS (SELECT 1 FROM ai_steps s"
        f" WHERE s.meme_id = {alias}.id AND s.step = '{FACES}' AND ("
        f"(s.status = '{DONE}' AND s.version >= {VERSIONS[FACES]})"
        f" OR (s.status = '{FAILED}' AND s.attempts >= {MAX_FAILURES}))))"
    )


def faces_priority_sql(alias: str = "m") -> str:
    """SQL: the order of an item pending faces (lower first)."""
    return (
        f"COALESCE((SELECT s.priority FROM ai_steps s WHERE s.meme_id = {alias}.id"
        f" AND s.step = '{FACES}' AND s.status = '{REQUESTED}'), {PRIORITY_MISSING})"
    )


def full_requested_sql(alias: str = "m") -> str:
    """SQL: someone asked for this item to be processed again as a whole."""
    return (
        f"EXISTS (SELECT 1 FROM ai_steps s WHERE s.meme_id = {alias}.id"
        f" AND s.step = '{FULL}' AND s.status = '{REQUESTED}')"
    )
