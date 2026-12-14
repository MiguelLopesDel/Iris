"""Moving a library to another embedding model without taking search down.

Vectors from two models are not comparable, so a library cannot be searched
while half of it has been re-encoded. With ``IRIS_MODEL_NEXT`` set, the new
vectors are computed (by an AI worker, see core/ai/ai_jobs.py) into
``embedding_next`` beside the catalogue, while search keeps answering from the
current ones. An item that already has its AI needs only the new vectors: a
worker that can compute them alone gets a vectors job with the item's text
(core/ai_jobs.claim), not the whole pipeline. When every item of a library
has its new vectors, they replace
the old ones in one transaction and the library records the switch, from which
point it is searched with the new model. An administrator can switch a library
before that, when the items left cannot be processed (``complete_if_ready``
with ``force``): those are processed again with the new model. Libraries switch one by one; once all
have, ``IRIS_MODEL`` can be set to the new model and ``IRIS_MODEL_NEXT``
removed.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from core.ai.embedding_models import resolve_embedding_model

_provider = None


def set_next_model_provider(provider) -> None:
    """Where the target model comes from (the instance settings, in the server)."""
    global _provider
    _provider = provider


def next_model() -> str:
    if _provider is not None:
        return (_provider() or "").strip()
    return (os.environ.get("IRIS_MODEL_NEXT") or "").strip()


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS embedding_next (
               meme_id INTEGER PRIMARY KEY,
               model_name TEXT NOT NULL,
               embedding_dim INTEGER NOT NULL,
               embedding BLOB NOT NULL,
               desc_embedding BLOB,
               FOREIGN KEY (meme_id) REFERENCES media(id) ON DELETE CASCADE
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_embedding_next_model_name ON embedding_next(model_name)"
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS embedding_switch (
               model_name TEXT PRIMARY KEY,
               switched_at TEXT NOT NULL
           )"""
    )


def switched_to(db_path: Path | str, model: str) -> bool:
    """Whether this library has already moved to ``model``."""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        return False
    try:
        return conn.execute(
            "SELECT 1 FROM embedding_switch WHERE model_name = ?", (model,)
        ).fetchone() is not None
    except sqlite3.OperationalError:  # no table: never migrated
        return False
    finally:
        conn.close()


def library_model(db_path: Path | str, user_model: str) -> str:
    """The model this library's vectors are in, and so the one to search with."""
    configured = resolve_embedding_model(user_model)
    target = next_model()
    if target and target != configured and switched_to(db_path, target):
        return target
    return configured


def migration_target(db_path: Path | str, user_model: str) -> str:
    """The model a worker should produce vectors for, if this library is moving."""
    target = next_model()
    if target and library_model(db_path, user_model) != target:
        return target
    return ""


def progress(conn: sqlite3.Connection, target: str) -> tuple[int, int]:
    ensure_tables(conn)
    done = conn.execute(
        "SELECT COUNT(*) FROM embedding_next WHERE model_name = ?", (target,)
    ).fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]
    return done, total


# Items of the library that do not have the target's vectors yet.
_LEFT_BEHIND = "SELECT id FROM media WHERE id NOT IN (SELECT meme_id FROM embedding_next WHERE model_name = ?)"


def complete_if_ready(conn: sqlite3.Connection, target: str, *, force: bool = False) -> bool:
    """Swap in the new vectors once every item has them; True if it switched.

    With ``force`` the library switches with what it has, when the rest cannot
    come (files gone, items that failed every attempt). The items left behind
    lose their old vectors, which cannot be searched next to the new model's,
    and wait to be processed again with it: their failed attempts are forgotten.
    A library with no new vectors at all does not switch.
    """
    done, total = progress(conn, target)
    if not done or (done < total and not force):
        return False
    with conn:
        if done < total:
            conn.execute(
                f"UPDATE media_vectors SET embedding = NULL, desc_embedding = NULL"
                f" WHERE media_id IN ({_LEFT_BEHIND})",
                (target,),
            )
            conn.execute(
                f"UPDATE media SET embedding_dim = 0, model_name = '' WHERE id IN ({_LEFT_BEHIND})",
                (target,),
            )
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ai_jobs'"
            ).fetchone():
                conn.execute(
                    f"UPDATE ai_jobs SET attempts = 0, last_error = '', lease_expires_at = 0,"
                    f" device_id = '' WHERE meme_id IN ({_LEFT_BEHIND})",
                    (target,),
                )
        conn.execute(
            """INSERT INTO media_vectors (media_id, embedding, desc_embedding)
               SELECT meme_id, embedding, desc_embedding FROM embedding_next WHERE model_name = ?
               ON CONFLICT(media_id) DO UPDATE SET
                   embedding = excluded.embedding, desc_embedding = excluded.desc_embedding""",
            (target,),
        )
        conn.execute(
            """UPDATE media SET
                   embedding_dim = (SELECT n.embedding_dim FROM embedding_next n WHERE n.meme_id = media.id),
                   model_name = ?
               WHERE id IN (SELECT meme_id FROM embedding_next WHERE model_name = ?)""",
            (target, target),
        )
        conn.execute("DELETE FROM embedding_next WHERE model_name = ?", (target,))
        conn.execute(
            "INSERT OR REPLACE INTO embedding_switch (model_name, switched_at) "
            "VALUES (?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))",
            (target,),
        )
    return True
