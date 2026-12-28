"""Crash-safe shared steps for completing a device media upload."""
from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from core.sync.sync_db import append_change, now_iso
from core.sync.sync_file_ops import VerifiedUploadSource, durable_move_upload


class UnsafeUploadDestinationError(ValueError):
    """A persisted destination escapes the authenticated account library."""


# Uploads a request or the recovery is moving right now, by library and id.
_finishing: set[tuple[str, str]] = set()
_finishing_changed = threading.Condition()


@contextmanager
def finishing_uploads(
    db_path: Path, upload_ids: Iterable[str], *, wait: bool = True
) -> Iterator[bool]:
    """Own the move of these uploads, from claiming them to recording it.

    A request and the periodic recovery both finish ``finalizing`` uploads. A
    move across filesystems is a copy through one staging file per upload: two
    at once could put the other's half-written copy in the library and delete
    the received file. Without ``wait``, yields False when another thread owns
    one of them. Not the library's own lock, which is held while the AI runs.
    """
    library = str(db_path.resolve())
    wanted = {(library, upload_id) for upload_id in upload_ids}
    with _finishing_changed:
        if wait:
            # All at once, so two batches sharing uploads cannot deadlock.
            _finishing_changed.wait_for(lambda: _finishing.isdisjoint(wanted))
        elif not _finishing.isdisjoint(wanted):
            wanted = set()
        owned = bool(wanted)
        _finishing.update(wanted)
    try:
        yield owned
    finally:
        with _finishing_changed:
            _finishing.difference_update(wanted)
            _finishing_changed.notify_all()


def move_upload_into_library(
    temporary: Path,
    destination: Path,
    *,
    media_root: Path,
    upload_id: str,
    expected_size: int,
    expected_hash: str,
    verified_source: VerifiedUploadSource | None = None,
    unsynced_directories: set[Path] | None = None,
) -> None:
    """Durably move a reserved original, refusing destinations outside its account library.

    See :func:`durable_move_upload` for ``unsynced_directories``.
    """
    try:
        destination.resolve().relative_to(media_root.resolve())
    except ValueError as exc:
        raise UnsafeUploadDestinationError(
            "upload destination is outside the account media root"
        ) from exc
    durable_move_upload(
        temporary,
        destination,
        upload_id=upload_id,
        expected_size=expected_size,
        expected_hash=expected_hash,
        verified_source=verified_source,
        unsynced_directories=unsynced_directories,
    )


def record_upload_finalized(
    conn: sqlite3.Connection,
    *,
    upload_id: str,
    filename: str,
    destination: Path,
    captured_at: str,
    commit: bool = True,
) -> int | None:
    """Record the finalizing→pending transition and its change-feed event exactly once.

    Commits unless ``commit`` is false, when the caller commits a whole batch.
    """
    changed = conn.execute(
        "UPDATE sync_uploads SET state = 'pending_processing', updated_at = ? "
        "WHERE id = ? AND state = 'finalizing'",
        (now_iso(), upload_id),
    )
    if changed.rowcount != 1:
        if commit:
            conn.commit()
        return None

    sequence = append_change(conn, "media", upload_id, "created", 1, {
        "upload_id": upload_id,
        "filename": filename,
        "path": str(destination),
        "captured_at": captured_at,
        "state": "pending_processing",
    })
    if commit:
        conn.commit()
    return sequence
