"""Transactional byte accounting for an account's catalogued media."""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

_RESERVATION_LIFE = timedelta(days=7)


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Create an O(1) usage counter, backfilling existing catalog rows once."""
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'media'"
    ).fetchone() is None:
        return

    conn.execute(
        """CREATE TABLE IF NOT EXISTS library_storage_usage (
        id INTEGER PRIMARY KEY CHECK (id = 1), bytes INTEGER NOT NULL)"""
    )
    # Backfill only when the counter is missing: INSERT OR IGNORE alone still
    # runs the SELECT, which summed the whole library on every call. The
    # INSERT is still OR IGNORE: two connections can both find it missing,
    # and the one that writes second must not fail.
    if conn.execute("SELECT 1 FROM library_storage_usage WHERE id = 1").fetchone() is None:
        conn.execute(
            """INSERT OR IGNORE INTO library_storage_usage (id, bytes)
            SELECT 1, COALESCE(SUM(CASE WHEN file_size > 0 THEN file_size ELSE 0 END), 0)
            FROM media"""
        )
    conn.execute(
        """CREATE TRIGGER IF NOT EXISTS iris_library_usage_insert
        AFTER INSERT ON media
        BEGIN
            UPDATE library_storage_usage
            SET bytes = bytes + MAX(COALESCE(NEW.file_size, 0), 0)
            WHERE id = 1;
        END"""
    )
    conn.execute(
        """CREATE TRIGGER IF NOT EXISTS iris_library_usage_delete
        AFTER DELETE ON media
        BEGIN
            UPDATE library_storage_usage
            SET bytes = MAX(0, bytes - MAX(COALESCE(OLD.file_size, 0), 0))
            WHERE id = 1;
        END"""
    )
    conn.execute(
        """CREATE TRIGGER IF NOT EXISTS iris_library_usage_update
        AFTER UPDATE OF file_size ON media
        BEGIN
            UPDATE library_storage_usage
            SET bytes = MAX(
                0,
                bytes - MAX(COALESCE(OLD.file_size, 0), 0)
                      + MAX(COALESCE(NEW.file_size, 0), 0)
            )
            WHERE id = 1;
        END"""
    )


def used_bytes(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT bytes FROM library_storage_usage WHERE id = 1"
    ).fetchone()
    return max(0, int(row[0])) if row is not None else 0


def pending_upload_bytes(conn: sqlite3.Connection) -> int:
    """Bytes reserved by transfers not yet represented in the media catalog.

    A reservation with no word for days was given up on (the app removed, the
    file deleted from the phone): it holds only the bytes that arrived, not
    the room of the whole file for ever. A transfer that resumes counts whole
    again from its next byte.
    """
    given_up = (datetime.now(UTC) - _RESERVATION_LIFE).isoformat()
    row = conn.execute(
        """SELECT COALESCE(SUM(
            CASE WHEN state = 'uploading' AND updated_at < ? THEN received_size ELSE expected_size END
        ), 0)
        FROM sync_uploads
        WHERE state IN ('uploading', 'receiving', 'finalizing', 'pending_processing', 'processing', 'failed_processing')
          AND NOT EXISTS (
              SELECT 1 FROM media WHERE media.content_hash = sync_uploads.expected_hash
          )""",
        (given_up,),
    ).fetchone()
    return max(0, int(row[0])) if row is not None else 0
