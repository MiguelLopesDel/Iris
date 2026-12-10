"""What Iris's annotations mean, as vectors beside the catalogue: the search by meaning.

Each item's annotation is kept as one small vector of its whole text
(core/phrase_encoder), so that "carinha sorrindo" finds "a smiley face", which
no word of the query does. Only the annotation: the words written on the image
and the tags are the word search's (core/text_index).

Vectors are stored as int8, 384 bytes an item, in a table of their own:
written beside ``memes`` and ``media_vectors``, they would mark the item as
changed and make every reader of the catalogue follow it. A search reads the
table in chunks and compares with all of it: exact, with nothing kept in
memory (measured: 0.1 s for 50 000 items, 0.3 s for 200 000).

Work comes from a queue filled by plain triggers (a new item, a changed
annotation), as the translations' does, so finding it never reads the library.
The tables appear the first time a catalogue is indexed (:func:`ensure`): an
instance that never turns this on has none of it.

A utility: it imports nothing of Iris. Callers pass the encoder and what reads
the sentence out of an annotation.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence

import numpy as np

TABLE = "annotation_phrases"
QUEUE = "phrase_queue"
# One row: the model the vectors are of, and whether the first pass is over.
STATE = "phrase_state"
# Items encoded per transaction.
BATCH = 32
_READ = 8192
# Cosine below which an annotation is not about the query. Measured on invented
# annotations (scripts/phrase_quality.py): at CLOSE nearly nine right answers in
# ten stay and nine searches in ten with no answer show nothing; ABOUT is for who
# asked for the annotations and prefers a doubtful answer to none.
CLOSE = 0.40
ABOUT = 0.30

_TRIGGERS = {
    f"{QUEUE}_insert": (
        "AFTER INSERT ON memes WHEN COALESCE(new.descricao_ia, '') <> ''",
        f"INSERT OR IGNORE INTO {QUEUE} (media_id) VALUES (new.id);",
    ),
    f"{QUEUE}_annotation": (
        "AFTER UPDATE OF descricao_ia ON memes WHEN old.descricao_ia IS NOT new.descricao_ia",
        f"INSERT OR IGNORE INTO {QUEUE} (media_id) VALUES (new.id);",
    ),
    f"{QUEUE}_delete": (
        "AFTER DELETE ON memes",
        f"DELETE FROM {TABLE} WHERE media_id = old.id; DELETE FROM {QUEUE} WHERE media_id = old.id;",
    ),
}


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _complete(conn: sqlite3.Connection, model: str) -> bool:
    """Whether the tables and every trigger are there, and the vectors are ``model``'s."""
    if not _has_table(conn, STATE):
        return False
    marks = ", ".join("?" * len(_TRIGGERS))
    triggers = conn.execute(
        f"SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' AND name IN ({marks})", tuple(_TRIGGERS)  # noqa: S608
    ).fetchone()[0]
    row = conn.execute(f"SELECT model FROM {STATE}").fetchone()
    return triggers == len(_TRIGGERS) and row is not None and row[0] == model


def ensure(conn: sqlite3.Connection, model: str) -> None:
    """Create the tables and queue the annotated items, once per ``model``. Idempotent.

    Vectors of another model cannot be compared with this one's queries, and a
    missing trigger means changes nobody queued: either starts over.
    """
    if _complete(conn, model):
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for name in _TRIGGERS:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        for table in (TABLE, QUEUE, STATE):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute(f"CREATE TABLE {TABLE} (media_id INTEGER PRIMARY KEY, vector BLOB NOT NULL)")
        conn.execute(f"CREATE TABLE {QUEUE} (media_id INTEGER PRIMARY KEY)")
        conn.execute(f"CREATE TABLE {STATE} (model TEXT NOT NULL, filled INTEGER NOT NULL DEFAULT 0)")
        conn.execute(f"INSERT INTO {STATE} (model) VALUES (?)", (model,))
        for name, (event, body) in _TRIGGERS.items():
            conn.execute(f"CREATE TRIGGER {name} {event} BEGIN {body} END")
        conn.execute(
            f"INSERT INTO {QUEUE} (media_id) SELECT id FROM memes WHERE COALESCE(descricao_ia, '') <> ''"  # noqa: S608
        )


def ready(conn: sqlite3.Connection, model: str) -> bool:
    """Whether the whole library was encoded once: before that, a search would miss most of it."""
    if not _has_table(conn, STATE):
        return False
    row = conn.execute(f"SELECT model, filled FROM {STATE}").fetchone()
    return row is not None and row[0] == model and bool(row[1])


def progress(conn: sqlite3.Connection) -> tuple[int, int]:
    """Annotations encoded, and items waiting."""
    if not _has_table(conn, STATE):
        return 0, 0
    return (int(conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]),  # noqa: S608
            int(conn.execute(f"SELECT COUNT(*) FROM {QUEUE}").fetchone()[0]))  # noqa: S608


def to_bytes(vector: np.ndarray) -> bytes:
    """A vector as int8, its largest component at 127; the length is worked out when read."""
    largest = float(np.abs(vector).max())
    if largest <= 0:
        raise ValueError("a null vector has no direction to store")
    return np.round(vector * (127.0 / largest)).astype(np.int8).tobytes()


def index_batch(
    conn: sqlite3.Connection,
    encode: Callable[[Sequence[str]], np.ndarray],
    sentence_of: Callable[[str | None], str],
    limit: int = BATCH,
) -> int:
    """Encode up to ``limit`` queued annotations; return how many items it looked at.

    An annotation changed while it was being encoded stays queued. An item
    whose annotation says nothing (or no longer does) keeps no vector.
    """
    rows = conn.execute(
        f"SELECT q.media_id, m.descricao_ia FROM {QUEUE} q LEFT JOIN memes m ON m.id = q.media_id"  # noqa: S608
        " ORDER BY q.media_id LIMIT ?", (limit,),
    ).fetchall()
    if not rows:
        conn.execute(f"UPDATE {STATE} SET filled = 1 WHERE filled = 0")  # noqa: S608
        conn.commit()
        return 0
    sentences = [(int(media_id), annotation, sentence_of(annotation)) for media_id, annotation in rows]
    texts = list(dict.fromkeys(sentence for _, _, sentence in sentences if sentence))
    vectors = dict(zip(texts, encode(texts), strict=True)) if texts else {}
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for media_id, annotation, sentence in sentences:
            current = conn.execute("SELECT descricao_ia FROM memes WHERE id = ?", (media_id,)).fetchone()
            if current is not None and current[0] != annotation:
                continue
            conn.execute(f"DELETE FROM {QUEUE} WHERE media_id = ?", (media_id,))  # noqa: S608
            if current is None or not sentence:
                conn.execute(f"DELETE FROM {TABLE} WHERE media_id = ?", (media_id,))  # noqa: S608
                continue
            conn.execute(
                f"INSERT OR REPLACE INTO {TABLE} (media_id, vector) VALUES (?, ?)",  # noqa: S608
                (media_id, to_bytes(vectors[sentence])),
            )
    return len(rows)


def search(conn: sqlite3.Connection, query: np.ndarray, floor: float) -> list[tuple[int, float]]:
    """Items whose annotation is at least ``floor`` close to ``query`` (a unit vector), closest first."""
    if not _has_table(conn, STATE):
        return []
    query = np.asarray(query, dtype=np.float32).reshape(-1)
    found_ids: list[np.ndarray] = []
    found_scores: list[np.ndarray] = []
    cursor = conn.execute(f"SELECT media_id, vector FROM {TABLE}")  # noqa: S608
    while rows := cursor.fetchmany(_READ):
        vectors = np.frombuffer(b"".join(row[1] for row in rows), dtype=np.int8)
        vectors = vectors.reshape(len(rows), query.size).astype(np.float32)
        scores = (vectors @ query) / np.sqrt(np.einsum("ij,ij->i", vectors, vectors))
        near = np.flatnonzero(scores >= floor)
        if near.size:
            found_ids.append(np.array([rows[i][0] for i in near], dtype=np.int64))
            found_scores.append(scores[near])
    if not found_ids:
        return []
    ids, scores = np.concatenate(found_ids), np.concatenate(found_scores)
    order = np.lexsort((ids, -scores))
    return [(int(ids[i]), float(scores[i])) for i in order]
