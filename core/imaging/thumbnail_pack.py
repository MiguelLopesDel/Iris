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
thumbnail built again, a deleted item) stay in the file until the pack is
laid out again (core/imaging/thumbnail_relay.py).

Laying it out again writes a new file and swaps to it: which file the offsets
are in is the index's ``user_version`` (0: ``pack.bin``; n: ``pack.n.bin``),
changed in the same transaction as the rows. A reader takes both in one
statement, so it never reads an offset of one file in another; when the record
is not there any more it looks again, in case of a swap since the lookup.
A writer checks, once it holds the lock of the file it appends to, that it is
still the current one.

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
from typing import NamedTuple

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
);
CREATE TABLE IF NOT EXISTS thumbnail_revisions (
    media_id INTEGER PRIMARY KEY,
    revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pack_state (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def key_bytes(key: str) -> bytes | None:
    """The 16 bytes of a hex key (an md5), or None if it is not one."""
    if len(key) != 32:
        return None
    try:
        return bytes.fromhex(key)
    except ValueError:
        return None


def pack_file(directory: Path, generation: int) -> Path:
    """The file of this generation of the pack (see the module's docstring)."""
    return Path(directory) / (f"pack.{generation}.bin" if generation else PACK_FILE)


class Held(NamedTuple):
    """An item's row: its key, and where its record is in which file."""

    key: bytes
    offset: int
    length: int
    generation: int


class PackFile:
    """An open file of the pack, closed when nobody uses it any more.

    Not closed by whoever replaces it: another thread may be reading from it,
    and the number of a closed descriptor is given to the next file opened.
    """

    def __init__(self, path: Path, flags: int, generation: int):
        self.fd = -1
        self.generation = generation
        self.fd = os.open(path, flags | os.O_CLOEXEC, 0o600)

    def close(self) -> None:
        fd, self.fd = self.fd, -1
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)

    __del__ = close


def read_record(fd: int, offset: int, length: int, key: bytes) -> bytes | None:
    """The JPEG of a record, or None when what is there is not that record."""
    record = os.pread(fd, HEADER.size + length, offset)
    if len(record) != HEADER.size + length:
        return None  # past the end: an append that never reached the disk
    stored_length, crc, stored_key = HEADER.unpack_from(record)
    data = record[HEADER.size:]
    if stored_length != length or stored_key != key or zlib.crc32(data) != crc:
        return None
    return data


def pack_record(key: bytes, data: bytes) -> bytes:
    return HEADER.pack(len(data), zlib.crc32(data), key) + data


class ThumbnailPack:
    """The pack of one thumbnail folder. Thread-safe; see :func:`open_pack`."""

    def __init__(self, directory: Path, *, min_free_bytes: int = MIN_FREE_BYTES):
        self.directory = Path(directory)
        self.index_path = self.directory / INDEX_FILE
        self.min_free_bytes = min_free_bytes
        self._write_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._reader: sqlite3.Connection | None = None
        self._writer: sqlite3.Connection | None = None
        self._read_file: PackFile | None = None
        self._append_file: PackFile | None = None
        self._revisions: dict[int, int] | None = None

    # -- reading ---------------------------------------------------------

    @property
    def pack_path(self) -> Path:
        """The file the records are in now."""
        return pack_file(self.directory, self._generation())

    def _generation(self) -> int:
        with self._read_lock:
            reader = self._reading()
            return int(reader.execute("PRAGMA user_version").fetchone()[0]) if reader else 0

    def lookup(self, media_id: int) -> Held | None:
        """The item's row, with the file its offset is in, or None."""
        with self._read_lock:
            reader = self._reading()
            if reader is None:
                return None
            try:
                row = reader.execute(
                    "SELECT key, offset, length, user_version"
                    " FROM thumbnails, pragma_user_version WHERE media_id = ?",
                    (int(media_id),),
                ).fetchone()
            except sqlite3.Error:
                return None  # being created by another process, or unreadable: not held
        return Held(bytes(row[0]), int(row[1]), int(row[2]), int(row[3])) if row else None

    def knows(self, media_id: int, key: bytes) -> bool:
        """Whether the item has a row for this key: a thumbnail, or the answer that it has none."""
        found = self.lookup(media_id)
        return found is not None and found.key == key

    def revision_of(self, media_id: int) -> int:
        """Revision stored for ``media_id`` (0 when never explicitly revised).

        Cached in memory per pack and read-only: never creates ``pack.db`` on a
        missing directory.
        """
        with self._read_lock:
            if self._revisions is None:
                reader = self._reading()
                if reader is None:
                    return 0
                try:
                    rows = reader.execute("SELECT media_id, revision FROM thumbnail_revisions").fetchall()
                    self._revisions = {int(mid): int(rev) for mid, rev in rows}
                except sqlite3.Error:
                    self._revisions = {}
            return self._revisions.get(int(media_id), 0)

    def state(self, name: str) -> str | None:
        """Read a maintenance value from ``pack_state`` (None when absent; read-only)."""
        with self._read_lock:
            reader = self._reading()
            if reader is None:
                return None
            try:
                row = reader.execute("SELECT value FROM pack_state WHERE name = ?", (name,)).fetchone()
                return str(row[0]) if row is not None else None
            except sqlite3.Error:
                return None

    def set_state(self, name: str, value: str) -> None:
        """Persist a maintenance value in ``pack_state``."""
        with self._write_lock:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            writer = self._writing()
            with writer:
                writer.execute(
                    "INSERT OR REPLACE INTO pack_state (name, value) VALUES (?, ?)", (name, value)
                )

    def put_revision(self, media_id: int, key: bytes, data: bytes, revision: int) -> bool:
        """Store a rebuilt thumbnail and record its cache-busting revision."""
        if not self.put(media_id, key, data):
            return False
        with self._write_lock:
            try:
                writer = self._writing()
                with writer:
                    writer.execute(
                        "INSERT OR REPLACE INTO thumbnail_revisions (media_id, revision) VALUES (?, ?)",
                        (int(media_id), int(revision)),
                    )
            except sqlite3.Error:
                return False
        with self._read_lock:
            if self._revisions is None:
                self._revisions = {}
            self._revisions[int(media_id)] = int(revision)
        return True

    def get(self, media_id: int, key: bytes) -> bytes | None:
        """The item's thumbnail for this key; b"" if it has none; None if not held here."""
        tried: Held | None = None
        while True:
            found = self.lookup(media_id)
            if found is None or found.key != key or found == tried:
                return None
            if found.length == 0:
                return b""
            try:
                file = self._reading_file(found.generation)
                data = read_record(file.fd, found.offset, found.length, key)
            except FileNotFoundError:
                data = None
            except OSError:
                return None
            if data is not None:
                return data
            # Not there: unless the pack was laid out again since the lookup
            # (the row says another place now), the record is not held.
            tried = found

    def _reading(self) -> sqlite3.Connection | None:
        if self._reader is None:
            if not self.index_path.exists():
                return None  # nothing written yet: a read creates no file
            self._reader = self._connect()
        return self._reader

    def _reading_file(self, generation: int) -> PackFile:
        with self._read_lock:
            if self._read_file is None or self._read_file.generation != generation:
                self._read_file = PackFile(
                    pack_file(self.directory, generation), os.O_RDONLY, generation
                )
            return self._read_file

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
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if data and not self._room_for(len(data)):
                    return False
                fd = self._locked_for_append().fd
                try:
                    offset = os.fstat(fd).st_size if data else 0
                    if data:
                        record = pack_record(key, data)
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

    def put_many(self, items: list[tuple[int, bytes, bytes]]) -> bool:
        """Append several thumbnails (id, key, data) with one sync and one commit.

        ``put`` syncs each record before its row: right for one thumbnail
        built for a request, but moving thousands would wait for the disk
        thousands of times. Here the records go in one write and one sync,
        then their rows in one transaction, with the same guarantee: no row
        points at bytes that did not reach the disk. False when nothing was
        stored.
        """
        if not items:
            return True
        for _id, key, _data in items:
            if len(key) != 16:
                raise ValueError("a thumbnail key is 16 bytes")
        with self._write_lock:
            try:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                records = [pack_record(key, data) if data else b"" for _id, key, data in items]
                if not self._room_for(sum(len(record) for record in records)):
                    return False
                fd = self._locked_for_append().fd
                try:
                    start = os.fstat(fd).st_size
                    blob = b"".join(records)
                    if blob:
                        try:
                            if os.pwrite(fd, blob, start) != len(blob):
                                raise OSError("short write")
                            os.fdatasync(fd)
                        except OSError:
                            with contextlib.suppress(OSError):
                                os.ftruncate(fd, start)
                            raise
                    rows = []
                    offset = start
                    for (media_id, key, data), record in zip(items, records, strict=True):
                        rows.append((int(media_id), key, offset if data else 0, len(data)))
                        offset += len(record)
                    writer = self._writing()
                    with writer:
                        writer.executemany(
                            "INSERT OR REPLACE INTO thumbnails (media_id, key, offset, length)"
                            " VALUES (?, ?, ?, ?)",
                            rows,
                        )
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except (OSError, sqlite3.Error):
                return False
        return True

    def _room_for(self, size: int) -> bool:
        stats = os.statvfs(self.directory)
        return stats.f_bavail * stats.f_frsize - size >= self.min_free_bytes

    def _locked_for_append(self) -> PackFile:
        """The current file, locked against another process appending to it or replacing it."""
        while True:
            generation = self._generation()
            if self._append_file is None or self._append_file.generation != generation:
                self._append_file = PackFile(
                    pack_file(self.directory, generation), os.O_RDWR | os.O_CREAT, generation
                )
            file = self._append_file
            fcntl.flock(file.fd, fcntl.LOCK_EX)
            try:
                current = self._generation()
            except BaseException:
                fcntl.flock(file.fd, fcntl.LOCK_UN)
                raise
            if current == generation:
                return file
            # Laid out again while this waited for the lock: append to the new file.
            fcntl.flock(file.fd, fcntl.LOCK_UN)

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
            conn.executescript(_SCHEMA)
            conn.commit()
        return conn

    def close(self) -> None:
        with self._write_lock, self._read_lock:
            for conn in (self._reader, self._writer):
                if conn is not None:
                    conn.close()
            self._reader = self._writer = None
            self._read_file = self._append_file = None
            self._revisions = None

    def release_files(self) -> None:
        """Let go of the open files: a replaced one takes up space while it is open."""
        with self._write_lock, self._read_lock:
            self._read_file = self._append_file = None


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
