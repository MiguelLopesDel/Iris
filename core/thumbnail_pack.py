"""A library's thumbnails in one append-only file, found by media id.

Each thumbnail used to be its own small file. On a cold hard disk a page of
60 of them cost about 60 name lookups and 60 seeks (about a second), against
one seek for 60 records next to each other in one file. So the thumbnails of
a library live in ``pack.bin``: records of a 24-byte header (length u32,
crc32 u32, the 16-byte key) followed by the JPEG, only ever appended. Where
each item's record is lives in ``pack.db``, a SQLite of its own (not the
catalogue: no contention with the catalogue's writer, and not in backups),
keyed by the media id, so a page reads a few index pages and then the records.

Crash safety: a record is appended under a lock, synced to disk, and only
then is its index row committed. A row pointing past the end of the file, or
at a record whose length, key or crc does not match, is not served: the
caller falls back to a thumbnail file or builds the thumbnail again, and the
new record replaces the row. Bytes of records nobody points at any more (a
thumbnail built again, a trashed item) stay in the file until the pack is
laid out again.

A row of length 0 says the item has no thumbnail at all (an SVG, a video
without a usable frame), so the warm-up does not read the original again.

Nothing is kept in memory beyond SQLite's page cache and two open files.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import sqlite3
import struct
import threading
import zlib
from collections import OrderedDict
from pathlib import Path

HEADER = struct.Struct("<II16s")
PACK_FILE = "pack.bin"
INDEX_FILE = "pack.db"
# Appends stop below this much free space: the disk also holds the originals.
MIN_FREE_BYTES = 256 * 1024 * 1024
# Packs kept open per process (one per library in use).
_OPEN_PACKS = 64

_SCHEMA = """
CREATE TABLE IF NOT EXISTS thumbnails (
    media_id INTEGER PRIMARY KEY,
    key BLOB NOT NULL,
    offset INTEGER NOT NULL,
    length INTEGER NOT NULL
)
"""


def key_bytes(key: str) -> bytes | None:
    """The 16 bytes of a hex key (an md5), or None if it is not one."""
    if len(key) != 32:
        return None
    try:
        return bytes.fromhex(key)
    except ValueError:
        return None


class ThumbnailPack:
    """The pack of one thumbnail folder. Thread-safe; see :func:`open_pack`."""

    def __init__(self, directory: Path, *, min_free_bytes: int = MIN_FREE_BYTES):
        self.directory = Path(directory)
        self.pack_path = self.directory / PACK_FILE
        self.index_path = self.directory / INDEX_FILE
        self.min_free_bytes = min_free_bytes
        self._write_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._reader: sqlite3.Connection | None = None
        self._writer: sqlite3.Connection | None = None
        self._read_fd: int | None = None
        self._append_fd: int | None = None

    # -- reading ---------------------------------------------------------

    def lookup(self, media_id: int) -> tuple[bytes, int, int] | None:
        """``(key, offset, length)`` of the item's row, or None."""
        with self._read_lock:
            reader = self._reading()
            if reader is None:
                return None
            try:
                row = reader.execute(
                    "SELECT key, offset, length FROM thumbnails WHERE media_id = ?", (int(media_id),)
                ).fetchone()
            except sqlite3.Error:
                return None  # being created by another process, or unreadable: not held
        return (bytes(row[0]), int(row[1]), int(row[2])) if row else None

    def knows(self, media_id: int, key: bytes) -> bool:
        """Whether the item has a row for this key: a thumbnail, or the answer that it has none."""
        found = self.lookup(media_id)
        return found is not None and found[0] == key

    def get(self, media_id: int, key: bytes) -> bytes | None:
        """The item's thumbnail for this key; b"" if it has none; None if not held here."""
        found = self.lookup(media_id)
        if found is None or found[0] != key:
            return None
        _key, offset, length = found
        if length == 0:
            return b""
        fd = self._reading_fd()
        if fd is None:
            return None
        try:
            record = os.pread(fd, HEADER.size + length, offset)
        except OSError:
            return None
        if len(record) != HEADER.size + length:
            return None  # past the end: an append that never reached the disk
        stored_length, crc, stored_key = HEADER.unpack_from(record)
        data = record[HEADER.size:]
        if stored_length != length or stored_key != key or zlib.crc32(data) != crc:
            return None
        return data

    def _reading(self) -> sqlite3.Connection | None:
        if self._reader is None:
            if not self.index_path.exists():
                return None  # nothing written yet: a read creates no file
            self._reader = self._connect()
        return self._reader

    def _reading_fd(self) -> int | None:
        if self._read_fd is None:
            with self._read_lock:
                if self._read_fd is None:
                    try:
                        self._read_fd = os.open(self.pack_path, os.O_RDONLY | os.O_CLOEXEC)
                    except FileNotFoundError:
                        return None
        return self._read_fd

    # -- writing ---------------------------------------------------------

    def put(self, media_id: int, key: bytes, data: bytes) -> bool:
        """Append the item's thumbnail (b"": it has none) and point its row at it.

        False when it could not be stored (no space, a write error): the
        caller serves what it built and the next request builds it again.
        """
        if len(key) != 16:
            raise ValueError("a thumbnail key is 16 bytes")
        with self._write_lock:
            try:
                fd = self._appending_fd()
                if data and not self._room_for(len(data)):
                    return False
                fcntl.flock(fd, fcntl.LOCK_EX)  # another process appending to the same pack
                try:
                    offset = os.fstat(fd).st_size if data else 0
                    if data:
                        record = HEADER.pack(len(data), zlib.crc32(data), key) + data
                        try:
                            written = os.pwrite(fd, record, offset)
                            if written != len(record):
                                raise OSError("short write")
                            os.fdatasync(fd)
                        except OSError:
                            # Leave no partial record behind for the next append.
                            with contextlib.suppress(OSError):
                                os.ftruncate(fd, offset)
                            raise
                    writer = self._writing()
                    with writer:
                        writer.execute(
                            "INSERT OR REPLACE INTO thumbnails (media_id, key, offset, length)"
                            " VALUES (?, ?, ?, ?)",
                            (int(media_id), key, offset, len(data)),
                        )
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except (OSError, sqlite3.Error):
                return False
        return True

    def _room_for(self, size: int) -> bool:
        stats = os.statvfs(self.directory)
        return stats.f_bavail * stats.f_frsize - size >= self.min_free_bytes

    def _appending_fd(self) -> int:
        if self._append_fd is None:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._append_fd = os.open(
                self.pack_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600
            )
        return self._append_fd

    def _writing(self) -> sqlite3.Connection:
        if self._writer is None:
            self._writer = self._connect(create=True)
        return self._writer

    def _connect(self, *, create: bool = False) -> sqlite3.Connection:
        if create and not self.index_path.exists():
            # Created private, like the pack: thumbnails show the library.
            os.close(os.open(self.index_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600))
        conn = sqlite3.connect(self.index_path, timeout=30, check_same_thread=False)
        # WAL: a page's reads never wait for an append's sync. NORMAL: a
        # power loss may lose the last rows (rebuilt on demand), never point
        # one at bytes that did not reach the disk, which are synced first.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        if create:
            conn.execute(_SCHEMA)
            conn.commit()
        return conn

    def close(self) -> None:
        with self._write_lock, self._read_lock:
            for conn in (self._reader, self._writer):
                if conn is not None:
                    conn.close()
            for fd in (self._read_fd, self._append_fd):
                if fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(fd)
            self._reader = self._writer = None
            self._read_fd = self._append_fd = None


_packs: OrderedDict[Path, ThumbnailPack] = OrderedDict()
_packs_lock = threading.Lock()


def open_pack(directory: Path) -> ThumbnailPack:
    """The pack of this thumbnail folder, shared by the threads of the process."""
    directory = Path(directory)
    with _packs_lock:
        pack = _packs.get(directory)
        if pack is None:
            pack = _packs[directory] = ThumbnailPack(directory)
            while len(_packs) > _OPEN_PACKS:
                _packs.popitem(last=False)[1].close()
        else:
            _packs.move_to_end(directory)
        return pack


def close_packs() -> None:
    with _packs_lock:
        while _packs:
            _packs.popitem()[1].close()
