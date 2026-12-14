"""Per-library persistence for device synchronization."""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

from core.catalog.catalog_changes import ensure_origins
from core.library.library_quota import ensure_tables as ensure_library_quota_tables


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sync_changes (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL, operation TEXT NOT NULL, revision INTEGER NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sync_uploads (
        id TEXT PRIMARY KEY, device_id TEXT NOT NULL, filename TEXT NOT NULL,
        expected_size INTEGER NOT NULL, expected_hash TEXT NOT NULL, received_size INTEGER NOT NULL DEFAULT 0,
        captured_at TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, temp_path TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"""
    )
    upload_columns = {row[1] for row in conn.execute("PRAGMA table_info(sync_uploads)")}
    for name, declaration in (
        ("source_id", "TEXT NOT NULL DEFAULT ''"),
        ("source_name", "TEXT NOT NULL DEFAULT ''"),
        ("source_relative_path", "TEXT NOT NULL DEFAULT ''"),
        ("source_volume", "TEXT NOT NULL DEFAULT ''"),
        ("source_media_store_id", "TEXT NOT NULL DEFAULT ''"),
        ("source_generation", "INTEGER NOT NULL DEFAULT 0"),
        ("source_media_kind", "TEXT NOT NULL DEFAULT ''"),
        ("client_upload_id", "TEXT"),
        ("final_path", "TEXT NOT NULL DEFAULT ''"),
        ("processing_lease_token", "TEXT"),
        ("processing_lease_until", "TEXT NOT NULL DEFAULT ''"),
        ("processing_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("processing_next_attempt_at", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in upload_columns:
            conn.execute(f"ALTER TABLE sync_uploads ADD COLUMN {name} {declaration}")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS device_sources (
        device_id TEXT NOT NULL, source_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
        relative_path TEXT NOT NULL DEFAULT '', volume TEXT NOT NULL DEFAULT '',
        media_kind TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
        PRIMARY KEY (device_id, source_id))"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS media_origins (
        media_id INTEGER NOT NULL, device_id TEXT NOT NULL, source_id TEXT NOT NULL,
        media_store_id TEXT NOT NULL DEFAULT '', source_generation INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        PRIMARY KEY (media_id, device_id, source_id, media_store_id),
        FOREIGN KEY (media_id) REFERENCES media(id) ON DELETE CASCADE)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sync_processing_leases (
        lock_name TEXT PRIMARY KEY, owner_token TEXT NOT NULL,
        lease_until TEXT NOT NULL)"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_changes_sequence ON sync_changes(sequence)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sync_changes_entity "
        "ON sync_changes(entity_type, entity_id, sequence)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_origins_source ON media_origins(device_id, source_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_uploads_state ON sync_uploads(state)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sync_uploads_hash_state "
        "ON sync_uploads(expected_hash, state)"
    )
    # The same check covers uploads moved into the library but not cataloged yet.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_uploads_final_path ON sync_uploads(final_path)")
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_uploads_client_id
        ON sync_uploads(device_id, client_upload_id)
        WHERE client_upload_id IS NOT NULL"""
    )
    ensure_library_quota_tables(conn)
    ensure_origins(conn)


def append_change(conn: sqlite3.Connection, entity_type: str, entity_id: str, operation: str, revision: int, payload: dict) -> int:
    cursor = conn.execute(
        "INSERT INTO sync_changes (entity_type, entity_id, operation, revision, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (entity_type, entity_id, operation, revision, json.dumps(payload, separators=(",", ":")), now_iso()),
    )
    return int(cursor.lastrowid)


def record_origin(
    conn: sqlite3.Connection,
    media_id: int,
    device_id: str,
    source: dict,
) -> None:
    """Attach a device source to an item without trusting it as a filesystem path."""
    if not source.get("id"):
        return
    conn.execute(
        """INSERT INTO device_sources
        (device_id, source_id, name, relative_path, volume, media_kind, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, source_id) DO UPDATE SET
        name=excluded.name, relative_path=excluded.relative_path, volume=excluded.volume,
        media_kind=excluded.media_kind, updated_at=excluded.updated_at""",
        (device_id, source["id"], source.get("name", ""), source.get("relative_path", ""),
         source.get("volume", ""), source.get("media_kind", ""), now_iso()),
    )
    conn.execute(
        """INSERT OR REPLACE INTO media_origins
        (media_id, device_id, source_id, media_store_id, source_generation, created_at)
        VALUES (?, ?, ?, ?, ?, ?)""",
        (media_id, device_id, source["id"], source.get("media_store_id", ""),
         source.get("generation", 0), now_iso()),
    )


def _source_path(source_id: str) -> str:
    """The folder of an iris-sync source id, ``pc:<computer>:<folder>``; "" for others."""
    parts = source_id.split(":", 2)
    return parts[2] if len(parts) == 3 and parts[0] == "pc" else ""


def _within(path: str, folder: str) -> bool:
    if path == folder:
        return True
    base = folder.rstrip("/\\")
    return any(path.startswith(base + sep) for sep in ("/", "\\"))


# What one look at a computer's folder covers may cost: the subfolders most
# recently sent from, and the items read from each.
COVER_SOURCES = 2000
COVER_SOURCES_PER_FOLDER = 24


def folder_covers(conn: sqlite3.Connection, device_id: str, folders: list[str],
                  per_folder: int = 3) -> dict[str, list[int]]:
    """The media ids most recently sent from each of a computer's folders (subfolders too).

    Reads the computer's sources, then a few rows per source through
    ``idx_media_origins_source``; never the whole library.
    """
    try:
        sources = [
            (row[0], _source_path(row[0]))
            for row in conn.execute(
                "SELECT source_id FROM device_sources WHERE device_id = ?"
                " ORDER BY updated_at DESC LIMIT ?",
                (device_id, COVER_SOURCES),
            )
        ]
    except sqlite3.OperationalError:  # a library that never received anything
        return {}
    covers: dict[str, list[int]] = {}
    for folder in folders:
        mine = [source for source, path in sources if path and _within(path, folder)]
        latest: list[tuple[int, int]] = []
        for source in mine[:COVER_SOURCES_PER_FOLDER]:
            latest += conn.execute(
                "SELECT rowid, media_id FROM media_origins WHERE device_id = ? AND source_id = ?"
                " ORDER BY rowid DESC LIMIT ?",
                (device_id, source, per_folder),
            ).fetchall()
        ids: list[int] = []
        for _rowid, media_id in sorted(latest, reverse=True):
            if media_id not in ids:
                ids.append(int(media_id))
        if ids:
            covers[folder] = ids[:per_folder]
    return covers


def changes_after(conn: sqlite3.Connection, cursor: int, limit: int) -> list[dict]:
    rows = conn.execute(
        "SELECT sequence, entity_type, entity_id, operation, revision, payload_json, created_at FROM sync_changes WHERE sequence > ? ORDER BY sequence LIMIT ?",
        (cursor, limit),
    ).fetchall()
    return [
        {"cursor": int(row[0]), "entity_type": row[1], "entity_id": row[2], "operation": row[3], "revision": int(row[4]), "payload": json.loads(row[5]), "created_at": row[6]}
        for row in rows
    ]
