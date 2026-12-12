"""The catalogue's item table, and the name an older Iris gave it.

Until this version the items lived in ``memes``, a name left from when Iris
only searched memes. Opening an older catalogue renames the table, its indexes
and its triggers once (:func:`rename_legacy`); a catalogue that must stay as it
is (a backup, a library being attached) is read through a temporary view under
the new name (:func:`read_legacy`).
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path

logger = logging.getLogger(__name__)

TABLE = "media"
LEGACY_TABLE = "memes"


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?)",
            (TABLE, LEGACY_TABLE),
        )
    }


def has_legacy_name(conn: sqlite3.Connection) -> bool:
    """Whether the items are still in the table an older Iris named."""
    return LEGACY_TABLE in _tables(conn)


def _renamed(name: str) -> str:
    return name.replace(LEGACY_TABLE, TABLE)


def _with_name(sql: str, kind: str, old: str, new: str) -> str:
    """``sql`` (a CREATE INDEX or CREATE TRIGGER) with its own name changed."""
    pattern = re.compile(
        rf"^(\s*CREATE\s+(?:UNIQUE\s+)?(?:TEMP\s+|TEMPORARY\s+)?{kind}\s+(?:IF\s+NOT\s+EXISTS\s+)?)"
        rf"([\"`\[]?){re.escape(old)}([\"`\]]?)",
        re.IGNORECASE,
    )
    changed, count = pattern.subn(lambda m: f"{m.group(1)}{new}", sql, count=1)
    if not count:
        raise ValueError(f"cannot find the name of {old} in its definition")
    return changed


def rename_legacy(conn: sqlite3.Connection) -> bool:
    """Rename an older catalogue's ``memes`` to ``media``, in one transaction.

    SQLite carries the rename into every trigger body, foreign key and index
    definition, and into ``sqlite_sequence``, so ids are never handed out
    twice. Only the names of the indexes and triggers still say ``memes``:
    those are created again under the new name (an index is rebuilt, once).
    Returns whether anything was renamed; a no-op for a current catalogue.
    """
    if not has_legacy_name(conn):
        return False
    if conn.in_transaction:
        conn.commit()
    started = time.perf_counter()
    # The modern rename rewrites triggers and foreign keys of other tables;
    # the legacy one would leave them pointing at a table that is gone.
    conn.execute("PRAGMA legacy_alter_table=OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        tables = _tables(conn)
        if LEGACY_TABLE not in tables:
            # Another process renamed it while this one waited for the lock.
            conn.rollback()
            return False
        if TABLE in tables:
            # Something created an empty table under the new name before the
            # rename ran; with items in both there is no safe choice.
            if conn.execute(f"SELECT 1 FROM {TABLE} LIMIT 1").fetchone():  # noqa: S608
                raise RuntimeError(
                    f"catalogue has items both in {LEGACY_TABLE!r} and {TABLE!r}; not renaming"
                )
            conn.execute(f"DROP TABLE {TABLE}")
        conn.execute(f"ALTER TABLE {LEGACY_TABLE} RENAME TO {TABLE}")
        named = conn.execute(
            "SELECT type, name, sql FROM sqlite_master"
            " WHERE type IN ('index', 'trigger') AND sql IS NOT NULL AND instr(name, ?) > 0",
            (LEGACY_TABLE,),
        ).fetchall()
        for kind, name, sql in named:
            new = _renamed(name)
            conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
            try:
                conn.execute(_with_name(sql, kind.upper(), name, new))
            except (sqlite3.OperationalError, ValueError) as exc:
                # One the current code no longer has, or would make differently:
                # the schema setup creates every index and trigger it needs.
                logger.warning("catalogue rename: %s %s left out (%s)", kind, name, exc)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    logger.info(
        "catalogue table %s renamed to %s in %.1f s",
        LEGACY_TABLE, TABLE, time.perf_counter() - started,
    )
    return True


def read_legacy(conn: sqlite3.Connection) -> None:
    """Let a read-only connection to an older catalogue read its items as ``media``.

    A temporary view, kept by this connection alone: the file is not changed.
    No-op for a current catalogue.
    """
    if has_legacy_name(conn) and TABLE not in _tables(conn):
        conn.execute(f"CREATE TEMP VIEW IF NOT EXISTS {TABLE} AS SELECT * FROM main.{LEGACY_TABLE}")


def connect_read_only(path: str | Path, *, options: str = "mode=ro", **kwargs) -> sqlite3.Connection:
    """A read-only connection to a catalogue of any Iris version, its items as ``media``."""
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?{options}", uri=True, **kwargs)
    try:
        read_legacy(conn)
    except sqlite3.Error:
        conn.close()
        raise
    return conn
