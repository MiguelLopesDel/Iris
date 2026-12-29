"""Find and resume accepted uploads left unfinished by interruptions."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from contextlib import suppress
from pathlib import Path

from core.catalog.sqlite_write_registry import SQLiteWriteCoordinatorRegistry
from core.library.library_operation_lock import serialize_library_operations
from core.library.stored_name import stored_name
from core.sync.original_files import discard_unfinished
from core.sync.sync_db import append_change, now_iso
from core.sync.sync_file_ops import matches_original
from core.sync.upload_finalization import (
    finishing_uploads,
    move_upload_into_library,
    record_upload_finalized,
)
from core.sync.upload_processing_workers import UploadProcessingWorkers

_logger = logging.getLogger("iris.sync")
_RECOVERY_SCAN_INTERVAL_SECONDS = 15


def recover_pending_uploads(
    *,
    users_db_path: Path,
    sync_ai_processing: bool,
    load_model: bool,
    on_finished,
    stop_event: threading.Event,
    processing_workers: UploadProcessingWorkers,
    write_registry: SQLiteWriteCoordinatorRegistry | None = None,
    users=None,
    interrupted_before: str | None = None,
    settle_batches: bool = True,
) -> None:
    """Resume persisted finalization and catalog work for each account.

    With ``settle_batches`` (a single pass at startup), batch uploads left
    ``receiving`` before ``interrupted_before`` (default: now) are resolved
    first. The server does that step on its own before accepting uploads
    and runs its periodic passes without it.

    ``sync_uploads`` is the source of truth. File finalization is idempotent,
    and catalog work is claimed through the same durable lease as live uploads.
    """
    if users is None:
        from core.accounts.users_db import list_users

        users = list_users(users_db_path)

    for user in users:
        if stop_event.is_set():
            return
        # A callable decides per account (instance mode and the owner's choice).
        use_ai = bool(
            (sync_ai_processing(user) if callable(sync_ai_processing) else sync_ai_processing)
            and load_model
        )
        if settle_batches:
            try:
                # First, so a batch upload found complete joins the work below.
                _settle_interrupted_batches(user, write_registry, interrupted_before or now_iso())
            except Exception as exc:
                _logger.warning(
                    "sync_recovery_batches_failed user_id=%s error_type=%s",
                    user.id,
                    type(exc).__name__,
                )
        try:
            conn = sqlite3.connect(user.db_path, timeout=30)
            has_uploads = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sync_uploads'"
            ).fetchone()
            if has_uploads is None:
                conn.close()
                continue
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sync_uploads)")}
            if not {"final_path", "processing_next_attempt_at"}.issubset(columns):
                conn.close()
                continue
            jobs = conn.execute(
                """SELECT id, state, temp_path, final_path FROM sync_uploads
                   WHERE state = 'finalizing'
                      OR state = 'processing'
                      OR (state = 'pending_processing'
                          AND (processing_next_attempt_at = '' OR processing_next_attempt_at <= ?))
                   ORDER BY created_at, id""",
                (now_iso(),),
            ).fetchall()
            conn.close()
        except Exception as exc:
            _logger.warning(
                "sync_recovery_library_failed user_id=%s error_type=%s",
                user.id,
                type(exc).__name__,
            )
            continue

        for upload_id, state, temp_path, final_path in jobs:
            if stop_event.is_set():
                return
            if state == "finalizing":
                candidate = _recover_finalizing_upload(user, str(upload_id), write_registry)
                if candidate is None:
                    continue
            else:
                candidate = Path(final_path) if final_path else Path(temp_path)
            if not candidate.is_file():
                _mark_recovery_failure(
                    user.db_path,
                    str(upload_id),
                    "The accepted original is missing from server storage; recovery is required.",
                    write_registry=write_registry,
                )
                _logger.error(
                    "sync_recovery_media_missing user_id=%s upload_id=%s state=%s",
                    user.id,
                    upload_id,
                    state,
                )
                continue
            try:
                processing_workers.submit(
                    user,
                    str(upload_id),
                    candidate,
                    use_ai=use_ai,
                    on_finished=on_finished,
                )
            except Exception as exc:
                _logger.error(
                    "sync_recovery_job_failed user_id=%s upload_id=%s error_type=%s",
                    user.id,
                    upload_id,
                    type(exc).__name__,
                )


def settle_interrupted_batches(
    *,
    users_db_path: Path,
    write_registry: SQLiteWriteCoordinatorRegistry | None = None,
    users=None,
) -> None:
    """Resolve every account's batch uploads left ``receiving`` by a stop.

    Runs once at startup, before the server accepts uploads: a device sending
    one of these uploads again must find it already resolved, not race this
    step for the same file.
    """
    if users is None:
        from core.accounts.users_db import list_users

        users = list_users(users_db_path)
    before = now_iso()
    for user in users:
        try:
            _settle_interrupted_batches(user, write_registry, before)
        except Exception as exc:
            _logger.warning(
                "sync_recovery_batches_failed user_id=%s error_type=%s",
                user.id,
                type(exc).__name__,
            )


def _settle_interrupted_batches(user, write_registry=None, before: str = "") -> None:
    """Resolve uploads a batch request left in ``receiving`` when the server stopped.

    The batch wrote straight to the final path, so a complete file is checked
    against its declared size and hash: when it matches, the upload becomes
    ``finalizing`` and continues like any interrupted completion. Otherwise
    the upload returns to ``uploading``, so the device sends it again (its
    bytes were never acknowledged), and only then is the partial file removed:
    a row this step did not change is never touched on disk.
    """
    conn = sqlite3.connect(user.db_path, timeout=30)
    try:
        rows = conn.execute(
            "SELECT id, expected_size, expected_hash, final_path FROM sync_uploads "
            "WHERE state = 'receiving' AND updated_at < ?",
            (before,),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    if not rows:
        return
    complete, partial = [], []
    for upload_id, size, digest, final_path in rows:
        path = Path(final_path) if final_path else None
        if path is not None and path.is_file() and matches_original(path, int(size), str(digest)):
            complete.append(str(upload_id))
        else:
            partial.append((str(upload_id), path))

    def settle(connection: sqlite3.Connection) -> list[Path]:
        connection.executemany(
            "UPDATE sync_uploads SET state = 'finalizing', received_size = expected_size, "
            "updated_at = ? WHERE id = ? AND state = 'receiving' AND updated_at < ?",
            [(now_iso(), upload_id, before) for upload_id in complete],
        )
        reset = []
        for upload_id, path in partial:
            changed = connection.execute(
                "UPDATE sync_uploads SET state = 'uploading', final_path = '', received_size = 0, "
                "updated_at = ? WHERE id = ? AND state = 'receiving' AND updated_at < ?",
                (now_iso(), upload_id, before),
            )
            if changed.rowcount == 1 and path is not None:
                reset.append(path)
        return reset

    if write_registry is not None:
        reset = write_registry.submit(user.db_path, settle).result()
    else:
        conn = sqlite3.connect(user.db_path, timeout=30)
        try:
            conn.execute("BEGIN IMMEDIATE")
            reset = settle(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
    # After the reset is committed: nothing points to these partial files now.
    for path in reset:
        with suppress(OSError):  # such as a name too long to exist at all
            discard_unfinished(path)


def _mark_recovery_failure(
    db_path: Path,
    upload_id: str,
    safe_error: str,
    *,
    write_registry: SQLiteWriteCoordinatorRegistry | None = None,
) -> None:
    def mark(conn: sqlite3.Connection) -> None:
        state = conn.execute("SELECT state FROM sync_uploads WHERE id = ?", (upload_id,)).fetchone()
        if state is None or state[0] not in {"pending_processing", "processing"}:
            return
        conn.execute(
            "UPDATE sync_uploads SET state = 'failed_processing', updated_at = ? WHERE id = ?",
            (now_iso(), upload_id),
        )
        append_change(
            conn,
            "media",
            upload_id,
            "updated",
            3,
            {
                "upload_id": upload_id,
                "state": "failed_processing",
                "error": safe_error,
            },
        )

    if write_registry is not None:
        write_registry.submit(db_path, mark).result()
    else:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            mark(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


def _name_too_long(path: Path) -> bool:
    """Whether the name leaves no room for the copy staged beside it."""
    staged = f".{path.name}.{'0' * 32}.staging"  # as durable_move_upload names it
    return len(os.fsencode(staged)) > 255


def _record_destination(
    db_path: Path,
    upload_id: str,
    destination: Path,
    write_registry: SQLiteWriteCoordinatorRegistry | None,
) -> None:
    def record(conn: sqlite3.Connection) -> None:
        conn.execute(
            "UPDATE sync_uploads SET final_path = ?, updated_at = ? "
            "WHERE id = ? AND state = 'finalizing'",
            (str(destination), now_iso(), upload_id),
        )

    if write_registry is not None:
        write_registry.submit(db_path, record).result()
        return
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        with conn:
            record(conn)
    finally:
        conn.close()


def _recover_finalizing_upload(
    user,
    upload_id: str,
    write_registry: SQLiteWriteCoordinatorRegistry | None = None,
) -> Path | None:
    """Finish one persisted original move before handing it to the processor.

    None also when a request is finishing it right now: it is not interrupted.
    """
    with (
        serialize_library_operations(user.db_path),
        finishing_uploads(user.db_path, [upload_id], wait=False) as owned,
    ):
        if not owned:
            return None
        conn = sqlite3.connect(user.db_path)
        row = conn.execute(
            """SELECT filename, expected_size, expected_hash, temp_path, final_path,
                      captured_at, state FROM sync_uploads WHERE id = ?""",
            (upload_id,),
        ).fetchone()
        if row is None or row[6] != "finalizing" or not row[4]:
            conn.close()
            return None
        destination = Path(row[4])
        if _name_too_long(destination) and not destination.exists():
            # Claimed by a version that did not shorten names: no file can be
            # written there. Named after this upload alone, so nothing shares it.
            destination = destination.with_name(f"{upload_id[:8]}-{stored_name(row[0])}")
            try:
                _record_destination(user.db_path, upload_id, destination, write_registry)
            except sqlite3.Error:
                conn.close()
                _logger.error(
                    "sync_recovery_record_failed user_id=%s upload_id=%s", user.id, upload_id
                )
                return None
        try:
            move_upload_into_library(
                Path(row[3]),
                destination,
                media_root=user.media_root,
                upload_id=upload_id,
                expected_size=int(row[1]),
                expected_hash=str(row[2]),
            )
        except (OSError, ValueError) as exc:
            conn.close()
            if isinstance(exc, FileNotFoundError) and not Path(row[3]).exists() and not destination.exists():
                # Neither the received file nor the stored one exists any more
                # (deleted by hand, a disk restored without them). Nothing here
                # can finish it: the device is asked for the bytes again.
                _ask_for_the_bytes_again(user, upload_id, write_registry)
                return None
            _logger.error(
                "sync_recovery_finalize_failed user_id=%s upload_id=%s error_type=%s",
                user.id,
                upload_id,
                type(exc).__name__,
            )
            return None

        conn.close()

        def record(connection: sqlite3.Connection) -> int | None:
            return record_upload_finalized(
                connection,
                upload_id=upload_id,
                filename=row[0],
                destination=destination,
                captured_at=row[5],
                commit=False,
            )

        try:
            if write_registry is None:
                conn = sqlite3.connect(user.db_path)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    sequence = record(conn)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
            else:
                sequence = write_registry.submit(user.db_path, record).result()
        except sqlite3.Error:
            _logger.error(
                "sync_recovery_record_failed user_id=%s upload_id=%s",
                user.id,
                upload_id,
            )
            return None
        return destination if sequence is not None else None


def _ask_for_the_bytes_again(
    user, upload_id: str, write_registry: SQLiteWriteCoordinatorRegistry | None
) -> None:
    def reset(connection: sqlite3.Connection) -> None:
        connection.execute(
            "UPDATE sync_uploads SET state = 'uploading', received_size = 0, final_path = '', "
            "updated_at = ? WHERE id = ? AND state = 'finalizing'",
            (now_iso(), upload_id),
        )

    try:
        if write_registry is None:
            conn = sqlite3.connect(user.db_path, timeout=30)
            try:
                with conn:
                    reset(conn)
            finally:
                conn.close()
        else:
            write_registry.submit(user.db_path, reset).result()
    except sqlite3.Error:
        _logger.error("sync_recovery_reset_failed user_id=%s upload_id=%s", user.id, upload_id)
        return
    _logger.warning("sync_recovery_upload_reset user_id=%s upload_id=%s", user.id, upload_id)


def start_pending_upload_recovery(
    *,
    users_db_path: Path,
    sync_ai_processing: bool,
    load_model: bool,
    on_finished,
    processing_workers: UploadProcessingWorkers,
    write_registry: SQLiteWriteCoordinatorRegistry | None = None,
) -> tuple[threading.Event, threading.Thread]:
    """Start the periodic recovery worker and return its shutdown handles."""
    stop_event = threading.Event()
    worker = threading.Thread(
        target=_run_pending_upload_recovery,
        kwargs={
            "users_db_path": users_db_path,
            "sync_ai_processing": sync_ai_processing,
            "load_model": load_model,
            "on_finished": on_finished,
            "stop_event": stop_event,
            "processing_workers": processing_workers,
            "write_registry": write_registry,
        },
        name="iris-sync-recovery",
        daemon=True,
    )
    worker.start()
    return stop_event, worker


def _run_pending_upload_recovery(
    *,
    users_db_path: Path,
    sync_ai_processing: bool,
    load_model: bool,
    on_finished,
    stop_event: threading.Event,
    processing_workers: UploadProcessingWorkers,
    write_registry: SQLiteWriteCoordinatorRegistry | None = None,
) -> None:
    from core.accounts.users_db import list_users

    # Batch uploads left by a stop were settled at startup, before uploads
    # were accepted (settle_interrupted_batches): a periodic pass never races
    # a request for the same file.
    while not stop_event.is_set():
        try:
            # Read on every pass: an account created while the server runs has
            # uploads to resume too. A plain read; the schema is only checked
            # once per process.
            users = list_users(users_db_path)
        except Exception as exc:
            _logger.error("sync_recovery_users_failed error_type=%s", type(exc).__name__)
            users = []
        recover_pending_uploads(
            settle_batches=False,
            users_db_path=users_db_path,
            sync_ai_processing=sync_ai_processing,
            load_model=load_model,
            on_finished=on_finished,
            stop_event=stop_event,
            users=users,
            processing_workers=processing_workers,
            write_registry=write_registry,
        )
        stop_event.wait(_RECOVERY_SCAN_INTERVAL_SECONDS)
