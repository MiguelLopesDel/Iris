"""Catalog persistence shared by AI and non-AI device-upload ingestion."""
from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from pathlib import Path

from core.sync.sync_db import record_origin
from core.sync.upload_processing_state import record_upload_processing_result
from core.sync.upload_source import source_from_upload_row


class UploadCatalogWriter:
    """Read and complete upload-related catalog records on a caller's transaction.

    The caller owns the SQLite connection and transaction. Upload completion
    writes its origin, state transition, and change-feed event atomically.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def find_media_id_by_hash(
        self,
        content_hash: str,
        *,
        latest_first: bool = False,
    ) -> int | None:
        ordering = " ORDER BY id DESC" if latest_first else ""
        row = self._connection.execute(
            f"SELECT id FROM media WHERE content_hash = ?{ordering} LIMIT 1",
            (content_hash,),
        ).fetchone()
        return int(row[0]) if row is not None else None

    def find_media_id_of_file(
        self, content_hash: str, file_path: Path, media_root: Path
    ) -> int | None:
        """The item whose original is ``file_path`` itself, if there is one.

        An attempt that stopped after cataloging leaves such an item behind.
        To the hash alone it looks like another copy of the same content, and
        deleting "the other copy" would delete the only one.
        """
        for media_id, path, storage_path in self._connection.execute(
            "SELECT id, caminho, storage_path FROM media WHERE content_hash = ? ORDER BY id",
            (content_hash,),
        ):
            places = [Path(path)] if path else []
            if storage_path:
                places.append(media_root / storage_path)
            if any(_same_file(place, file_path) for place in places):
                return int(media_id)
        return None

    def complete_upload(
        self,
        *,
        upload: Mapping[str, object] | sqlite3.Row,
        upload_id: str,
        lease_token: str,
        media_id: int | None,
        state: str = "ready",
    ) -> int:
        if media_id is not None:
            record_origin(
                self._connection,
                media_id,
                str(upload["device_id"]),
                source_from_upload_row(upload),
            )
        return record_upload_processing_result(
            self._connection,
            upload_id=upload_id,
            lease_token=lease_token,
            media_id=media_id,
            state=state,
        )

    def latest_change_cursor(self, upload_id: str) -> int:
        row = self._connection.execute(
            "SELECT MAX(sequence) FROM sync_changes "
            "WHERE entity_type = 'media' AND entity_id = ?",
            (upload_id,),
        ).fetchone()
        return int(row[0] or 0)


def _same_file(one: Path, other: Path) -> bool:
    try:
        return one.samefile(other)
    except OSError:
        return one == other
