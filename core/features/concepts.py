from __future__ import annotations

import io
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import numpy as np
from PIL import Image

from core.catalog.timestamps import UtcTimestamp


def make_thumbnail(pil_image: Image.Image, size: int = 128) -> bytes:
    img = pil_image.copy().convert("RGB")
    img.thumbnail((size, size))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def create_concept_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS concepts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'outro',
            search_terms TEXT NOT NULL DEFAULT '',
            auto_threshold REAL NOT NULL DEFAULT 0.65,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS concept_references (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            concept_id INTEGER NOT NULL,
            embedding BLOB NOT NULL,
            thumbnail BLOB,
            label TEXT NOT NULL DEFAULT '',
            added_at TEXT NOT NULL,
            FOREIGN KEY (concept_id) REFERENCES concepts(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS concept_media (
            concept_id INTEGER NOT NULL,
            meme_id INTEGER NOT NULL,
            confirmed INTEGER NOT NULL DEFAULT 1,
            added_at TEXT NOT NULL,
            PRIMARY KEY (concept_id, meme_id),
            FOREIGN KEY (concept_id) REFERENCES concepts(id) ON DELETE CASCADE,
            FOREIGN KEY (meme_id) REFERENCES media(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_concept_media_meme_id ON concept_media(meme_id)"
    )


def list_concept_terms(conn: sqlite3.Connection) -> list[tuple[int, str, str]]:
    """Lightweight ``(id, name, search_terms)`` lookup for search query matching."""
    try:
        rows = conn.execute("SELECT id, name, search_terms FROM concepts").fetchall()
    except sqlite3.OperationalError:
        return []
    return [(int(r[0]), str(r[1] or ""), str(r[2] or "")) for r in rows]


def list_concepts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        # Pre-aggregate references and confirmed associations separately to avoid
        # a refs x assoc Cartesian join and DISTINCT temp B-trees.
        rows = conn.execute(
            """
            SELECT
                c.id, c.name, c.category, c.description, c.search_terms, c.auto_threshold, c.created_at,
                COALESCE(cr.ref_count, 0) AS ref_count,
                COALESCE(cm.assoc_count, 0) AS assoc_count
            FROM concepts c
            LEFT JOIN (
                SELECT concept_id, COUNT(*) AS ref_count
                FROM concept_references
                GROUP BY concept_id
            ) cr ON cr.concept_id = c.id
            LEFT JOIN (
                SELECT concept_id, COUNT(*) AS assoc_count
                FROM concept_media
                WHERE confirmed = 1
                GROUP BY concept_id
            ) cm ON cm.concept_id = c.id
            ORDER BY c.name
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in rows]


class ConceptNameTaken(ValueError):
    """Another concept of this library already has the name."""

    def __init__(self, name: str) -> None:
        super().__init__(f"Já existe um conceito chamado “{name}”")
        self.name = name


@contextmanager
def _naming_concept(conn: sqlite3.Connection, name: str) -> Iterator[None]:
    """Commit the write that gives a concept its name, or undo it.

    A refused statement leaves its transaction open on this thread's lasting
    connection, and with it the write lock: every other writer would wait.
    """
    try:
        with conn:
            yield
    except sqlite3.IntegrityError as exc:
        if exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE and "concepts.name" in str(exc):
            raise ConceptNameTaken(name) from exc
        raise


def create_concept(
    conn: sqlite3.Connection,
    name: str,
    description: str = "",
    category: str = "outro",
    search_terms: str = "",
    auto_threshold: float = 0.65,
) -> int:
    with _naming_concept(conn, name.strip()):
        cursor = conn.execute(
            "INSERT INTO concepts (name, description, category, search_terms, auto_threshold, created_at) VALUES (?,?,?,?,?,?)",
            (name.strip(), description.strip(), category, search_terms.strip(), auto_threshold, UtcTimestamp.now_iso_seconds()),
        )
    return int(cursor.lastrowid)


def update_concept(conn: sqlite3.Connection, concept_id: int, **fields: Any) -> None:
    allowed = {"name", "description", "category", "search_terms", "auto_threshold"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    with _naming_concept(conn, str(updates.get("name", ""))):
        conn.execute(
            f"UPDATE concepts SET {set_clause} WHERE id = ?",
            list(updates.values()) + [concept_id],
        )


def delete_concept(conn: sqlite3.Connection, concept_id: int) -> None:
    conn.execute("DELETE FROM concept_media WHERE concept_id = ?", (concept_id,))
    conn.execute("DELETE FROM concept_references WHERE concept_id = ?", (concept_id,))
    conn.execute("DELETE FROM concepts WHERE id = ?", (concept_id,))
    conn.commit()


def add_reference(
    conn: sqlite3.Connection,
    concept_id: int,
    embedding_bytes: bytes,
    thumbnail_bytes: bytes | None,
    label: str = "",
) -> int:
    cursor = conn.execute(
        "INSERT INTO concept_references (concept_id, embedding, thumbnail, label, added_at) VALUES (?,?,?,?,?)",
        (concept_id, embedding_bytes, thumbnail_bytes, label.strip(), UtcTimestamp.now_iso_seconds()),
    )
    conn.commit()
    return int(cursor.lastrowid)


def delete_reference(conn: sqlite3.Connection, ref_id: int) -> None:
    conn.execute("DELETE FROM concept_references WHERE id = ?", (ref_id,))
    conn.commit()


def get_references(conn: sqlite3.Connection, concept_id: int) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, embedding, thumbnail, label, added_at FROM concept_references WHERE concept_id = ? ORDER BY id",
        (concept_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def set_media_confirmed(
    conn: sqlite3.Connection, concept_id: int, meme_ids: list[int], confirmed: int = 1
) -> None:
    now = UtcTimestamp.now_iso_seconds()
    conn.executemany(
        "INSERT OR REPLACE INTO concept_media (concept_id, meme_id, confirmed, added_at) VALUES (?,?,?,?)",
        [(concept_id, mid, confirmed, now) for mid in meme_ids],
    )
    conn.commit()


def set_media_rejected(conn: sqlite3.Connection, concept_id: int, meme_ids: list[int]) -> None:
    set_media_confirmed(conn, concept_id, meme_ids, confirmed=0)


def get_confirmed_meme_ids(conn: sqlite3.Connection, concept_id: int) -> frozenset[int]:
    rows = conn.execute(
        "SELECT meme_id FROM concept_media WHERE concept_id = ? AND confirmed = 1",
        (concept_id,),
    ).fetchall()
    return frozenset(r[0] for r in rows)


def get_rejected_meme_ids(conn: sqlite3.Connection, concept_id: int) -> frozenset[int]:
    rows = conn.execute(
        "SELECT meme_id FROM concept_media WHERE concept_id = ? AND confirmed = 0",
        (concept_id,),
    ).fetchall()
    return frozenset(r[0] for r in rows)


def get_media_concepts(conn: sqlite3.Connection, meme_id: int) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT c.id, c.name, c.category, cm.confirmed
            FROM concepts c
            JOIN concept_media cm ON cm.concept_id = c.id
            WHERE cm.meme_id = ?
            ORDER BY c.name
            """,
            (meme_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in rows]


def get_concept_meme_ids_for_filter(
    conn: sqlite3.Connection, concept_ids: frozenset[int]
) -> frozenset[int]:
    if not concept_ids:
        return frozenset()
    placeholders = ",".join("?" * len(concept_ids))
    rows = conn.execute(
        f"SELECT meme_id FROM concept_media WHERE concept_id IN ({placeholders}) AND confirmed = 1",
        list(concept_ids),
    ).fetchall()
    return frozenset(r[0] for r in rows)


def compute_centroid(reference_embeddings: list[bytes]) -> np.ndarray | None:
    if not reference_embeddings:
        return None
    arrays = [np.frombuffer(b, dtype=np.float32) for b in reference_embeddings]
    centroid = np.stack(arrays).mean(axis=0).reshape(1, -1).astype(np.float32)
    norm = np.linalg.norm(centroid)
    if norm > 0:
        centroid /= norm
    return centroid


def compute_refined_centroid(
    reference_embeddings: list[bytes],
    positive_extra: list[np.ndarray],
    negative_embeddings: list[np.ndarray],
    negative_weight: float = 0.25,
) -> np.ndarray | None:
    """Centroid refinado subtraindo a direção dos negativos explícitos."""
    all_positive = [np.frombuffer(b, dtype=np.float32) for b in reference_embeddings]
    all_positive += [v.reshape(-1).astype(np.float32) for v in positive_extra]
    if not all_positive:
        return None
    pos = np.stack(all_positive).mean(axis=0)
    if negative_embeddings:
        neg = np.stack([v.reshape(-1).astype(np.float32) for v in negative_embeddings]).mean(axis=0)
        pos = pos - negative_weight * neg
    centroid = pos.reshape(1, -1).astype(np.float32)
    norm = np.linalg.norm(centroid)
    if norm > 0:
        centroid /= norm
    return centroid
