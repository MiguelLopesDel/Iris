"""Builds missing thumbnails in the background, newest photos first.

Thumbnails are a cache: backups leave them out and the server builds each
one the first time something asks for it. After a restore, or on a library
imported without them, that means every gallery page waits for the server
to decode originals. This worker builds the missing ones ahead of time, at
low priority and with a pause between images, so requests still come first.

Where thumbnails are kept is the caller's: it says whether an item needs
nothing (``has``) and builds one (``build``). An original that yields no
thumbnail (an SVG, a video with no usable frame) is remembered by ``build``,
so a restart does not read it again; the answer is tied to the item's key, so
a changed file gets another chance, and a request for the thumbnail still
tries.

Each item is handed over as an :class:`Original`, with what its key is made
of from the catalogue row (its content hash and size), so finding what is
missing stats no original.
"""
from __future__ import annotations

import itertools
import logging
import math
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from core.polite import PressureGate, make_current_thread_polite

logger = logging.getLogger("iris.thumbnails")


@dataclass(frozen=True)
class Library:
    """One account's catalogue as the warmer sees it."""

    label: str
    thumb_dir: Path
    # Objects with resolved_path and file_mtime, a catalogue, or StoredOriginals.
    records: Callable[[], Any]


@dataclass(frozen=True)
class Original:
    """One item to warm: where its file is and what its thumbnail key is made of."""

    path: str
    content_hash: str | None = None
    file_size: int | None = None
    media_id: int = 0


class StoredOriginals:
    """An account's originals read from its database, a page at a time.

    For an account whose catalogue is not loaded: loading it whole (its rows,
    vector maps and views) for a list of paths cost as much memory as the
    account being browsed. Each page is a short query on the date index, so no
    read transaction is held open while thumbnails are built.
    """

    def __init__(self, db_path: Path, resolve: Callable[..., str | None], page: int = 500):
        self.db_path = Path(db_path)
        self.resolve = resolve
        self.page = page

    def newest_first(self) -> Iterator[Original | None]:
        select = (
            "SELECT id, file_mtime, caminho, relative_path, storage_path, library_id,"
            " content_hash, file_size FROM media"
        )
        # A row-value bound walks the (file_mtime, id) index from where the last
        # page stopped; the same bound written with OR made SQLite sort the
        # whole table for every page (seconds each on a large library).
        dated = (
            f"{select} WHERE file_mtime IS NOT NULL AND (file_mtime, id) < (?, ?)"
            " ORDER BY file_mtime DESC, id DESC LIMIT ?"
        )
        undated = f"{select} WHERE file_mtime IS NULL AND id > ? ORDER BY id LIMIT ?"
        after: tuple[float, int] = (math.inf, 0)
        while rows := self._read(dated, (after[0], after[1], self.page)):
            yield from self._paths(rows)
            after = (rows[-1][1], rows[-1][0])
        last = 0
        while rows := self._read(undated, (last, self.page)):
            yield from self._paths(rows)
            last = rows[-1][0]

    def _read(self, sql: str, args: tuple) -> list[tuple]:
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def _paths(self, rows: list[tuple]) -> Iterator[Original | None]:
        for row in rows:
            _id, _mtime, caminho, relative_path, storage_path, library_id, content_hash, size = row
            path = self.resolve(
                caminho or "", relative_path,
                storage_path=storage_path, library_id=library_id,
            )
            yield Original(path, content_hash, size, int(_id)) if path else None


def _originals_newest_first(records: Any) -> Iterator[Original | None]:
    """Each record's original, newest first and undated last, one at a time.

    A catalogue is ordered from its columns and its paths are looked up
    without being kept: sorting the records themselves built every item's
    object (vectors included) and kept them all for the length of the sort,
    hundreds of megabytes for a large library.
    """
    if isinstance(records, StoredOriginals):
        yield from records.newest_first()
        return
    columns = getattr(records, "columns", None)
    if columns is not None and hasattr(columns, "file_mtime"):
        mtimes = np.asarray(columns.file_mtime, dtype=np.float64)
        paths = columns.resolved_path
        path_at = getattr(paths, "peek", paths.__getitem__)
        hashes = getattr(columns, "content_hash", None)
        sizes = getattr(columns, "file_size", None)
        ids = getattr(columns, "db_id", None)

        def original_at(position: int) -> Original | None:
            path = path_at(position)
            if not path:
                return None
            return Original(
                path,
                hashes[position] if hashes is not None else None,
                int(sizes[position]) if sizes is not None else None,
                int(ids[position]) if ids is not None else 0,
            )
    else:
        mtimes = np.array([_mtime(record) for record in records], dtype=np.float64)

        def original_at(position: int) -> Original | None:
            record = records[position]
            path = getattr(record, "resolved_path", None)
            if not path:
                return None
            return Original(
                path, getattr(record, "content_hash", None), getattr(record, "file_size", None),
                int(getattr(record, "db_id", 0) or 0),
            )

    newest_first = np.where(np.isnan(mtimes), np.inf, -mtimes)
    for position in np.argsort(newest_first, kind="stable"):
        yield original_at(int(position))


def _mtime(record: Any) -> float:
    mtime = getattr(record, "file_mtime", None)
    return math.nan if mtime is None else float(mtime)


def missing_thumbnails(
    records: Any, thumb_dir: Path, has: Callable[[Path, Original], bool]
) -> Iterator[Original]:
    """The items still to build, newest first, found as they are asked for.

    Lazy, so the list of what is missing is never held whole: a library
    without thumbnails would otherwise keep an entry per item. An item the
    catalogue holds twice is offered again only if it still needs a thumbnail
    when the second copy comes up.
    """
    for original in _originals_newest_first(records):
        if original is None:
            continue  # no file to read: the gallery shows it as missing anyway
        if has(thumb_dir, original):
            continue
        yield original


class ThumbnailWarmer:
    def __init__(
        self,
        libraries: Callable[[], Iterable[Library]],
        has: Callable[[Path, Original], bool],
        build: Callable[[Path, Original], bool],
        *,
        pause: float = 0.05,
        gate: PressureGate | None = None,
    ):
        """``has(thumb_dir, original)``: nothing to do for it; ``build(...)``: True if it got one."""
        self._gate = gate
        self._libraries = libraries
        self._has = has
        self._build = build
        self._pause = pause
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> int:
        """Build every missing thumbnail once; returns how many were built."""
        built = 0
        for library in self._libraries():
            if self._stop.is_set():
                break
            pending = missing_thumbnails(library.records(), library.thumb_dir, self._has)
            first = next(pending, None)
            if first is None:
                continue
            logger.info("thumbnail_warmup_started", extra={"event": "thumbnail_warmup_started"})
            done = 0
            for original in itertools.chain([first], pending):
                if self._stop.wait(self._pause):
                    break
                if self._gate is not None:
                    self._gate.wait_until_calm(self._stop)
                if self._has(library.thumb_dir, original):  # a request built it meanwhile
                    continue
                try:
                    if self._build(library.thumb_dir, original):
                        done += 1
                except Exception as exc:
                    # One unreadable original must not stop the others.
                    logger.warning("thumbnail warm-up failed for one item: %s", type(exc).__name__)
                    continue
            built += done
            logger.info(
                "thumbnail_warmup_finished",
                extra={"event": "thumbnail_warmup_finished", "item_count": done},
            )
        return built

    def start(self, startup_delay: float = 60.0) -> None:
        def run() -> None:
            # Below the request threads and everything else on the machine,
            # disk included: a gallery page, or someone's film, outranks it.
            make_current_thread_polite()
            if self._stop.wait(startup_delay):
                return
            try:
                self.run_once()
            except Exception:
                logger.exception("thumbnail warm-up stopped")

        self._thread = threading.Thread(target=run, name="iris-thumbnail-warmup", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
