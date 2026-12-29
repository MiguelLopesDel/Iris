"""Bring a file that is already on the server into an account's private library.

The Android upload path receives bytes over the network; this one starts from
bytes Iris already holds (an item of a shared space) and clones them, so on a
reflink-capable filesystem saving a shared photo costs no data blocks. From
the queue onwards both paths are the same: a ``sync_uploads`` row in
``pending_processing``, a change in the feed, and :func:`process_upload`.
"""

from __future__ import annotations

import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.accounts.users_db import IrisUser
from core.catalog.indexer_db import init_db
from core.indexing.media_dates import metadata_capture_timestamp
from core.indexing.media_metadata import extract_metadata
from core.library.file_digest import FileDigest
from core.library.fs_clone import clone_whole_file
from core.library.stored_name import stored_name
from core.sync.original_files import held_media_id
from core.sync.sync_db import append_change, ensure_tables, now_iso
from core.sync.upload_processing_workers import UploadProcessingWorkers
from core.sync.upload_reservations import UploadReservationStore

_SAFE_NAME = re.compile(r"[^\w.\- ]+")


class LibraryQuotaExceeded(Exception):
    """The account's library has no room for this file."""


@dataclass(frozen=True)
class Intake:
    state: str  # "pending_processing" | "duplicate"
    upload_id: str | None
    media_id: int | None
    path: Path | None
    created: bool = False


def _known(conn: sqlite3.Connection, sha256: str, media_root: Path) -> Intake | None:
    """Already in the library, or already queued: saving twice is a no-op."""
    media_id = held_media_id(conn, sha256, media_root)
    if media_id is not None:
        return Intake("duplicate", None, media_id, None)
    queued = conn.execute(
        """SELECT id, temp_path FROM sync_uploads
           WHERE expected_hash = ? AND state IN ('pending_processing', 'processing')
           ORDER BY created_at DESC LIMIT 1""",
        (sha256,),
    ).fetchone()
    if queued is not None:
        return Intake("pending_processing", str(queued[0]), None, Path(queued[1]))
    return None


def _holds(path: Path, size: int, sha256: str) -> bool:
    return path.stat().st_size == size and FileDigest.sha256(path) == sha256


def _captured_at(path: Path) -> str:
    """When the item was taken, from the file itself; "" when it does not say.

    With its offset: the catalogue reads a time without one as UTC, as phones
    send it, while a camera writes its own wall clock.
    """
    taken = metadata_capture_timestamp(extract_metadata(path), str(path))
    return datetime.fromtimestamp(taken, UTC).isoformat() if taken else ""


def save_copy(
    user: IrisUser,
    source: Path,
    filename: str,
    sha256: str,
    size: int,
    *,
    strategy: str,
    quota_bytes: int,
    device_id: str | None,
    origin: dict[str, Any],
) -> Intake:
    """Clone ``source`` into ``user``'s library and queue it for processing."""
    init_db(user.db_path).close()
    conn = sqlite3.connect(user.db_path)
    try:
        ensure_tables(conn)
        # Copying a large video takes a while: the account's uploads and edits
        # must not wait for it on a transaction left open here.
        conn.commit()
        known = _known(conn, sha256, user.media_root)
        if known is not None:
            return known
        # The catalogue's counter plus the uploads still queued: O(1), where
        # walking the media folder stat()ed every file of the library.
        if size > UploadReservationStore.remaining_bytes(conn, quota_bytes):
            raise LibraryQuotaExceeded
        name = stored_name(_SAFE_NAME.sub("_", Path(filename).name).strip() or "item")
        month = now_iso()[:7]
        destination_dir = user.media_root / "shared" / month
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / f"{sha256[:12]}-{name}"
        upload_id = uuid.uuid4().hex
        if destination.exists() and not _holds(destination, size, sha256):
            # Something else is there, such as the start of a copy that an
            # older version left behind: keep it and store this one beside it.
            destination = destination_dir / f"{sha256[:12]}-{upload_id[:8]}-{name}"
        if not destination.exists():
            clone_whole_file(source, destination, strategy, size)
        captured_at = _captured_at(destination)
        with conn:
            conn.execute(
                """INSERT INTO sync_uploads
                (id, device_id, filename, expected_size, expected_hash, received_size,
                 state, temp_path, created_at, updated_at, captured_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending_processing', ?, ?, ?, ?)""",
                (upload_id, device_id or "", name, size, sha256, size,
                 str(destination), now_iso(), now_iso(), captured_at),
            )
            append_change(conn, "media", upload_id, "created", 1, {
                "upload_id": upload_id, "filename": name, "path": str(destination),
                "state": "pending_processing", "origin": origin,
            })
        return Intake("pending_processing", upload_id, None, destination, created=True)
    finally:
        conn.close()


def start_processing(
    user: IrisUser,
    intake: Intake,
    on_finished,
    *,
    workers: UploadProcessingWorkers,
) -> None:
    """Submit durable intake work to the server-owned processing worker."""
    if not intake.created or intake.upload_id is None or intake.path is None:
        return
    workers.submit(
        user,
        intake.upload_id,
        intake.path,
        on_finished=lambda _user_id: on_finished(),
    )
