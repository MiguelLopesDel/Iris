import sqlite3
import threading
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.catalog.indexer_db import ensure_collection_cover_column


def _close_all_connections(connections: list[sqlite3.Connection], lock: threading.Lock) -> None:
    """Close every SQLite connection opened by a DatabaseManager across worker threads."""
    with lock:
        pending = list(connections)
        connections.clear()
    for conn in pending:
        try:
            conn.close()
        except Exception:
            pass


class CollectionNameTaken(ValueError):
    """Another album already has this name; the message is for the user."""

    def __init__(self, name: str):
        super().__init__(f"Já existe um álbum chamado “{name}”")
        self.name = name


@contextmanager
def _naming_collection(conn: sqlite3.Connection, name: str) -> Iterator[None]:
    """Commit the write that gives an album its name, or undo it.

    A refused statement leaves its transaction open on this thread's lasting
    connection, and with it the write lock: every other writer would wait.
    """
    try:
        with conn:
            yield
    except sqlite3.IntegrityError as exc:
        if (
            exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE
            and "collections.name" in str(exc)
        ):
            raise CollectionNameTaken(name) from exc
        raise


class _LastingConnection(sqlite3.Connection):
    """A connection kept for a thread's whole life, which a refused write must not poison.

    Python opens a transaction before the first write. When that write is then
    refused (another writer held the database for too long), the transaction
    stays open: the next read pins what it sees, so the thread answers with an
    old catalogue, and each later write fails at once. The transaction holds
    nothing yet, so it is undone; one that was already open is its owner's.
    """

    def execute(self, *args: Any) -> sqlite3.Cursor:
        return self._undoing_an_empty_transaction(super().execute, args)

    def executemany(self, *args: Any) -> sqlite3.Cursor:
        return self._undoing_an_empty_transaction(super().executemany, args)

    def _undoing_an_empty_transaction(self, run: Callable[..., sqlite3.Cursor], args: tuple) -> sqlite3.Cursor:
        already_open = self.in_transaction
        try:
            return run(*args)
        except BaseException:
            if not already_open and self.in_transaction:
                self.rollback()
            raise


class DatabaseManager:
    """Manages SQLite connections with thread-local persistence and WAL mode."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._connections: list[sqlite3.Connection] = []
        # Close every thread-local SQLite connection as soon as an evicted
        # backend is no longer held by any in-flight request, avoiding FD buildup.
        # Disabled at interpreter exit: daemon worker threads may still be winding
        # down when atexit runs, and closing a shared SQLite connection from
        # another thread during C teardown can segfault; the OS reclaims FDs on exit.
        self._finalizer = weakref.finalize(self, _close_all_connections, self._connections, self._conn_lock)
        self._finalizer.atexit = False
        self._known_tables: frozenset[str] = frozenset()
        self._library_roots: dict[int, Path] = {}
        self._table_columns_cache: dict[str, frozenset[str]] = {}
        if self.db_path.exists():
            self._known_tables = self._load_known_tables()
            self._library_roots = self._load_libraries()

    def get_connection(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self.db_path, timeout=15.0, check_same_thread=False, factory=_LastingConnection
            )
            conn.row_factory = sqlite3.Row
            # Enable WAL mode and a generous busy timeout for concurrent multi-user traffic.
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            with self._conn_lock:
                self._connections.append(conn)
            self._local.conn = conn
        return conn

    def close(self) -> None:
        """Close all SQLite connections tracked by this manager."""
        self._local.conn = None
        self._finalizer()

    def _load_known_tables(self) -> frozenset[str]:
        if not self.db_path.exists():
            return frozenset()
        conn = self.get_connection()
        return frozenset(
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        )

    def invalidate_table_cache(self) -> None:
        self._known_tables = self._load_known_tables()
        self._table_columns_cache.clear()

    def has_collections_tables(self) -> bool:
        return "collections" in self._known_tables and "media_collections" in self._known_tables

    def has_concept_tables(self) -> bool:
        return "concepts" in self._known_tables

    def get_library_roots(self) -> dict[int, Path]:
        return self._library_roots

    def _load_libraries(self) -> dict[int, Path]:
        if "media_libraries" not in self._known_tables:
            return {}
        conn = self.get_connection()
        rows = conn.execute("SELECT id, root_path FROM media_libraries").fetchall()
        mapping = {}
        for row in rows:
            try:
                mapping[int(row["id"])] = Path(str(row["root_path"])).resolve()
            except Exception:
                continue
        return mapping

    def table_columns(self, table: str) -> frozenset[str]:
        if table in self._table_columns_cache:
            return self._table_columns_cache[table]
        conn = self.get_connection()
        cols = frozenset(row[1] for row in conn.execute(f"PRAGMA table_info({table})"))
        self._table_columns_cache[table] = cols
        return cols

    # -- Collections Operations --
    def list_collections(self) -> list[dict[str, Any]]:
        if not self.db_path.exists() or not self.has_collections_tables():
            return []
        conn = self.get_connection()
        ensure_collection_cover_column(conn)
        # The chosen cover while it is still in the album; otherwise the newest item.
        rows = conn.execute(
            """
            SELECT c.id, c.name, c.description, COUNT(mc.meme_id) AS count,
                   COALESCE(
                       (SELECT chosen.meme_id FROM media_collections chosen
                        WHERE chosen.collection_id = c.id AND chosen.meme_id = c.cover_meme_id),
                       MAX(mc.meme_id)
                   ) AS cover_db_id,
                   c.cover_meme_id IS NOT NULL AS cover_chosen
            FROM collections c
            LEFT JOIN media_collections mc ON mc.collection_id = c.id
            GROUP BY c.id
            ORDER BY c.name
            """
        ).fetchall()
        return [{**dict(row), "cover_chosen": bool(row["cover_chosen"])} for row in rows]

    def set_collection_cover(self, collection_id: int, db_id: int | None) -> bool:
        """Make ``db_id`` the album's cover; None goes back to the newest item.

        False when the item is not in the album: a cover from outside it
        would show something the album does not hold.
        """
        conn = self.get_connection()
        ensure_collection_cover_column(conn)
        if db_id is not None and conn.execute(
            "SELECT 1 FROM media_collections WHERE collection_id = ? AND meme_id = ?",
            (collection_id, db_id),
        ).fetchone() is None:
            return False
        conn.execute("UPDATE collections SET cover_meme_id = ? WHERE id = ?", (db_id, collection_id))
        conn.commit()
        return True

    def create_collection(self, name: str, description: str = "") -> int:
        import datetime as _dt
        conn = self.get_connection()
        name = name.strip()
        if not name:
            raise ValueError("O nome do álbum não pode ficar em branco")
        with _naming_collection(conn, name):
            cursor = conn.execute(
                "INSERT INTO collections (name, description, created_at) VALUES (?, ?, ?)",
                (name, description.strip(), _dt.datetime.now().isoformat()),
            )
        return int(cursor.lastrowid)

    def rename_collection(self, collection_id: int, new_name: str) -> bool:
        conn = self.get_connection()
        new_name = new_name.strip()
        if not new_name:
            raise ValueError("O nome do álbum não pode ficar em branco")
        with _naming_collection(conn, new_name):
            cursor = conn.execute(
                "UPDATE collections SET name = ? WHERE id = ?", (new_name, collection_id)
            )
        return cursor.rowcount > 0

    def delete_collection(self, collection_id: int) -> bool:
        conn = self.get_connection()
        conn.execute("DELETE FROM media_collections WHERE collection_id = ?", (collection_id,))
        cursor = conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
        conn.commit()
        return cursor.rowcount > 0

    def add_records_to_collection(self, db_ids: list[int], collection_id: int) -> int:
        import datetime as _dt
        if not db_ids:
            return 0
        now = _dt.datetime.now().isoformat()
        conn = self.get_connection()
        conn.executemany(
            "INSERT OR IGNORE INTO media_collections (meme_id, collection_id, added_at) VALUES (?, ?, ?)",
            [(db_id, collection_id, now) for db_id in db_ids],
        )
        conn.commit()
        return len(db_ids)

    def remove_records_from_collection(self, db_ids: list[int], collection_id: int) -> None:
        if not db_ids:
            return
        conn = self.get_connection()
        conn.executemany(
            "DELETE FROM media_collections WHERE meme_id = ? AND collection_id = ?",
            [(db_id, collection_id) for db_id in db_ids],
        )
        conn.commit()

    def get_record_collections(self, db_id: int) -> list[dict[str, Any]]:
        if not self.db_path.exists() or not self.has_collections_tables():
            return []
        conn = self.get_connection()
        rows = conn.execute(
            """
            SELECT c.id, c.name
            FROM collections c
            JOIN media_collections mc ON mc.collection_id = c.id
            WHERE mc.meme_id = ?
            ORDER BY c.name
            """,
            (db_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_collection_db_ids(self, collection_ids: frozenset[int]) -> frozenset[int]:
        if not collection_ids or not self.has_collections_tables():
            return frozenset()
        placeholders = ",".join("?" * len(collection_ids))
        conn = self.get_connection()
        rows = conn.execute(
            f"SELECT meme_id FROM media_collections WHERE collection_id IN ({placeholders})",
            list(collection_ids),
        ).fetchall()
        return frozenset(row[0] for row in rows)
