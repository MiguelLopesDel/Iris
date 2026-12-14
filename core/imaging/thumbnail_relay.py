"""Lay a library's thumbnail pack out again: live items only, in gallery order.

The pack (core/imaging/thumbnail_pack.py) only grows. Records of deleted items and of
thumbnails built again stay in it, and what was built out of order (found by a
search, imported late with old dates) lies away from its neighbours of the
gallery. Laying it out again writes a new file, newest item first, without the
records nobody points at, and swaps to it.

**When.** The warm-up and a person browsing already write in gallery order, and
later imports add a run each: a page is then one or two seeks, and there is
nothing to win. So at most once per interval, and only if the catalogue or the
pack changed since, the pack's *index* (not the pack) is measured against the
gallery order. It is laid out again when a quarter of its bytes belong to
nobody, or when an average page needs :data:`SCATTERED_SEEKS` seeks. Both take
changes in proportion to the library, so the cost of a rewrite is spread over
them; a small import triggers neither.

**How.** A few hundred records at a time: read in the order they lie in the
old file, checked, appended to the new file in gallery order, synced, and only
then noted in ``thumbnails_next`` (pack.db) with how far it got. Nothing else
is kept, so stopping costs at most one batch and the next idle hour goes on
from there. Thumbnails stored meanwhile go to the old file and are copied in a
last, short round under the pack's lock.

**The swap** is one transaction of pack.db: the new rows replace the old ones
and the generation says which file they are about. It is on disk before the
old file is removed, so a crash at any point leaves the old pack or the new
one; what it leaves behind is removed by the next call.

The old file is unlinked, not sent to the system's trash. It is derived data,
as the vector sidecars and a shared item's thumbnail, removed the same way;
every live thumbnail is in the new file; and a trash that a server never
empties would pile up gigabytes and keep the thumbnails of deleted photos.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from core.imaging.thumbnail_pack import (
    HEADER,
    INDEX_FILE,
    MIN_FREE_BYTES,
    PackFile,
    pack_file,
    pack_record,
    read_record,
)

PAGE_ITEMS = 60  # a gallery page, as the clients ask for it
_BATCH = 8 * PAGE_ITEMS
# Records with less than this between them are read in one go: skipping it
# takes a disk less time than a seek.
_GAP_BYTES = 256 * 1024
SCATTERED_SEEKS = 8.0
DEAD_SHARE = 0.25
DEAD_BYTES = 64 * 1024 * 1024
# Free space asked for before starting, in copies of the live records.
_ROOM_COPIES = 2
# How often (in records read) the caller is asked whether to go on.
_ASK_EVERY = 64

_NEXT_SCHEMA = """
CREATE TABLE thumbnails_next (
    media_id INTEGER PRIMARY KEY,
    key BLOB NOT NULL,
    offset INTEGER NOT NULL,
    length INTEGER NOT NULL
)
"""

# Rows the new pack does not have, or has for another version of the item.
_NOT_COPIED = (
    "LEFT JOIN thumbnails_next n ON n.media_id = t.media_id"
    " WHERE (n.media_id IS NULL OR n.key <> t.key OR n.length <> t.length)"
)

Row = tuple[int, bytes, int, int]  # media_id, key, offset, length
Place = tuple[float | None, int]  # (file_mtime, id) of the last item copied
_START: Place = (math.inf, 0)


class _Stopped(Exception):
    """The caller wants its turn back; what was committed stays."""


class _GiveUp(Exception):
    """This cannot be finished now: the old pack stays, the new file goes."""


@dataclass(frozen=True)
class Outcome:
    relaid: bool
    reason: str = ""
    seconds: float = 0.0
    bytes_before: int = 0
    bytes_after: int = 0


@dataclass(frozen=True)
class Layout:
    """How good the pack's layout is, from its index."""

    total_bytes: int
    live_bytes: int
    seeks_per_page: float

    @property
    def dead_bytes(self) -> int:
        return max(0, self.total_bytes - self.live_bytes)

    @property
    def worth_a_relay(self) -> bool:
        wasteful = self.dead_bytes >= max(DEAD_BYTES, DEAD_SHARE * self.total_bytes)
        return self.total_bytes > 0 and (wasteful or self.seeks_per_page >= SCATTERED_SEEKS)


@dataclass
class _Progress:
    """Where an unfinished re-lay is, as kept in pack.db."""

    source: int  # the generation being copied
    written: int = 0  # bytes of the new file that count
    after: Place = _START


def relay(
    directory: Path,
    catalogue: Path,
    *,
    now: float | None = None,
    every_days: float = 7.0,
    proceed: Callable[[], bool] = lambda: True,
    min_free_bytes: int = MIN_FREE_BYTES,
) -> Outcome:
    """Lay out the pack of ``directory`` again when it is worth it; go on with an unfinished one.

    ``proceed`` is asked often and may wait; once it answers False the work
    stops, to be resumed by the next call. ``every_days`` 0: never, and what
    an unfinished one left is removed.
    """
    index = Path(directory) / INDEX_FILE
    if not index.is_file() or not Path(catalogue).is_file():
        return Outcome(False, "missing")
    pack: sqlite3.Connection | None = None
    media: sqlite3.Connection | None = None
    try:
        pack = sqlite3.connect(index, timeout=30, isolation_level=None)
        pack.execute("PRAGMA journal_mode=WAL")
        # The swap must be on disk before the old file goes.
        pack.execute("PRAGMA synchronous=FULL")
        pack.execute("CREATE TABLE IF NOT EXISTS pack_state (name TEXT PRIMARY KEY, value)")
        media = sqlite3.connect(
            f"{Path(catalogue).resolve().as_uri()}?mode=ro", uri=True, isolation_level=None
        )
        return _Relay(Path(directory), pack, media, proceed, min_free_bytes).run(
            time.time() if now is None else now, every_days
        )
    except _Stopped:
        return Outcome(False, "stopped")
    except (OSError, sqlite3.Error) as exc:
        return Outcome(False, f"failed: {exc}")
    finally:
        for conn in (pack, media):
            if conn is not None:
                conn.close()


class _Relay:
    def __init__(
        self,
        directory: Path,
        pack: sqlite3.Connection,
        media: sqlite3.Connection,
        proceed: Callable[[], bool],
        min_free_bytes: int,
    ):
        self.directory = directory
        self.pack = pack
        self.media = media
        self.proceed = proceed
        self.min_free_bytes = min_free_bytes

    def run(self, now: float, every_days: float) -> Outcome:
        self._tidy()
        progress = self._progress()
        if every_days <= 0:
            if progress is not None:
                self._abandon(progress)
            return Outcome(False, "not due")
        if progress is None:
            layout = self._measured_if_due(now, every_days)
            if layout is None:
                return Outcome(False, "not due")
            if not layout.worth_a_relay:
                return Outcome(False, "in good shape")
            if self._free_bytes() < _ROOM_COPIES * layout.live_bytes + self.min_free_bytes:
                return Outcome(False, "no room")
            progress = self._begin()
        started = time.monotonic()
        generation = progress.source
        source = PackFile(pack_file(self.directory, generation), os.O_RDONLY, generation)
        target = PackFile(
            pack_file(self.directory, generation + 1), os.O_RDWR | os.O_CREAT, generation + 1
        )
        try:
            fcntl.flock(target.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self._progress() != progress:
                raise BlockingIOError
            before = os.fstat(source.fd).st_size
            settled = self._copy_all(progress, source, target)
            after = self._swap(progress, source, target, settled)
        except BlockingIOError:
            return Outcome(False, "busy: another process is at it")
        except _GiveUp as exc:
            self._abandon(progress)
            return Outcome(False, str(exc))
        finally:
            target.close()
            source.close()
        pack_file(self.directory, generation).unlink(missing_ok=True)
        return Outcome(True, "", time.monotonic() - started, before, after)

    # -- when --------------------------------------------------------------

    def _measured_if_due(self, now: float, every_days: float) -> Layout | None:
        """The layout, when the interval passed and something changed since it was last looked at."""
        state = dict(self.pack.execute("SELECT name, value FROM pack_state"))
        size = self._pack_size()
        seen = f"{self._catalogue_seq()}:{size}"
        if "checked_at" in state and (
            now - float(state["checked_at"]) < every_days * 86400 or state.get("checked") == seen
        ):
            return None
        layout = self.measure(size)
        # A bad layout that is not seen to (no room, a crash) is looked at again.
        self._remember(checked_at=now, checked="" if layout.worth_a_relay else seen)
        return layout

    def measure(self, total_bytes: int | None = None) -> Layout:
        """Live bytes and seeks per gallery page, from the two indexes; the pack is not read."""
        live = pages = seeks = 0
        for _, ids in self._gallery(_START):
            self._ask()
            held = self._rows(ids)
            for start in range(0, len(ids), PAGE_ITEMS):
                spans = sorted(
                    (held[i][2], held[i][2] + HEADER.size + held[i][3])
                    for i in ids[start : start + PAGE_ITEMS]
                    if i in held and held[i][3]
                )
                if not spans:
                    continue
                pages += 1
                seeks += 1
                live += sum(end - offset for offset, end in spans)
                seeks += sum(
                    after[0] - before[1] > _GAP_BYTES
                    for before, after in zip(spans, spans[1:], strict=False)
                )
        trashed = self._trashed().tolist()
        for start in range(0, len(trashed), _BATCH):
            for row in self._rows(trashed[start : start + _BATCH]).values():
                live += HEADER.size + row[3] if row[3] else 0
        size = self._pack_size() if total_bytes is None else total_bytes
        return Layout(size, live, seeks / pages if pages else 0.0)

    # -- copying -----------------------------------------------------------

    def _begin(self) -> _Progress:
        progress = _Progress(self._generation())
        with self._transaction():
            self.pack.execute("DROP TABLE IF EXISTS thumbnails_next")
            self.pack.execute(_NEXT_SCHEMA)
            self._save(progress)
        return progress

    def _copy_all(self, progress: _Progress, source: PackFile, target: PackFile) -> int:
        """Everything there is now; returns the size of the old file that covers."""
        if os.fstat(target.fd).st_size < progress.written:
            raise _GiveUp("the unfinished file is incomplete")
        _sync_folder(self.directory)
        for after, ids in self._gallery(progress.after):
            held = self._rows(ids)
            progress.after = after
            self._copy([held[i] for i in ids if i in held], progress, source, target)
        # What the walk did not meet: items in the trash (last, rarely looked
        # at) and thumbnails stored while it went on. Under the lock, the size
        # has no record in it whose row is still to be committed.
        fcntl.flock(source.fd, fcntl.LOCK_EX)
        settled = os.fstat(source.fd).st_size
        fcntl.flock(source.fd, fcntl.LOCK_UN)
        live = self._live()
        last = -1
        while rows := self.pack.execute(
            f"SELECT t.media_id, t.key, t.offset, t.length FROM thumbnails t {_NOT_COPIED}"
            " AND t.media_id > ? ORDER BY t.media_id LIMIT ?",
            (last, _BATCH),
        ).fetchall():
            last = rows[-1][0]
            alive = np.isin([row[0] for row in rows], live)
            self._copy([row for row, kept in zip(rows, alive, strict=True) if kept], progress, source, target)
        self._blank_deleted(live, target)
        return settled

    def _copy(
        self, rows: list[Row], progress: _Progress, source: PackFile, target: PackFile, *, ask: bool = True
    ) -> None:
        """Append these records to the new file in this order, then note them in pack.db.

        They are read in the order they lie in the old file, which on a hard
        disk costs a fraction of jumping back and forth. A record that is not
        what its row says could not be served either: it is left behind and
        the thumbnail is built again when somebody asks for it.
        """
        data: dict[int, bytes] = {}
        for read, (media_id, key, offset, length) in enumerate(sorted(rows, key=lambda row: row[2])):
            if ask and read % _ASK_EVERY == 0:
                self._ask()
            jpeg = read_record(source.fd, offset, length, key) if length else b""
            if jpeg is not None:
                data[media_id] = jpeg
        block = bytearray()
        placed: list[Row] = []
        for media_id, key, _offset, _length in rows:
            jpeg = data.pop(media_id, None)
            if jpeg is None:
                continue
            placed.append((media_id, key, progress.written + len(block) if jpeg else 0, len(jpeg)))
            if jpeg:
                block += pack_record(key, jpeg)
        if block:
            if self._free_bytes() - len(block) < self.min_free_bytes:
                raise _GiveUp("no room")
            try:
                _write(target.fd, block, progress.written)
                os.fdatasync(target.fd)
            except OSError as exc:  # the disk filled up, a quota: do not sit on the space
                raise _GiveUp(f"could not write: {exc}") from exc
        written = progress.written + len(block)
        with self._transaction():
            self.pack.executemany(
                "INSERT OR REPLACE INTO thumbnails_next (media_id, key, offset, length)"
                " VALUES (?, ?, ?, ?)",
                placed,
            )
            progress.written = written
            self._save(progress)

    def _blank_deleted(self, live: np.ndarray, target: PackFile) -> None:
        """Wipe the records of items deleted after they were copied (the copy may take days)."""
        copied = self._ids(self.pack, "SELECT media_id FROM thumbnails_next")
        gone = copied[~np.isin(copied, live)].tolist()
        for start in range(0, len(gone), _BATCH):
            rows = self._rows(gone[start : start + _BATCH], "thumbnails_next")
            for _, _key, offset, length in rows.values():
                if length:
                    _write(target.fd, bytes(HEADER.size + length), offset)
            with self._transaction():
                self.pack.executemany(
                    "DELETE FROM thumbnails_next WHERE media_id = ?", [(media_id,) for media_id in rows]
                )

    def _swap(self, progress: _Progress, source: PackFile, target: PackFile, settled: int) -> int:
        """Copy what was stored since, and make the new file the pack; returns its size.

        Under the lock every append takes (reads go on): nothing is stored in
        the old file from here on. Whoever waits for the lock finds another
        generation afterwards and appends to the new file.
        """
        fcntl.flock(source.fd, fcntl.LOCK_EX)
        rows = self.pack.execute(
            f"SELECT t.media_id, t.key, t.offset, t.length FROM thumbnails t {_NOT_COPIED}"
            " AND (t.offset >= ? OR t.length = 0)",
            (settled,),
        ).fetchall()
        for start in range(0, len(rows), _BATCH):
            batch = rows[start : start + _BATCH]
            alive = self._alive([row[0] for row in batch])
            self._copy([row for row in batch if row[0] in alive], progress, source, target, ask=False)
        os.ftruncate(target.fd, progress.written)
        os.fsync(target.fd)
        with self._transaction():
            self.pack.execute("DROP TABLE thumbnails")
            self.pack.execute("ALTER TABLE thumbnails_next RENAME TO thumbnails")
            self.pack.execute("DELETE FROM pack_state WHERE name = 'relay'")
            self.pack.execute(f"PRAGMA user_version = {target.generation:d}")
        return progress.written

    # -- what is kept in pack.db -------------------------------------------

    def _generation(self) -> int:
        return int(self.pack.execute("PRAGMA user_version").fetchone()[0])

    def _progress(self) -> _Progress | None:
        row = self.pack.execute("SELECT value FROM pack_state WHERE name = 'relay'").fetchone()
        if row is None:
            return None
        source, written, mtime, media_id = json.loads(row[0])
        return _Progress(source, written, (mtime, media_id)) if source == self._generation() else None

    def _save(self, progress: _Progress) -> None:
        self._remember(relay=json.dumps([progress.source, progress.written, *progress.after]))

    def _remember(self, **values: object) -> None:
        self.pack.executemany("INSERT OR REPLACE INTO pack_state VALUES (?, ?)", values.items())

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self.pack.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.pack.execute("COMMIT")
        except BaseException:
            self.pack.execute("ROLLBACK")
            raise

    def _abandon(self, progress: _Progress) -> None:
        with self._transaction():
            self.pack.execute("DROP TABLE IF EXISTS thumbnails_next")
            self.pack.execute("DELETE FROM pack_state WHERE name = 'relay'")
        pack_file(self.directory, progress.source + 1).unlink(missing_ok=True)

    def _tidy(self) -> None:
        """Remove what a crash left: the file swapped out, or a new one nothing refers to.

        By name, as the folder may hold a file per thumbnail from before the
        pack. ``pack.bin`` too: an older Iris, run again on this folder,
        creates it.
        """
        current = self._generation()
        leftover = {0, current - 1}
        if self._progress() is None:
            leftover.add(current + 1)
        for generation in leftover - {current, -1}:
            pack_file(self.directory, generation).unlink(missing_ok=True)

    def _rows(self, ids: Sequence[int], table: str = "thumbnails") -> dict[int, Row]:
        marks = ",".join("?" * len(ids))
        return {
            row[0]: row
            for row in self.pack.execute(
                f"SELECT media_id, key, offset, length FROM {table} WHERE media_id IN ({marks})", ids
            )
        }

    # -- what is asked of the catalogue ------------------------------------

    def _gallery(self, after: Place) -> Iterator[tuple[Place, list[int]]]:
        """Ids in the gallery's order, newest first, a batch at a time from after ``after``.

        Each batch is a short query on the date index: no read transaction is
        held open over the catalogue while the pack is copied.
        """
        mtime, last = after
        while mtime is not None:
            rows = self.media.execute(
                "SELECT file_mtime, id FROM media WHERE file_mtime IS NOT NULL"
                " AND (file_mtime, id) < (?, ?) ORDER BY file_mtime DESC, id DESC LIMIT ?",
                (mtime, last, _BATCH),
            ).fetchall()
            if not rows:
                mtime, last = None, 0
                break
            mtime, last = rows[-1]
            yield (mtime, last), [row[1] for row in rows]
        while rows := self.media.execute(
            "SELECT id FROM media WHERE file_mtime IS NULL AND id > ? ORDER BY id LIMIT ?", (last, _BATCH)
        ).fetchall():
            last = rows[-1][0]
            yield (None, last), [row[0] for row in rows]

    def _catalogue_seq(self) -> int:
        row = self.media.execute("SELECT value FROM catalog_state WHERE key = 'seq'").fetchone()
        return int(row[0]) if row else 0

    def _has_trash(self) -> bool:
        return self.media.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'library_trash'"
        ).fetchone() is not None

    def _live(self) -> np.ndarray:
        """Ids of every item, those in the trash included: restoring one must find its thumbnail."""
        self.media.execute("BEGIN")  # an item moves between the two in one transaction
        try:
            ids = self._ids(self.media, "SELECT id FROM media")
            return np.concatenate([ids, self._trashed()])
        finally:
            self.media.execute("COMMIT")

    def _trashed(self) -> np.ndarray:
        query = "SELECT meme_id FROM library_trash" if self._has_trash() else "SELECT 0 WHERE 0"
        return self._ids(self.media, query)

    def _alive(self, ids: Sequence[int]) -> set[int]:
        wanted = f"IN ({','.join(str(int(i)) for i in ids)})"
        query = f"SELECT id FROM media WHERE id {wanted}"
        if self._has_trash():
            query += f" UNION SELECT meme_id FROM library_trash WHERE meme_id {wanted}"
        return {row[0] for row in self.media.execute(query)}

    @staticmethod
    def _ids(conn: sqlite3.Connection, query: str) -> np.ndarray:
        return np.fromiter((row[0] for row in conn.execute(query)), dtype=np.int64)

    # -- the rest ----------------------------------------------------------

    def _ask(self) -> None:
        if not self.proceed():
            raise _Stopped

    def _pack_size(self) -> int:
        try:
            return pack_file(self.directory, self._generation()).stat().st_size
        except FileNotFoundError:
            return 0

    def _free_bytes(self) -> int:
        stats = os.statvfs(self.directory)
        return stats.f_bavail * stats.f_frsize


def _write(fd: int, data: bytes | bytearray, offset: int) -> None:
    view = memoryview(data)
    while view:
        written = os.pwrite(fd, view, offset)
        view = view[written:]
        offset += written


def _sync_folder(folder: Path) -> None:
    """Make a new file's name survive a power cut (the rows will point at it)."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
