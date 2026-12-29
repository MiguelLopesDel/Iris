"""Remote AI processing: another computer computes what this server cannot.

Uploads are always catalogued without AI: no embeddings, OCR, taxonomy or
faces, so search cannot reach them until someone fills them in. Where that is
not this server (core/ai/ai_fallback), a worker on a computer with a GPU (``desktop/iris_ai_worker.py``) signs in as a
device of one account and pulls that library's items lacking AI: it claims a
batch, downloads the originals, runs the same indexer pipeline with the same
model, and posts back the columns and faces the server would have written.

The queue is not a separate list but the catalogue itself: an item without an
image embedding is pending. ``ai_jobs`` only holds leases (who is working on
what, until when) and failures, so a worker that disappears gives its items
back when the lease runs out, and a file the pipeline cannot read stops being
offered after a few attempts instead of looping forever.

Nothing a worker sends is trusted as-is: the item must be leased to that
device, the model must be this library's, vectors must have the declared
width and be finite, and only the AI columns are written.
"""
from __future__ import annotations

import base64
import binascii
import io
import json
import math
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from core.ai import ai_steps, model_migration
from core.catalog import catalog_changes, media_vectors

LEASE_SECONDS = 15 * 60
MAX_ATTEMPTS = 3
MAX_CLAIM = 32
_MAX_TEXT = 20_000
_MAX_FACES = 64
_MAX_FACE_THUMB = 256 * 1024
_FACE_DIM = 512

# Text columns the pipeline fills, and the integer ones; nothing else is written.
TEXT_COLUMNS = (
    "texto_extraido", "ocr_normalized", "descricao_ia", "tags", "visual_json",
    "objects", "style", "source_work", "humor", "context",
)
INT_COLUMNS = ("width", "height", "schema_version")


class AiJobError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


#: A job's work: the whole pipeline, face detection alone on an item that has the rest,
#: or, while the library moves to another model, only that model's vectors for an item
#: that already has its AI (its text is sent along for the description vector).
STEPS_ALL = ("all",)
STEPS_FACES = (ai_steps.FACES,)
VECTORS = "vectors"
STEPS_VECTORS = (VECTORS,)


@dataclass(frozen=True)
class Job:
    media_id: int
    filename: str
    size: int
    sha256: str
    steps: tuple[str, ...] = STEPS_ALL
    #: Whether the library's owner lets faces be looked for: a worker skips detection when not.
    faces: bool = True
    #: For a vectors job, the text its description vector is computed from (embedding_text).
    text: dict[str, str] | None = None


def ensure_table(conn: sqlite3.Connection) -> None:
    model_migration.ensure_tables(conn)
    ai_steps.ensure_table(conn)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS ai_jobs (
               meme_id INTEGER PRIMARY KEY,
               device_id TEXT NOT NULL DEFAULT '',
               lease_expires_at REAL NOT NULL DEFAULT 0,
               attempts INTEGER NOT NULL DEFAULT 0,
               last_error TEXT NOT NULL DEFAULT '',
               FOREIGN KEY (meme_id) REFERENCES media(id) ON DELETE CASCADE
           )"""
    )
    # Who wrote an item's AI data from a worker (ADR 0002, decision 6). An
    # item without a row was processed by this server, or before this record
    # existed, and is the instance's own.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS ai_producers (
               meme_id INTEGER PRIMARY KEY,
               producer TEXT NOT NULL,
               device_id TEXT NOT NULL,
               faces INTEGER NOT NULL DEFAULT 0,
               produced_at REAL NOT NULL,
               FOREIGN KEY (meme_id) REFERENCES media(id) ON DELETE CASCADE
           )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_producers_device ON ai_producers(device_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_producers_time ON ai_producers(producer, produced_at)")
    _ensure_queue_counter(conn)
    _ensure_queue_order(conn)


# -- Knowing there is nothing to do without looking at every item -----------
# Which items are pending is a question about every item of the library (its
# vectors, its caption, its steps). An idle worker asks it every few seconds,
# and so does the status it shows; on a library with nothing left to do the
# answer was a full pass each time. What the answer depends on is counted:
# the catalogue's changes (core/catalog_changes) and, here, every write to the
# leases, the steps and the next model's vectors. While those counts stand
# still, the last answer stands too; an empty claim also until the next lease
# runs out, which gives an item back without any write.
_QUEUE_TABLES = ("ai_jobs", "ai_steps", "embedding_next")
_QUEUE_EVENTS = ("INSERT", "UPDATE", "DELETE")
_QUEUE_BUMP = "UPDATE catalog_state SET value = value + 1 WHERE key = 'ai_queue';"
_quiet_lock = threading.Lock()
_quiet: dict[tuple, tuple[tuple, float, Any]] = {}
_QUIET_MAX = 256


def _ensure_queue_counter(conn: sqlite3.Connection) -> None:
    started = conn.in_transaction
    conn.execute(
        "CREATE TABLE IF NOT EXISTS catalog_state (key TEXT PRIMARY KEY, value INTEGER NOT NULL)"
    )
    if conn.execute("SELECT 1 FROM catalog_state WHERE key = 'ai_queue'").fetchone() is None:
        conn.execute("INSERT OR IGNORE INTO catalog_state (key, value) VALUES ('ai_queue', 0)")
    for table in _QUEUE_TABLES:
        for event in _QUEUE_EVENTS:
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS ai_queue_count_{table}_{event.lower()}"
                f" AFTER {event} ON {table} BEGIN {_QUEUE_BUMP} END"
            )
    if not started and conn.in_transaction:
        conn.commit()


def _queue_state(conn: sqlite3.Connection) -> tuple | None:
    """What the pending items depend on, as one comparable value; None when not all of it is counted."""
    triggers = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'ai_queue_count_%'"
    ).fetchone()[0]
    if triggers < len(_QUEUE_TABLES) * len(_QUEUE_EVENTS):
        return None
    seq = catalog_changes.current(conn)
    queue = catalog_changes.current(conn, "ai_queue")
    if seq is None or queue is None:
        return None
    database = next((str(r[2]) for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
    return (database, seq, queue, _faces_allowed(conn))


def _remembered(key: tuple, state: tuple | None, now: float) -> tuple[bool, Any]:
    if state is None:
        return False, None
    with _quiet_lock:
        entry = _quiet.get(key)
    if entry is not None and entry[0] == state and now < entry[1]:
        return True, entry[2]
    return False, None


def _remember(key: tuple, state: tuple | None, until: float, value: Any) -> None:
    if state is None:
        return
    with _quiet_lock:
        _quiet[key] = (state, until, value)
        while len(_quiet) > _QUIET_MAX:
            _quiet.pop(next(iter(_quiet)))


def _next_lease_end(conn: sqlite3.Connection, now: float) -> float:
    row = conn.execute("SELECT MIN(lease_expires_at) FROM ai_jobs WHERE lease_expires_at > ?", (now,)).fetchone()
    return float(row[0]) if row and row[0] is not None else math.inf


#: The device id this server leases items under when it processes them itself (ADR 0003).
SERVER_DEVICE = "iris-server"
#: A worker signed in by an administrator: the instance's own processing.
PRODUCER_INSTANCE = "instance"
#: A worker signed in by the library's owner, a member: that member's claim.
PRODUCER_MEMBER = "member"

# What a member's worker may write into its library per rolling hour. Work is
# withheld at claim time once a limit is reached, never refused at result
# time: a refused result counts as a failed attempt, and three of those take
# the item out of the queue for good. A fast GPU does a few items a second.
MEMBER_ITEMS_PER_HOUR = 20_000
MEMBER_FACES_PER_HOUR = 40_000
_HOUR = 3600.0


_NO_AI = (
    "NOT EXISTS (SELECT 1 FROM media_vectors v"
    " WHERE v.media_id = m.id AND length(v.embedding) > 0)"
)


SELECTIONS = ("", "new", "processed")

# Without a real caption: nothing after "Visual:", or the "N/A" a pipeline
# without a caption model wrote. Those items were catalogued with
# caption_model="none" (uploads and workers alike) and, having an image
# embedding, were never offered again; search reads the caption.
_CAPTION = "trim(substr(m.descricao_ia, instr(m.descricao_ia, 'Visual:') + 7))"
_NO_CAPTION = (
    f"NOT (instr(COALESCE(m.descricao_ia, ''), 'Visual:') > 0 AND length({_CAPTION}) > 3"
    f" AND {_CAPTION} NOT LIKE 'N/A%')"
)
NO_CAPTION_ERROR = "sem legenda"


def has_caption(description: str | None) -> bool:
    """The Python side of _NO_CAPTION, for a description a worker sent."""
    text = description or ""
    if "Visual:" not in text:
        return False
    caption = text.partition("Visual:")[2].strip()
    return len(caption) > 3 and not caption.startswith("N/A")


def _open_to(wanted: str) -> str:
    """SQL: the item may be handed out (parameters: MAX_ATTEMPTS, NO_CAPTION_ERROR).

    Its attempts are not used up. An item marked as having no caption to write
    did not fail: the mark keeps it from being offered for a caption again,
    and not from work it is ``wanted`` for besides that.
    """
    return f"(COALESCE(j.attempts, 0) < ? OR (j.last_error = ? AND ({wanted})))"


_OPEN_PARAMS = (MAX_ATTEMPTS, NO_CAPTION_ERROR)


# Faces asked for or failed, not merely never looked for: what a worker that
# does not say whether it looked leaves behind would be offered forever.
_FACES_RECORDED = f"EXISTS (SELECT 1 FROM ai_steps f WHERE f.meme_id = m.id AND f.step = '{ai_steps.FACES}')"


def _wanted_besides_caption(target: str) -> str:
    # While moving to another model, every item needs its new vectors.
    return "1" if target else f"{_NO_AI} OR {ai_steps.full_requested_sql()}"


def _pending_where(target: str, only: str = "", captions: bool = False) -> tuple[str, tuple]:
    """Items still to process: without AI or, while moving, without new vectors.

    With ``captions`` (a worker that writes them), also items that have AI but
    no caption; "new" still means no AI at all.

    While moving, ``only`` narrows a trial: "new" takes items with no AI at
    all (they gain the most), "processed" items that already have it (they
    can be compared with the current model side by side).
    """
    if only not in SELECTIONS:
        raise AiJobError(400, "Seleção inválida")
    if target:
        where = "NOT EXISTS (SELECT 1 FROM embedding_next n WHERE n.meme_id = m.id AND n.model_name = ?)"
        if only == "new":
            where = f"{where} AND {_NO_AI}"
        elif only == "processed":
            where = f"{where} AND NOT {_NO_AI}"
        return where, (target,)
    # No image embedding yet (NULL, or an empty placeholder), or asked again.
    if only == "new":
        return _NO_AI, ()
    asked = ai_steps.full_requested_sql()
    if captions:
        return f"({_NO_AI} OR {asked} OR {_NO_CAPTION})", ()
    return f"({_NO_AI} OR {asked})", ()


# -- The order of the pending items, kept ------------------------------------
# Pending is a negative question (no vector, no caption, faces never looked
# for), so finding the next items read every item of the library and sorted
# what it found: about 25 s per claim at a million items, every claim while a
# worker runs. ai_queue_order keeps each pending item with its place in the
# claim order, and is brought up to date from what changed since: items by
# their change number (core/catalog_changes), steps through ai_queue_dirty,
# which triggers fill. A claim then walks that order and stops at its limit;
# each item is still checked against the same conditions as before, so the
# order can only make a claim faster, never offer an item that is not pending.
# Not INSERT OR IGNORE: the conflict clause of the statement that fired a
# trigger overrides the trigger's own, and ai_steps is written with upserts.
_ORDER_TRIGGERS = {
    f"ai_queue_mark_steps_{event.lower()}": (
        f"AFTER {event} ON ai_steps",
        f"INSERT INTO ai_queue_dirty (meme_id) SELECT {row}.meme_id"
        f" WHERE NOT EXISTS (SELECT 1 FROM ai_queue_dirty WHERE meme_id = {row}.meme_id);",
    )
    for event, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD"))
}
_ORDER_CHUNK = 500
# Items classified per transaction while building: about half a second each.
_BUILD_BLOCK = 20_000


def _classify_sql() -> str:
    """Each item's place: its claim tier (0 no AI, 1 asked again, 2 no caption) and faces priority."""
    return f"""SELECT m.id,
                   CASE WHEN {_NO_AI} THEN 0 WHEN {ai_steps.full_requested_sql()} THEN 1
                        WHEN {_NO_CAPTION} THEN 2 END AS tier,
                   CASE WHEN NOT {_NO_AI} AND {ai_steps.faces_pending_sql()}
                        THEN {ai_steps.faces_priority_sql()} END AS faces_priority,
                   COALESCE(m.file_mtime, 0)
               FROM media m"""


def _definition() -> str:
    """Changes when a release changes what pending means; the kept order is then built again."""
    import hashlib

    return hashlib.sha256(_classify_sql().encode()).hexdigest()[:16]


def _ensure_queue_order(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS ai_queue_order (
               meme_id INTEGER PRIMARY KEY,
               tier INTEGER,
               faces_priority INTEGER,
               mtime REAL NOT NULL
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_queue_tier ON ai_queue_order(tier, mtime DESC, meme_id DESC)"
        " WHERE tier IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_queue_faces"
        " ON ai_queue_order(faces_priority, mtime DESC, meme_id DESC) WHERE faces_priority IS NOT NULL"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS ai_queue_dirty (meme_id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE IF NOT EXISTS ai_queue_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for name, (event, body) in _ORDER_TRIGGERS.items():
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {event} BEGIN {body} END")
    if conn.in_transaction:
        conn.commit()


def _place(conn: sqlite3.Connection, ids: list[int]) -> None:
    """Put these items where they belong in the kept order, or out of it."""
    for start in range(0, len(ids), _ORDER_CHUNK):
        chunk = ids[start:start + _ORDER_CHUNK]
        marks = ",".join("?" * len(chunk))
        conn.execute(f"DELETE FROM ai_queue_order WHERE meme_id IN ({marks})", chunk)  # noqa: S608
        conn.execute(
            f"""INSERT INTO ai_queue_order (meme_id, tier, faces_priority, mtime)
                SELECT * FROM ({_classify_sql()} WHERE m.id IN ({marks}))
                WHERE tier IS NOT NULL OR faces_priority IS NOT NULL""",  # noqa: S608
            chunk,
        )


def _build_order(conn: sqlite3.Connection) -> None:
    """Build the kept order when it is missing or stale, a block of items per transaction.

    Built in one statement it held the write lock for the whole pass (about
    25 s at a million items) and uploads waiting on it failed. Each block
    commits; what changes meanwhile carries a change number after the one
    noted at the start, so following the changes afterwards catches it up.
    """
    seq = catalog_changes.current(conn)
    if seq is None:
        return
    meta = dict(conn.execute("SELECT key, value FROM ai_queue_meta").fetchall())
    if (
        meta.get("definition") == _definition() and "seq" in meta
        and catalog_changes.can_follow(conn, int(meta["seq"]))
    ):
        return
    with conn:
        conn.execute("DELETE FROM ai_queue_meta")
        conn.execute("DELETE FROM ai_queue_order")
        conn.execute("DELETE FROM ai_queue_dirty")
    highest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM media").fetchone()[0]
    for low in range(0, highest + 1, _BUILD_BLOCK):
        with conn:
            conn.execute(
                f"""INSERT OR REPLACE INTO ai_queue_order (meme_id, tier, faces_priority, mtime)
                    SELECT * FROM ({_classify_sql()} WHERE m.id BETWEEN ? AND ?)
                    WHERE tier IS NOT NULL OR faces_priority IS NOT NULL""",  # noqa: S608
                (low, low + _BUILD_BLOCK - 1),
            )
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO ai_queue_meta (key, value) VALUES (?, ?)",
            [("seq", str(seq)), ("definition", _definition())],
        )


def _follow_order(conn: sqlite3.Connection) -> bool:
    """Bring the kept order up to date, inside the caller's write transaction.

    False when there is no order to follow (a catalogue that does not count
    its changes, or one built by another release): callers then read the
    items themselves.
    """
    seq = catalog_changes.current(conn)
    meta = dict(conn.execute("SELECT key, value FROM ai_queue_meta").fetchall())
    if seq is None or meta.get("definition") != _definition() or "seq" not in meta:
        return False
    seen = int(meta["seq"])
    if not catalog_changes.can_follow(conn, seen):
        return False
    dirty = [row[0] for row in conn.execute("SELECT meme_id FROM ai_queue_dirty")]
    if seen == seq and not dirty:
        return True
    changed = [row[0] for row in conn.execute("SELECT id FROM media WHERE changed_seq > ?", (seen,))]
    removed = [row[0] for row in conn.execute("SELECT media_id FROM catalog_removed WHERE seq > ?", (seen,))]
    _place(conn, sorted(set(changed) | set(dirty) | set(removed)))
    conn.execute("DELETE FROM ai_queue_dirty")
    conn.execute("UPDATE ai_queue_meta SET value = ? WHERE key = 'seq'", (str(seq),))
    return True


def _highest_tier(only: str, captions: bool) -> int:
    if only == "new":
        return 0
    return 2 if captions else 1


def pending_count(
    conn: sqlite3.Connection, target: str = "", only: str = "", captions: bool = False,
    faces: bool = False,
) -> int:
    """Items waiting for a worker; with ``faces``, also those waiting for face detection alone."""
    ensure_table(conn)
    key = ("count", target, only, bool(captions), bool(faces))
    state = _queue_state(conn)
    known, count = _remembered(key, state, 0.0)
    if known:
        return count
    with_faces = faces and not target and only == "" and _faces_allowed(conn)
    if not target:
        _build_order(conn)
        with conn:
            followed = _follow_order(conn)
        if followed:
            count = conn.execute(
                f"""SELECT COUNT(*) FROM ai_queue_order q LEFT JOIN ai_jobs j ON j.meme_id = q.meme_id
                   WHERE (q.tier <= ? OR (? AND q.faces_priority IS NOT NULL))
                     AND {_open_to(f"q.tier <= 1 OR (? AND q.faces_priority IS NOT NULL AND {_FACES_RECORDED.replace('m.id', 'q.meme_id')})")}""",
                (_highest_tier(only, captions), int(with_faces), *_OPEN_PARAMS, int(with_faces)),
            ).fetchone()[0]
            _remember(key, state, math.inf, count)
            return count
    where, params = _pending_where(target, only, captions)
    wanted = _wanted_besides_caption(target)
    if with_faces:
        where = f"({where} OR (NOT {_NO_AI} AND {ai_steps.faces_pending_sql()}))"
        wanted = f"{wanted} OR ({ai_steps.faces_pending_sql()} AND {_FACES_RECORDED})"
    count = conn.execute(
        f"""SELECT COUNT(*) FROM media m LEFT JOIN ai_jobs j ON j.meme_id = m.id
            WHERE {where} AND {_open_to(wanted)}""",
        (*params, *_OPEN_PARAMS),
    ).fetchone()[0]
    # The count does not depend on time: attempts change only by a write.
    _remember(key, state, math.inf, count)
    return count


def claim(
    conn: sqlite3.Connection, device_id: str, limit: int, now: float | None = None, target: str = "",
    only: str = "", captions: bool = False, faces: bool = False, ahead: bool = False,
    vectors: bool = False,
) -> list[Job]:
    """Lease up to ``limit`` pending items to this device.

    In tiers (ADR 0002): items with no AI at all, then items someone asked to
    analyse again, then items missing a caption, each newest first -- what was
    just synced is what someone is about to look for. With ``faces`` (a worker
    that can run face detection alone), items that have everything else but
    whose faces were never looked for come last, an item asked about before
    one never run, before a whole library asked again.

    With ``vectors`` (a worker that can compute the vectors alone), an item
    that already has its AI is offered, while the library moves to ``target``,
    as a vectors job carrying its text: only the new model's vectors are
    missing, and running OCR and captions again for them took about fifteen
    times as long. Without it, every item is a whole-pipeline job, as before.

    An item leased to another device is skipped until its lease runs out; one
    already leased to this device is offered again (a worker that restarted),
    except with ``ahead``: a worker claiming its next batch while earlier ones
    are still being processed or sent, which would otherwise get them twice.
    """
    now = time.time() if now is None else now
    limit = max(1, min(MAX_CLAIM, int(limit)))
    ensure_table(conn)
    quiet_key = ("claim", target, only, bool(captions), bool(faces), device_id, bool(ahead), bool(vectors))
    state = _queue_state(conn)
    if _remembered(quiet_key, state, now)[0]:
        return []
    where, params = _pending_where(target, only, captions)
    not_leased = "(j.meme_id IS NULL OR j.lease_expires_at < ?"
    free_params: tuple = (*_OPEN_PARAMS, now)
    if ahead:
        not_leased += ")"
    else:
        not_leased += " OR j.device_id = ?)"
        free_params += (device_id,)
    free = f"{_open_to(_wanted_besides_caption(target))} AND {not_leased}"
    free_for_faces = f"{_open_to(_FACES_RECORDED)} AND {not_leased}"
    columns = (
        "m.id, COALESCE(m.arquivo, ''), COALESCE(m.file_size, 0), COALESCE(m.content_hash, ''),"
        f" NOT {_NO_AI}"
    )
    if not target:
        _build_order(conn)
    with conn:
        if not conn.in_transaction:
            # Claims of two workers take turns: the second sees the first's leases.
            conn.execute("BEGIN IMMEDIATE")
        followed = not target and _follow_order(conn)
        if followed:
            # The kept order drives the loop (CROSS JOIN), so the walk stops at the limit.
            rows = conn.execute(
                f"""SELECT {columns}
                    FROM ai_queue_order q CROSS JOIN media m ON m.id = q.meme_id
                    LEFT JOIN ai_jobs j ON j.meme_id = q.meme_id
                    WHERE q.tier IS NOT NULL AND q.tier <= ? AND {where} AND {free}
                    ORDER BY q.tier, q.mtime DESC, q.meme_id DESC
                    LIMIT ?""",  # noqa: S608
                (_highest_tier(only, captions), *params, *free_params, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                f"""SELECT {columns}
                    FROM media m LEFT JOIN ai_jobs j ON j.meme_id = m.id
                    WHERE {where} AND {free}
                    ORDER BY CASE WHEN {_NO_AI} THEN 0 WHEN {ai_steps.full_requested_sql()} THEN 1 ELSE 2 END,
                             COALESCE(m.file_mtime, 0) DESC, m.id DESC
                    LIMIT ?""",  # noqa: S608
                (*params, *free_params, limit),
            ).fetchall()
        allowed = _faces_allowed(conn)
        only_vectors = bool(target) and vectors
        texts = _embedding_texts(conn, [int(r[0]) for r in rows if r[4]]) if only_vectors else {}
        jobs = [
            Job(int(r[0]), str(r[1]), int(r[2]), str(r[3]), STEPS_VECTORS, allowed, texts[int(r[0])])
            if int(r[0]) in texts else Job(int(r[0]), str(r[1]), int(r[2]), str(r[3]), faces=allowed)
            for r in rows
        ]
        if faces and allowed and not target and only == "" and len(jobs) < limit:
            taken = {job.media_id for job in jobs}
            if followed:
                face_rows = conn.execute(
                    f"""SELECT {columns}
                        FROM ai_queue_order q CROSS JOIN media m ON m.id = q.meme_id
                        LEFT JOIN ai_jobs j ON j.meme_id = q.meme_id
                        WHERE q.faces_priority IS NOT NULL
                          AND NOT {_NO_AI} AND {ai_steps.faces_pending_sql()} AND {free_for_faces}
                        ORDER BY q.faces_priority, q.mtime DESC, q.meme_id DESC
                        LIMIT ?""",  # noqa: S608
                    (*free_params, limit),
                ).fetchall()
            else:
                face_rows = conn.execute(
                    f"""SELECT {columns}
                        FROM media m LEFT JOIN ai_jobs j ON j.meme_id = m.id
                        WHERE NOT {_NO_AI} AND {ai_steps.faces_pending_sql()} AND {free_for_faces}
                        ORDER BY {ai_steps.faces_priority_sql()},
                                 COALESCE(m.file_mtime, 0) DESC, m.id DESC
                        LIMIT ?""",  # noqa: S608
                    (*free_params, limit),
                ).fetchall()
            jobs += [Job(int(r[0]), str(r[1]), int(r[2]), str(r[3]), STEPS_FACES)
                     for r in face_rows if int(r[0]) not in taken][: limit - len(jobs)]
        conn.executemany(
            """INSERT INTO ai_jobs (meme_id, device_id, lease_expires_at) VALUES (?, ?, ?)
               ON CONFLICT(meme_id) DO UPDATE SET device_id = excluded.device_id,
                   lease_expires_at = excluded.lease_expires_at,
                   -- Other work than the caption it had none of: its own attempts.
                   attempts = CASE WHEN last_error = ? THEN 0 ELSE attempts END""",
            [(job.media_id, device_id, now + LEASE_SECONDS, NO_CAPTION_ERROR) for job in jobs],
        )
    if not jobs:
        _remember(quiet_key, state, _next_lease_end(conn, now), None)
    return jobs


def embedding_text(texto_extraido: str | None, descricao_ia: str | None, tags: str | None,
                   visual_json: str | None) -> dict[str, str]:
    """The text an item's description vector is computed from, as the pipeline wrote it.

    The indexer (core/indexer.build_embedding_text) composes it from the
    caption, the text read from the file and the caption model's own tags;
    the profile in ``visual_json`` keeps the caption and those tags as they
    were (the ``tags`` column also has the taxonomy's). An item without a
    profile falls back to the caption in its description and its tags.
    """
    try:
        profile = json.loads(visual_json or "{}")
    except ValueError:
        profile = {}
    if not isinstance(profile, dict):
        profile = {}
    visual = profile.get("caption")
    if not isinstance(visual, str):
        description = descricao_ia or ""
        visual = description.partition("Visual:")[2] if "Visual:" in description else ""
    raw_tags = profile.get("tags")
    if not isinstance(raw_tags, str):
        raw_tags = tags or ""
    return {"visual": visual.strip()[:_MAX_TEXT], "ocr": (texto_extraido or "")[:_MAX_TEXT],
            "tags": raw_tags.strip()[:_MAX_TEXT]}


def _embedding_texts(conn: sqlite3.Connection, media_ids: list[int]) -> dict[int, dict[str, str]]:
    if not media_ids:
        return {}
    marks = ",".join("?" * len(media_ids))
    return {
        int(row[0]): embedding_text(row[1], row[2], row[3], row[4])
        for row in conn.execute(
            f"SELECT id, texto_extraido, descricao_ia, tags, visual_json FROM media WHERE id IN ({marks})",  # noqa: S608
            media_ids,
        )
    }


def require_lease(conn: sqlite3.Connection, media_id: int, device_id: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    ensure_table(conn)
    row = conn.execute(
        "SELECT device_id, lease_expires_at FROM ai_jobs WHERE meme_id = ?", (media_id,)
    ).fetchone()
    if row is None or row[0] != device_id or row[1] < now:
        raise AiJobError(409, "Este item não está reservado para este dispositivo")


def leased_to(conn: sqlite3.Connection, media_ids: list[int], device_id: str, now: float | None = None) -> set[int]:
    """Which of ``media_ids`` are still leased to this device (a worker asking before a batch)."""
    now = time.time() if now is None else now
    ensure_table(conn)
    if not media_ids:
        return set()
    marks = ",".join("?" * len(media_ids))
    rows = conn.execute(
        f"SELECT meme_id FROM ai_jobs WHERE meme_id IN ({marks}) AND device_id = ? AND lease_expires_at >= ?",  # noqa: S608
        (*media_ids, device_id, now),
    ).fetchall()
    return {int(row[0]) for row in rows}


def renew_leases(conn: sqlite3.Connection, media_ids: list[int], device_id: str,
                 now: float | None = None) -> None:
    """Keep a heartbeating device's leases from running out (ADR 0003).

    Only leases past half their time are written, so a heartbeat every few
    seconds costs a write about once per half lease, not once per beat.
    """
    if not media_ids:
        return
    now = time.time() if now is None else now
    marks = ",".join("?" * len(media_ids))
    conn.execute(
        f"UPDATE ai_jobs SET lease_expires_at = ? WHERE device_id = ? AND meme_id IN ({marks}) "
        "AND lease_expires_at >= ? AND lease_expires_at < ?",
        (now + LEASE_SECONDS, device_id, *media_ids, now, now + LEASE_SECONDS / 2),
    )
    conn.commit()


def release_lease(conn: sqlite3.Connection, media_id: int, device_id: str) -> bool:
    """Give an item back to the queue without counting a failed attempt (core/ai/ai_dispatch.py
    took it back from a worker that went quiet). Only the holder's lease is released."""
    ensure_table(conn)
    with conn:
        cursor = conn.execute(
            "UPDATE ai_jobs SET lease_expires_at = 0, device_id = '' WHERE meme_id = ? AND device_id = ?",
            (media_id, device_id),
        )
    return cursor.rowcount > 0


def take_lease(conn: sqlite3.Connection, media_id: int, device_id: str, now: float | None = None) -> None:
    """Lease an item to this device whoever holds it: a worker whose late result arrives
    while the item is still pending gets it back, and the other holder's result is then late."""
    now = time.time() if now is None else now
    ensure_table(conn)
    with conn:
        conn.execute(
            """INSERT INTO ai_jobs (meme_id, device_id, lease_expires_at) VALUES (?, ?, ?)
               ON CONFLICT(meme_id) DO UPDATE SET device_id = excluded.device_id,
                   lease_expires_at = excluded.lease_expires_at""",
            (media_id, device_id, now + LEASE_SECONDS),
        )


def is_settled(conn: sqlite3.Connection, media_id: int, target: str = "",
               steps: tuple[str, ...] = STEPS_ALL) -> bool:
    """Whether someone already did this item's work: a result arriving now is redundant.

    A faces job is settled once faces were looked for; any other once the item
    has AI (or, while the library moves, the new model's vectors). A vectors
    job is settled once the new model's vectors are there, or when the library
    is no longer moving. A deleted item is settled too: there is nothing left
    to write to.
    """
    ensure_table(conn)
    if conn.execute("SELECT 1 FROM media WHERE id = ?", (media_id,)).fetchone() is None:
        return True
    if tuple(steps) == STEPS_VECTORS and not target:
        return True
    if tuple(steps) == STEPS_FACES:
        pending = ai_steps.faces_pending_sql()
        params: tuple = ()
    else:
        pending, params = _pending_where(target)
        if not target:
            pending = _NO_AI
            params = ()
    row = conn.execute(
        f"SELECT 1 FROM media m WHERE m.id = ? AND {pending}", (media_id, *params)  # noqa: S608
    ).fetchone()
    return row is None


def finish_first(conn: sqlite3.Connection, media_id: int, device_id: str, write: Callable[[], None],
                 target: str = "", steps: tuple[str, ...] = STEPS_ALL, taken_from_it: bool = False,
                 now: float | None = None) -> str:
    """Write a result unless someone already did: "stored" or "redundant".

    Whoever finishes first writes (ADR 0003). A device that no longer holds the
    lease may still write while the item is pending, but only if the lease was
    taken from it (``taken_from_it``) or nobody holds a live one; it then holds
    the lease, and the result of whoever it took it from is "redundant" when it
    arrives. Anyone else still gets 409, as results always required the lease.
    Two results racing for the same item may both be written; they are equally
    valid, and faces are only ever added to an item that has none.
    """
    now = time.time() if now is None else now
    if media_id not in leased_to(conn, [media_id], device_id, now):
        if is_settled(conn, media_id, target, steps):
            return "redundant"
        live = conn.execute(
            "SELECT 1 FROM ai_jobs WHERE meme_id = ? AND device_id != '' AND lease_expires_at >= ?",
            (media_id, now),
        ).fetchone()
        if live and not taken_from_it:
            raise AiJobError(409, "Este item não está reservado para este dispositivo")
        take_lease(conn, media_id, device_id, now)
    write()
    return "stored"


def record_failure(conn: sqlite3.Connection, media_id: int, device_id: str, error: str) -> None:
    """Count a failed attempt and give the item back; after a few it is skipped."""
    require_lease(conn, media_id, device_id)
    with conn:
        conn.execute(
            """UPDATE ai_jobs SET attempts = attempts + 1, lease_expires_at = 0,
                   device_id = '', last_error = ? WHERE meme_id = ?""",
            (str(error)[:500], media_id),
        )


def _finish(conn: sqlite3.Connection, media_id: int) -> None:
    """End an item's lease with its work done; it keeps the mark of having no caption to write."""
    conn.execute("DELETE FROM ai_jobs WHERE meme_id = ? AND last_error != ?", (media_id, NO_CAPTION_ERROR))
    conn.execute(
        "UPDATE ai_jobs SET attempts = ?, lease_expires_at = 0, device_id = '' WHERE meme_id = ?",
        (MAX_ATTEMPTS, media_id),
    )


def failed_count(conn: sqlite3.Connection) -> int:
    """Items skipped after failing every attempt."""
    return conn.execute(
        "SELECT COUNT(*) FROM ai_jobs WHERE attempts >= ?", (MAX_ATTEMPTS,)
    ).fetchone()[0]


def forget_failures(conn: sqlite3.Connection, media_id: int | None = None) -> None:
    """Give an item (``None``: every one) that used up its attempts new ones, as someone asked for it."""
    ensure_table(conn)
    with conn:
        conn.execute(
            """UPDATE ai_jobs SET attempts = 0, last_error = '', lease_expires_at = 0, device_id = ''
               WHERE attempts >= ? AND last_error != ? AND (? IS NULL OR meme_id = ?)""",
            (*_OPEN_PARAMS, media_id, media_id),
        )


def retry_failed(conn: sqlite3.Connection) -> int:
    """Offer the items that failed every attempt again; returns how many."""
    with conn:
        return conn.execute(
            """UPDATE ai_jobs SET attempts = 0, last_error = '', lease_expires_at = 0,
                   device_id = '' WHERE attempts >= ?""",
            (MAX_ATTEMPTS,),
        ).rowcount


def _vector(value: Any, dim: int, name: str) -> bytes:
    try:
        raw = base64.b64decode(str(value), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AiJobError(400, f"{name}: base64 inválido") from exc
    if len(raw) != dim * 4:
        raise AiJobError(400, f"{name}: esperado {dim} valores float32")
    vector = np.frombuffer(raw, dtype=np.float32)
    if not np.all(np.isfinite(vector)):
        raise AiJobError(400, f"{name}: valores não finitos")
    return raw


_MAX_FACE_THUMB_SIDE = 1024


def _reencoded_face_thumbnail(raw: bytes) -> bytes:
    """A face thumbnail decoded and written again by this server.

    The bytes a worker sends are served to apps and browsers as a JPEG; stored
    as sent, a malformed or polyglot file would reach them unchanged. Only
    what decodes as a small image is kept, as a fresh JPEG.
    """
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.format not in {"JPEG", "PNG", "WEBP"}:
                raise AiJobError(400, "miniatura de rosto inválida")
            width, height = image.size
            # Checked before decoding: the header alone gives the size.
            if not (0 < width <= _MAX_FACE_THUMB_SIDE and 0 < height <= _MAX_FACE_THUMB_SIDE):
                raise AiJobError(400, "miniatura de rosto inválida")
            rgb = image.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise AiJobError(400, "miniatura de rosto inválida") from exc
    out = io.BytesIO()
    rgb.save(out, format="JPEG", quality=85)
    return out.getvalue()


def _validated(payload: Any, model_name: str) -> tuple[dict[str, Any], list[tuple]]:
    columns = _validated_vectors(payload, model_name)
    for name in TEXT_COLUMNS:
        if name in payload:
            columns[name] = str(payload[name] or "")[:_MAX_TEXT]
    for name in INT_COLUMNS:
        value = payload.get(name)
        # Zero means "not measured" (the indexer leaves dimensions unset):
        # it must not erase what the catalogue already knows.
        if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 1_000_000:
            columns[name] = value

    return columns, _validated_faces(payload)


def _validated_vectors(payload: Any, model_name: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise AiJobError(400, "Resultado inválido")
    if payload.get("model_name") != model_name:
        raise AiJobError(409, f"Modelo diferente do da biblioteca ({model_name})")
    dim = payload.get("embedding_dim")
    if isinstance(dim, bool) or not isinstance(dim, int) or not 32 <= dim <= 4096:
        raise AiJobError(400, "embedding_dim inválido")
    columns: dict[str, Any] = {
        "model_name": model_name,
        "embedding_dim": dim,
        "embedding": _vector(payload.get("embedding"), dim, "embedding"),
    }
    if payload.get("desc_embedding"):
        columns["desc_embedding"] = _vector(payload["desc_embedding"], dim, "desc_embedding")
    return columns


def _validated_faces(payload: dict) -> list[tuple]:
    faces = payload.get("faces") or []
    if not isinstance(faces, list) or len(faces) > _MAX_FACES:
        raise AiJobError(400, "faces inválido")
    face_rows: list[tuple] = []
    for face in faces:
        if not isinstance(face, dict):
            raise AiJobError(400, "faces inválido")
        score = face.get("det_score", 0)
        frame_time = face.get("frame_time")
        if not isinstance(score, (int, float)) or not math.isfinite(score):
            raise AiJobError(400, "det_score inválido")
        if frame_time is not None and (not isinstance(frame_time, (int, float)) or not math.isfinite(frame_time)):
            raise AiJobError(400, "frame_time inválido")
        thumbnail = None
        if face.get("thumbnail"):
            try:
                thumbnail = base64.b64decode(str(face["thumbnail"]), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise AiJobError(400, "miniatura de rosto inválida") from exc
            if len(thumbnail) > _MAX_FACE_THUMB:
                raise AiJobError(400, "miniatura de rosto grande demais")
            thumbnail = _reencoded_face_thumbnail(thumbnail)
        face_rows.append((
            str(face.get("bbox", ""))[:200], float(score), frame_time,
            _vector(face.get("embedding"), _FACE_DIM, "rosto"), thumbnail,
        ))
    return face_rows


_VECTOR_COLUMNS = ("model_name", "embedding_dim", "embedding", "desc_embedding")
_OCR_COLUMNS = ("texto_extraido", "ocr_normalized")


def _current_vectors(value: Any, current_model: str) -> dict[str, Any]:
    """The current model's vectors a worker sent alongside, or nothing."""
    if not isinstance(value, dict) or value.get("model_name") != current_model:
        return {}
    try:
        raw = base64.b64decode(str(value.get("embedding", "")), validate=True)
    except (binascii.Error, ValueError):
        return {}
    dim = len(raw) // 4
    if not 32 <= dim <= 4096 or len(raw) != dim * 4:
        return {}
    vectors = {"model_name": current_model, "embedding_dim": dim,
               "embedding": _vector(value["embedding"], dim, "current_vectors")}
    if value.get("desc_embedding"):
        vectors["desc_embedding"] = _vector(value["desc_embedding"], dim, "current_vectors")
    return vectors


def store_result(
    conn: sqlite3.Connection, media_id: int, device_id: str, model_name: str, payload: Any,
    migrating: bool = False, current_model: str = "", producer: str = PRODUCER_INSTANCE,
) -> None:
    """Write one worker result: the AI columns, the faces, and release the lease.

    ``model_name`` is the model the vectors must be in. While the library is
    moving to it (``migrating``), they go to ``embedding_next`` and search
    keeps using the current ones; an item that already had AI keeps its
    taxonomy (computed by the same CLIP either way) and takes only the newer
    reading of its text. Faces are written only for an item that has none, so
    reprocessing never undoes the people someone named. An item that had no
    AI also takes the current model's vectors when the worker sent them
    (``current_vectors``), so it is searchable before the library switches.
    """
    require_lease(conn, media_id, device_id)
    columns, faces = _validated(payload, model_name)
    current = conn.execute(
        "SELECT content_hash, IFNULL(length(v.embedding) > 0, 0) FROM media m"
        " LEFT JOIN media_vectors v ON v.media_id = m.id WHERE m.id = ?",
        (media_id,),
    ).fetchone()
    if current is None:
        raise AiJobError(404, "Item não existe mais")
    if payload.get("sha256") and current[0] and payload["sha256"] != current[0]:
        raise AiJobError(409, "O arquivo processado não é o desta biblioteca")
    had_ai = bool(current[1])
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn:
        if migrating:
            conn.execute(
                """INSERT OR REPLACE INTO embedding_next
                   (meme_id, model_name, embedding_dim, embedding, desc_embedding) VALUES (?, ?, ?, ?, ?)""",
                (media_id, model_name, columns["embedding_dim"], columns["embedding"],
                 columns.get("desc_embedding")),
            )
            keep = _OCR_COLUMNS if had_ai else tuple(c for c in columns if c not in _VECTOR_COLUMNS)
            columns = {name: value for name, value in columns.items() if name in keep}
            if not had_ai and current_model:
                columns.update(_current_vectors(payload.get("current_vectors"), current_model))
        vectors = {name: columns.pop(name) for name in media_vectors.VECTOR_COLUMNS if name in columns}
        if columns:
            assignments = ", ".join(f"{name} = ?" for name in columns)
            conn.execute(f"UPDATE media SET {assignments} WHERE id = ?", [*columns.values(), media_id])
        if vectors:
            media_vectors.store(conn, media_id, vectors)
        has_faces = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'faces'"
        ).fetchone()
        faces_written = 0
        # A worker that reports on face detection says whether it ran; one that
        # does not (older) is believed only when it found faces: none from it
        # may mean detection failed unseen, so the step stays pending.
        faces_ran = payload.get("faces_done")
        # Faces are touched only where detection is still to run: an item
        # processed again for a caption keeps the faces and people it has.
        wanted = bool(has_faces) and _faces_allowed(conn) and bool(conn.execute(
            f"SELECT {ai_steps.faces_pending_sql()} FROM media m WHERE m.id = ?", (media_id,)
        ).fetchone()[0])
        if not wanted:
            faces_ran = None
            faces = []
        if wanted and (faces_ran is True or (faces_ran is None and faces)):
            faces_written = _merge_faces(conn, media_id, faces, now)
            ai_steps.record(conn, media_id, ai_steps.FACES, ai_steps.DONE, producer=producer,
                            device_id=device_id, via="full", found=faces_written)
        elif faces_ran is False:
            ai_steps.record(conn, media_id, ai_steps.FACES, ai_steps.FAILED, producer=producer,
                            device_id=device_id, via="full",
                            error=str(payload.get("faces_error") or "a detecção de rostos falhou"))
        ai_steps.clear(conn, media_id, ai_steps.FULL)
        conn.execute(
            """INSERT OR REPLACE INTO ai_producers (meme_id, producer, device_id, faces, produced_at)
               VALUES (?, ?, ?, ?, ?)""",
            (media_id, producer, device_id, faces_written, time.time()),
        )
        if payload.get("captioned") and not has_caption(columns.get("descricao_ia")):
            # Captioning ran and gave nothing (audio, an unreadable frame): do
            # not offer the item again for it, or it would come back forever.
            conn.execute(
                """UPDATE ai_jobs SET attempts = ?, lease_expires_at = 0, device_id = '',
                       last_error = ? WHERE meme_id = ?""",
                (MAX_ATTEMPTS, NO_CAPTION_ERROR, media_id),
            )
        elif has_caption(columns.get("descricao_ia")):
            conn.execute("DELETE FROM ai_jobs WHERE meme_id = ?", (media_id,))
        else:
            _finish(conn, media_id)


def store_vectors_result(
    conn: sqlite3.Connection, media_id: int, device_id: str, model_name: str, payload: Any,
    migrating: bool = False,
) -> None:
    """Write a vectors-only result (a ``vectors`` job) and release the lease.

    The new model's vectors go to ``embedding_next``; the item's text, caption,
    taxonomy, faces and the record of who produced its AI stay as they are.
    A library no longer moving needs nothing from it. An item without AI needs
    the whole pipeline, so vectors alone are refused for it.
    """
    require_lease(conn, media_id, device_id)
    columns = _validated_vectors(payload, model_name)
    current = conn.execute(
        "SELECT content_hash, IFNULL(length(v.embedding) > 0, 0) FROM media m"
        " LEFT JOIN media_vectors v ON v.media_id = m.id WHERE m.id = ?",
        (media_id,),
    ).fetchone()
    if current is None:
        raise AiJobError(404, "Item não existe mais")
    if payload.get("sha256") and current[0] and payload["sha256"] != current[0]:
        raise AiJobError(409, "O arquivo processado não é o desta biblioteca")
    if not current[1]:
        raise AiJobError(409, "Este item não tem IA: precisa do processamento completo")
    with conn:
        if migrating:
            conn.execute(
                """INSERT OR REPLACE INTO embedding_next
                   (meme_id, model_name, embedding_dim, embedding, desc_embedding) VALUES (?, ?, ?, ?, ?)""",
                (media_id, model_name, columns["embedding_dim"], columns["embedding"],
                 columns.get("desc_embedding")),
            )
        _finish(conn, media_id)


def _faces_allowed(conn: sqlite3.Connection) -> bool:
    from core.features.faces import faces_allowed

    return faces_allowed(conn)


def _merge_faces(conn: sqlite3.Connection, media_id: int, faces: list[tuple], now: str) -> int:
    """Put a new detection's faces on an item without losing the people someone named.

    Faces linked to a named person stay; the item's other faces are replaced by
    the new ones, except a new face that is the same as one that stays. The new
    faces are grouped into people on the next flush, the named ones included.
    Returns how many faces were added.
    """
    from core.features.faces import SAME_FACE_COSINE, create_face_tables

    create_face_tables(conn)  # the "confirmed" column, on a library opened before it existed
    kept = [
        np.frombuffer(row[0], dtype=np.float32)
        for row in conn.execute(
            """SELECT f.embedding FROM faces f JOIN persons p ON p.id = f.person_id
               WHERE f.meme_id = ? AND (COALESCE(p.name, '') != '' OR f.confirmed = 1)""",
            (media_id,),
        )
    ]
    # A face the owner confirmed by hand stays, as one of a named person does.
    conn.execute(
        """DELETE FROM faces WHERE meme_id = ? AND confirmed = 0 AND (person_id IS NULL OR person_id NOT IN
               (SELECT id FROM persons WHERE COALESCE(name, '') != ''))""",
        (media_id,),
    )

    def known(embedding: bytes) -> bool:
        vector = np.frombuffer(embedding, dtype=np.float32)
        norm = float(np.linalg.norm(vector)) or 1.0
        return any(float(np.dot(vector, other)) / (norm * (float(np.linalg.norm(other)) or 1.0))
                   >= SAME_FACE_COSINE for other in kept)

    new = [face for face in faces if not known(face[3])]
    conn.executemany(
        """INSERT INTO faces (meme_id, person_id, bbox, det_score, frame_time, embedding,
                              thumbnail, created_at) VALUES (?, NULL, ?, ?, ?, ?, ?, ?)""",
        [(media_id, *face, now) for face in new],
    )
    return len(new)


def store_faces_result(
    conn: sqlite3.Connection, media_id: int, device_id: str, payload: Any,
    producer: str = PRODUCER_INSTANCE,
) -> None:
    """Write a face-detection-only result (a ``faces`` job) and release the lease."""
    require_lease(conn, media_id, device_id)
    if not isinstance(payload, dict):
        raise AiJobError(400, "Resultado inválido")
    faces = _validated_faces(payload)
    current = conn.execute("SELECT content_hash FROM media WHERE id = ?", (media_id,)).fetchone()
    if current is None:
        raise AiJobError(404, "Item não existe mais")
    if payload.get("sha256") and current[0] and payload["sha256"] != current[0]:
        raise AiJobError(409, "O arquivo processado não é o desta biblioteca")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn:
        if not _faces_allowed(conn):
            # Turned off while the job was out: what it found is not kept.
            _finish(conn, media_id)
            return
        if payload.get("faces_done") is False:
            ai_steps.record(conn, media_id, ai_steps.FACES, ai_steps.FAILED, producer=producer,
                            device_id=device_id, via=ai_steps.FACES,
                            error=str(payload.get("faces_error") or "a detecção de rostos falhou"))
        else:
            from core.features.faces import create_face_tables

            create_face_tables(conn)
            written = _merge_faces(conn, media_id, faces, now)
            ai_steps.record(conn, media_id, ai_steps.FACES, ai_steps.DONE, producer=producer,
                            device_id=device_id, via=ai_steps.FACES, found=written)
        _finish(conn, media_id)


def rebuild_vector_indices(db_path: Path) -> None:
    """Bring the search index up to date after vectors were stored.

    Search reads the vector sidecars, whose version changes with every vector
    written (see core/indexer_db.ensure_vector_version), so a stale one is
    rebuilt here rather than at the next start. FAISS files are no longer
    written.
    """
    from core.search import vector_sidecar

    vector_sidecar.refresh(db_path)


def settle_library(conn: sqlite3.Connection, db_path: Path, target: str = "") -> bool:
    """After a run of results: group the new faces, finish a model move that is complete,
    and bring the search index up to date. Returns whether the library switched models."""
    from core.features import faces

    if faces.has_face_tables(conn):
        faces.cluster_faces(conn)
    switched = bool(target) and model_migration.complete_if_ready(conn, target)
    rebuild_vector_indices(db_path)
    return switched


# Columns the AI fills; forgetting a library's AI data empties them.
FORGET_COLUMNS = {
    "embedding_dim": 0, "model_name": "",
    **{name: "" for name in TEXT_COLUMNS},
}


def forget(conn: sqlite3.Connection) -> int:
    """Erase what AI derived from a library's photos; the photos stay.

    Vectors, text read from images, taxonomy and descriptions, faces and the
    people grouped from them, pending new-model vectors and leases. Returns how
    many items had AI data.
    """
    ensure_table(conn)
    had = conn.execute(
        "SELECT COUNT(*) FROM media_vectors WHERE length(embedding) > 0"
    ).fetchone()[0]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    with conn:
        assignments = ", ".join(f"{name} = ?" for name in FORGET_COLUMNS)
        conn.execute(f"UPDATE media SET {assignments}", list(FORGET_COLUMNS.values()))
        conn.execute("UPDATE media_vectors SET embedding = NULL, desc_embedding = NULL")
        for table in ("faces", "persons", "embedding_next", "ai_jobs", "ai_producers", "ai_steps"):
            if table in tables:
                conn.execute(f"DELETE FROM {table}")
    return had


def member_limit_reached(conn: sqlite3.Connection, now: float | None = None) -> bool:
    """Whether this library's members' workers wrote their hourly share already."""
    ensure_table(conn)
    since = (time.time() if now is None else now) - _HOUR
    items, faces = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(faces), 0) FROM ai_producers WHERE producer = ? AND produced_at >= ?",
        (PRODUCER_MEMBER, since),
    ).fetchone()
    # Face-detection-only results are counted from the step they wrote.
    face_items, face_faces = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(found), 0) FROM ai_steps WHERE step = ? AND via = ?"
        " AND producer = ? AND updated_at >= ?",
        (ai_steps.FACES, ai_steps.FACES, PRODUCER_MEMBER, since),
    ).fetchone()
    return (items + face_items >= MEMBER_ITEMS_PER_HOUR
            or faces + face_faces >= MEMBER_FACES_PER_HOUR)


def produced_by_member(conn: sqlite3.Connection, media_id: int) -> bool:
    """Whether this item's AI data came from a member's own worker."""
    try:
        row = conn.execute("SELECT producer FROM ai_producers WHERE meme_id = ?", (media_id,)).fetchone()
    except sqlite3.OperationalError:  # a library no worker has touched
        return False
    return row is not None and row[0] == PRODUCER_MEMBER


def forget_device(conn: sqlite3.Connection, device_id: str) -> int:
    """Erase the AI data one worker wrote into this library; the items stay.

    They become pending again and are processed anew. Faces go with them, and
    a person left without faces disappears on the next grouping. Returns how
    many items were cleared.
    """
    ensure_table(conn)
    ids = [row[0] for row in conn.execute("SELECT meme_id FROM ai_producers WHERE device_id = ?", (device_id,))]
    # Faces it found on items whose other AI data is someone else's.
    face_only = [row[0] for row in conn.execute(
        "SELECT meme_id FROM ai_steps WHERE device_id = ? AND step = ? AND via = ?",
        (device_id, ai_steps.FACES, ai_steps.FACES),
    ) if row[0] not in set(ids)]
    if face_only:
        with conn:
            for start in range(0, len(face_only), 500):
                chunk = face_only[start:start + 500]
                marks = ",".join("?" * len(chunk))
                conn.execute(f"DELETE FROM faces WHERE meme_id IN ({marks})", chunk)
                conn.execute(f"DELETE FROM ai_steps WHERE step = 'faces' AND meme_id IN ({marks})", chunk)
    if not ids:
        return len(face_only)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assignments = ", ".join(f"{name} = ?" for name in FORGET_COLUMNS)
    with conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            conn.execute(f"UPDATE media SET {assignments} WHERE id IN ({marks})",
                         [*FORGET_COLUMNS.values(), *chunk])
            conn.execute(
                "UPDATE media_vectors SET embedding = NULL, desc_embedding = NULL"
                f" WHERE media_id IN ({marks})", chunk,
            )
            for table in ("faces", "embedding_next", "ai_jobs", "ai_producers", "ai_steps"):
                if table in tables:
                    conn.execute(f"DELETE FROM {table} WHERE meme_id IN ({marks})", chunk)
    return len(ids) + len(face_only)
