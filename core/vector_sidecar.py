"""Embeddings as a file the kernel owns, not as memory the process owns.

A catalogue's embeddings are the largest thing the server holds: measured at 6.3
KB per item across the two modalities, which is 3.4 GB at the size an 8 GB
machine already struggles with and 300 GB at the size this project aims for.
They are also the easiest thing to stop holding. Contiguous, fixed width,
immutable between indexing runs, addressed by position -- exactly the shape
``mmap`` exists to serve.

The change is about ownership rather than about size. Read through SQLite into
a numpy array, the bytes live in the process and stay there. Read through a
memory map, the same bytes live in the page cache: the kernel keeps what is
being used, drops what is not under pressure, and shares them between processes
reading the same catalogue. A search that touches a thousand candidates pays
for a thousand candidates instead of for the catalogue.

**Random access needs saying so.** Measured cold, pulling 2,000 scattered rows
from a 614 MB map read 146 MB of pages -- twenty-four times what was asked for,
because the kernel reads ahead assuming a sequential scan. ``MADV_RANDOM`` turns
that off: the same access read 12 MB and ran in half the time. Without it the
map is worse than the array it replaces.

**A change costs what it changed.** The files follow the catalogue through its
change numbers (core/catalog_changes): an item that changed is written over in
place, a new one is appended into room kept at the end, a deleted one is
flagged dead. The whole file is written again only when that room runs out
(each time grown by half, so rarely), when dead rows reach a quarter of it, or
when the catalogue cannot say what changed (a restored backup, a reader too
far behind).

The sidecar is derived data and is rebuilt whenever it disagrees with the
catalogue, so a stale file degrades to a slower load rather than to wrong
vectors.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import mmap
import os
import sqlite3
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

import core.catalog_changes as catalog_changes

logger = logging.getLogger(__name__)

COLUMNS = ("embedding", "desc_embedding")

# Layout, every region sized for ``capacity`` rows so that appending never
# moves anything: header | vectors (capacity x width float32) | norms
# (capacity float32) | ids (capacity int64) | flags (capacity uint8, 1 where
# the row holds a vector of the file's width). Rows past ``count`` are a hole
# in the file and take no disk.
# Version 3 was packed to ``count`` rows, so it could only be written whole;
# it also kept no norms, which every load then computed by reading every vector.
_MAGIC = b"IRISVEC4"
_HEADER_DTYPE = np.dtype([
    ("magic", "S8"), ("count", "<i8"), ("capacity", "<i8"), ("width", "<i8"),
    ("seq", "<i8"), ("token", "<i8"), ("dead", "<i8"), ("sorted", "<i8"),
])
_VECTOR_DTYPE = np.dtype("<f4")
_ID_DTYPE = np.dtype("<i8")
_FLAG_DTYPE = np.dtype("u1")
# The name the sidecars' mark has in the catalogue (core/catalog_changes.set_mark).
_MARK = "vector_sidecars"
_MIN_CAPACITY = 1024
# Room kept for growth when the files are written whole: half again what the
# catalogue holds, so a growing library rewrites them a logarithmic number of times.
_GROWTH = 1.5
# Past this share of dead rows, or of rows changed at once, writing the files
# whole reads less than following the changes one by one.
_DEAD_SHARE = 0.25
_CHANGE_SHARE = 0.25

_MADV_RANDOM = 1


def _advise_random(array: np.ndarray) -> None:
    """Tell the kernel not to read ahead. Silently skipped where unsupported.

    madvise takes a page-aligned address, and the vectors start just after the
    file's header: given the array's own address it failed (EINVAL) and the
    advice was never applied, so every scattered row read pulled megabytes
    of read-ahead with it (measured: 4-5 GB read from disk for one search
    that needed 150 MB).
    """
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        start = array.ctypes.data - array.ctypes.data % mmap.PAGESIZE
        libc.madvise(
            ctypes.c_void_p(start),
            ctypes.c_size_t(array.nbytes + (array.ctypes.data - start)),
            ctypes.c_int(_MADV_RANDOM),
        )
    except Exception:
        pass



def sidecar_path(db_path: Path, column: str) -> Path:
    return db_path.with_name(f"{db_path.stem}.{column}.vec")


def _lock_path(db_path: Path) -> Path:
    return db_path.with_name(f"{db_path.stem}.vec.lock")


@dataclass(frozen=True)
class _Layout:
    capacity: int
    width: int

    @property
    def vectors(self) -> int:
        return _HEADER_DTYPE.itemsize

    @property
    def norms(self) -> int:
        return self.vectors + self.capacity * self.width * _VECTOR_DTYPE.itemsize

    @property
    def ids(self) -> int:
        return self.norms + self.capacity * _VECTOR_DTYPE.itemsize

    @property
    def flags(self) -> int:
        return self.ids + self.capacity * _ID_DTYPE.itemsize

    @property
    def size(self) -> int:
        return self.flags + self.capacity * _FLAG_DTYPE.itemsize


@contextlib.contextmanager
def _locked(db_path: Path, *, exclusive: bool) -> Iterator[None]:
    """Writers exclude each other and readers; readers share.

    A reader taking the two headers while a writer is between them would see
    files of different versions and fall back to reading every vector. Where
    there is no flock (Windows) the files are only written by the one server.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - not on POSIX
        yield
        return
    try:
        handle = _lock_path(db_path).open("a+b")
    except OSError:
        # A folder this process cannot write to: it cannot write the files
        # either, and reading them needs no one else's permission.
        yield
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def _read_header(path: Path) -> np.void | None:
    """The file's header when the file is one this version wrote and is whole."""
    if not path.is_file():
        return None
    try:
        header = np.fromfile(path, dtype=_HEADER_DTYPE, count=1)
        size = path.stat().st_size
    except (OSError, ValueError):
        return None
    if not len(header) or bytes(header[0]["magic"]) != _MAGIC:
        return None
    stored = header[0]
    count, capacity, width = int(stored["count"]), int(stored["capacity"]), int(stored["width"])
    if not (0 <= count <= capacity and width > 0):
        return None
    return stored if size == _Layout(capacity, width).size else None


def _headers(db_path: Path) -> dict[str, np.void] | None:
    """Both files' headers when they describe the same rows at the same moment."""
    headers = {column: _read_header(sidecar_path(db_path, column)) for column in COLUMNS}
    first = headers[COLUMNS[0]]
    if first is None:
        return None
    for other in headers.values():
        if other is None or any(
            int(other[key]) != int(first[key]) for key in ("count", "capacity", "seq", "token")
        ):
            return None
    return headers  # type: ignore[return-value]


def dominant_width(conn: sqlite3.Connection, column: str) -> int:
    """The vector width most rows of a column have, or 0 when none has one.

    One malformed or foreign row (a different model, a truncated write) must
    not decide the width: taken from the first row, it made every other
    vector "the wrong size" and switched off search for the whole library.
    """
    row = conn.execute(
        f"SELECT LENGTH({column}) AS size FROM media_vectors "  # noqa: S608
        f"WHERE {column} IS NOT NULL AND LENGTH({column}) > 0 "
        f"AND LENGTH({column}) % {np.dtype(np.float32).itemsize} = 0 "
        "GROUP BY size ORDER BY COUNT(*) DESC, size DESC LIMIT 1"
    ).fetchone()
    return int(row[0]) // np.dtype(np.float32).itemsize if row else 0


@dataclass(frozen=True)
class CatalogueProfile:
    records: int
    embedded: int
    described: int
    image_width: int
    desc_width: int


def catalogue_profile(conn: sqlite3.Connection) -> CatalogueProfile:
    """Counts and dominant widths of both embedding columns, in one pass.

    Each of these used to be its own query, and each one is a scan of the
    whole table: on a spinning disk with a cold cache the counts and widths
    took three times as long as reading the catalogue itself. LENGTH() of a
    blob is answered from the record header, so the pass reads no vector.
    """
    itemsize = np.dtype(np.float32).itemsize
    records = embedded = described = 0
    image_sizes: dict[int, int] = {}
    desc_sizes: dict[int, int] = {}
    # Counted here rather than with GROUP BY: SQLite sorts every row into a
    # temporary tree to group them, which took seven times as long as handing
    # the two lengths over and counting the handful of distinct pairs.
    records = int(conn.execute("SELECT COUNT(*) FROM memes").fetchone()[0])
    pairs = Counter(conn.execute(
        "SELECT LENGTH(v.embedding), LENGTH(v.desc_embedding)"
        " FROM media_vectors v JOIN memes m ON m.id = v.media_id"
    ))
    for (image_size, desc_size), count in pairs.items():
        if image_size is not None:
            embedded += count
            image_sizes[image_size] = image_sizes.get(image_size, 0) + count
        if desc_size is not None:
            described += count
            desc_sizes[desc_size] = desc_sizes.get(desc_size, 0) + count
    return CatalogueProfile(
        records=records,
        embedded=embedded,
        described=described,
        image_width=_dominant(image_sizes, itemsize),
        desc_width=_dominant(desc_sizes, itemsize),
    )


def _dominant(sizes: dict[int, int], itemsize: int) -> int:
    """Same rule as dominant_width: most rows, ties to the larger size."""
    valid = [(count, size) for size, count in sizes.items() if size > 0 and size % itemsize == 0]
    return max(valid)[1] // itemsize if valid else 0


def as_vector(blob: bytes | None, width: int) -> np.ndarray | None:
    """A stored embedding as float32, or None when absent or not ``width`` wide."""
    if not blob or len(blob) != width * np.dtype(np.float32).itemsize:
        return None
    return np.frombuffer(blob, dtype=np.float32)


@dataclass(frozen=True)
class MappedColumn:
    """One sidecar: its vectors mapped, its norms and flags read."""

    vectors: np.ndarray  # (count, width), a read-only memory map
    norms: np.ndarray  # (count,) float32, 0 where the row holds no vector
    valid: np.ndarray  # (count,) bool
    width: int


@dataclass(frozen=True)
class MappedSet:
    """Both sidecars as of one change number of the catalogue."""

    seq: int
    ids: np.ndarray  # (count,) int64: the catalogue id of each row
    columns: dict[str, MappedColumn]
    # Which file this is: an update writes into the same file, a rewrite makes
    # a new one, after which every row may have moved.
    identity: tuple[int, ...]
    _order: np.ndarray | None = field(default=None, repr=False)

    def __len__(self) -> int:
        return len(self.ids)

    def rows_of(self, ids: np.ndarray) -> np.ndarray:
        """The row of each id, or -1 where the files have none."""
        ids = np.asarray(ids, dtype=np.int64)
        if not len(self.ids) or not len(ids):
            return np.full(len(ids), -1, dtype=np.int64)
        keys = self.ids if self._order is None else self.ids[self._order]
        found = np.minimum(np.searchsorted(keys, ids), len(keys) - 1)
        rows = found if self._order is None else self._order[found]
        return np.where(keys[found] == ids, rows, -1).astype(np.int64)


def open_set(conn: sqlite3.Connection, db_path: Path) -> MappedSet | None:
    """Both sidecars, mapped, when they hold this catalogue; None otherwise.

    "Hold" means the catalogue carries their mark: the files are what it was
    at their change number, and what changed since can be told. They may be
    behind; the caller reads the items changed since ``seq`` itself.
    """
    with _locked(db_path, exclusive=False):
        headers = _headers(db_path)
        if headers is None:
            return None
        first = headers[COLUMNS[0]]
        seq, token = int(first["seq"]), int(first["token"])
        if not catalog_changes.has_mark(conn, _MARK, seq, token):
            return None
        count, capacity = int(first["count"]), int(first["capacity"])
        columns: dict[str, MappedColumn] = {}
        ids = None
        identity: list[int] = []
        for column, header in headers.items():
            path = sidecar_path(db_path, column)
            layout = _Layout(capacity, int(header["width"]))
            if count:
                vectors = np.memmap(
                    path, dtype=_VECTOR_DTYPE, mode="r", offset=layout.vectors,
                    shape=(count, layout.width),
                )
                _advise_random(vectors)
            else:
                vectors = np.zeros((0, layout.width), dtype=_VECTOR_DTYPE)
            # Mapped too: opening the files costs the same whatever their size.
            # A later update writes into these in place, only on rows whose items
            # changed, which the reader then reads again anyway.
            norms = _region(path, layout.norms, count, _VECTOR_DTYPE)
            valid = _region(path, layout.flags, count, _FLAG_DTYPE).view(bool)
            if ids is None:
                ids = _region(path, layout.ids, count, _ID_DTYPE)
            columns[column] = MappedColumn(vectors, norms, valid, layout.width)
            stat = path.stat()
            identity += [stat.st_dev, stat.st_ino]
    assert ids is not None
    order = None if bool(first["sorted"]) else np.argsort(ids, kind="stable")
    return MappedSet(seq, ids, columns, tuple(identity), order)


def _region(path: Path, offset: int, count: int, dtype: np.dtype) -> np.ndarray:
    if not count:
        return np.zeros(0, dtype=dtype)
    return np.memmap(path, dtype=dtype, mode="r", offset=offset, shape=(count,))


def build(conn: sqlite3.Connection, db_path: Path) -> bool:
    """Write both sidecars whole from the catalogue, streaming. False when it cannot.

    Streamed on purpose: collecting the rows first would need the whole column
    in memory, which is the cost this exists to remove. Read inside one
    transaction, so the change number written is the one of the rows read.
    """
    opened = not conn.in_transaction
    if opened:
        conn.execute("BEGIN")
    paths = {column: sidecar_path(db_path, column) for column in COLUMNS}
    temporary = {column: path.with_suffix(".vec.tmp") for column, path in paths.items()}
    try:
        seq = catalog_changes.current(conn)
        if seq is None:
            return False
        widths = {column: dominant_width(conn, column) or 1 for column in COLUMNS}
        records = int(conn.execute("SELECT COUNT(*) FROM memes").fetchone()[0])
        capacity = max(_MIN_CAPACITY, int(records * _GROWTH))
        layouts = {column: _Layout(capacity, widths[column]) for column in COLUMNS}
        ids: list[int] = []
        norms: dict[str, list[float]] = {column: [] for column in COLUMNS}
        flags: dict[str, bytearray] = {column: bytearray() for column in COLUMNS}
        handles = {column: temporary[column].open("wb") for column in COLUMNS}
        try:
            for column, handle in handles.items():
                handle.truncate(layouts[column].size)
                handle.seek(layouts[column].vectors)
            for row_id, *blobs in conn.execute(
                "SELECT v.media_id, v.embedding, v.desc_embedding FROM media_vectors v"
                " JOIN memes m ON m.id = v.media_id"
                " WHERE v.embedding IS NOT NULL OR v.desc_embedding IS NOT NULL"
                " ORDER BY v.media_id"
            ):
                ids.append(int(row_id))
                for column, blob in zip(COLUMNS, blobs, strict=True):
                    vector = as_vector(blob, widths[column])
                    flags[column].append(vector is not None)
                    if vector is None:
                        # Absent, malformed or from another model: a zero row keeps
                        # every sidecar the same length and order, so one row is
                        # one item across all of them.
                        vector = np.zeros(widths[column], dtype=_VECTOR_DTYPE)
                    # Positive everywhere, so readers divide without a floored copy.
                    norms[column].append(float(np.linalg.norm(vector)) or 1.0)
                    handles[column].write(vector.tobytes())
            for column, handle in handles.items():
                layout = layouts[column]
                handle.seek(layout.norms)
                handle.write(np.asarray(norms[column], dtype=_VECTOR_DTYPE).tobytes())
                handle.seek(layout.ids)
                handle.write(np.asarray(ids, dtype=_ID_DTYPE).tobytes())
                handle.seek(layout.flags)
                handle.write(bytes(flags[column]))
        finally:
            for handle in handles.values():
                handle.close()
    except BaseException:
        for path in temporary.values():
            path.unlink(missing_ok=True)
        raise
    finally:
        if opened and conn.in_transaction:
            conn.execute("COMMIT")
    # The mark first: files left without it by a crash are simply rebuilt.
    token = catalog_changes.set_mark(conn, _MARK, seq)
    for column, path in temporary.items():
        _write_header(path, count=len(ids), layout=layouts[column], seq=seq, token=token, dead=0, ordered=True)
    for column, path in temporary.items():
        # Renamed at the end so a reader never sees a half-written file.
        path.replace(paths[column])
    return True


def _write_header(
    path: Path, *, count: int, layout: _Layout, seq: int, token: int, dead: int, ordered: bool
) -> None:
    header = np.zeros(1, dtype=_HEADER_DTYPE)
    header[0] = (_MAGIC, count, layout.capacity, layout.width, seq, token, dead, int(ordered))
    with path.open("r+b") as handle:
        handle.write(header.tobytes())


def refresh(db_path: Path, conn: sqlite3.Connection | None = None) -> bool:
    """Bring both sidecars up to date with the catalogue. True when they hold it.

    Follows the changes when it can, writing only the rows that changed, and
    writes the files whole otherwise. A failure (a folder this process may
    not write to, a full disk) leaves the readers to read what the files lack
    from the catalogue.
    """
    db_path = Path(db_path)
    if not db_path.exists():
        return False
    own = conn is None
    connection = sqlite3.connect(db_path) if own else conn
    assert connection is not None
    try:
        with _locked(db_path, exclusive=True):
            return _follow(connection, db_path) or build(connection, db_path)
    except (OSError, sqlite3.Error):
        logger.warning("could not bring the vector sidecars up to date", exc_info=True)
        return False
    finally:
        if own:
            connection.close()


def _follow(conn: sqlite3.Connection, db_path: Path) -> bool:
    """Apply the catalogue's changes since the files' change number to them, in place.

    False when that is not possible or not worth it, for the caller to write
    them whole.
    """
    headers = _headers(db_path)
    if headers is None:
        return False
    first = headers[COLUMNS[0]]
    seq, token = int(first["seq"]), int(first["token"])
    count, capacity, dead = int(first["count"]), int(first["capacity"]), int(first["dead"])
    if not catalog_changes.has_mark(conn, _MARK, seq, token):
        return False
    changes = catalog_changes.since(conn, seq, limit=max(4096, int(count * _CHANGE_SHARE)))
    if changes is None:
        return False
    if changes.seq == seq:
        return True
    layouts = {column: _Layout(capacity, int(headers[column]["width"])) for column in COLUMNS}
    # What each changed item holds now. Read after the changes: a later change
    # is written too, and read again next time, which is harmless.
    blobs: dict[int, tuple[bytes | None, bytes | None]] = {}
    for start in range(0, len(changes.changed), 500):
        chunk = changes.changed[start : start + 500]
        marks = ",".join("?" * len(chunk))
        for row_id, image, desc in conn.execute(
            f"SELECT media_id, embedding, desc_embedding FROM media_vectors WHERE media_id IN ({marks})",  # noqa: S608
            chunk,
        ):
            blobs[int(row_id)] = (image, desc)
    for position, column in enumerate(COLUMNS):
        if layouts[column].width == 1 and any(
            blob[position] for blob in blobs.values()
        ):
            # Written when the column had no vector at all, so its width is a
            # placeholder: the first real vector decides it.
            return False

    paths = {column: sidecar_path(db_path, column) for column in COLUMNS}
    known_ids = np.fromfile(paths[COLUMNS[0]], dtype=_ID_DTYPE, count=count, offset=layouts[COLUMNS[0]].ids)
    current = MappedSet(seq, known_ids, {}, (), None if bool(first["sorted"]) else np.argsort(known_ids))
    touched = np.asarray(changes.changed + changes.removed, dtype=np.int64)
    rows = current.rows_of(touched)
    new_ids = [int(i) for i, row in zip(changes.changed, rows[: len(changes.changed)], strict=True)
               if row < 0 and any(blobs.get(int(i), (None, None)))]
    if count + len(new_ids) > capacity:
        return False  # out of room: written whole, with room again
    write_rows = np.concatenate([
        rows[rows >= 0], np.arange(count, count + len(new_ids), dtype=np.int64)
    ])
    write_ids = np.concatenate([touched[rows >= 0], np.asarray(new_ids, dtype=np.int64)])
    if not len(write_rows):
        token = catalog_changes.set_mark(conn, _MARK, changes.seq)
        for column in COLUMNS:
            _write_header(paths[column], count=count, layout=layouts[column], seq=changes.seq,
                          token=token, dead=dead, ordered=bool(first["sorted"]))
        return True

    alive_before = np.zeros(len(write_rows), dtype=bool)
    alive_after = np.zeros(len(write_rows), dtype=bool)
    existing = write_rows < count
    staged: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for position, column in enumerate(COLUMNS):
        width = layouts[column].width
        vectors = np.zeros((len(write_rows), width), dtype=_VECTOR_DTYPE)
        valid = np.zeros(len(write_rows), dtype=bool)
        for index, row_id in enumerate(write_ids.tolist()):
            vector = as_vector(blobs.get(row_id, (None, None))[position], width)
            if vector is not None:
                vectors[index] = vector
                valid[index] = True
        old_flags = np.fromfile(paths[column], dtype=_FLAG_DTYPE, count=count, offset=layouts[column].flags)
        alive_before[existing] |= old_flags[write_rows[existing]].astype(bool)
        alive_after |= valid
        norms = np.linalg.norm(vectors, axis=1).astype(_VECTOR_DTYPE)
        norms[norms == 0] = 1.0
        staged[column] = (vectors, norms, valid)
    dead += int(np.count_nonzero(existing & alive_before & ~alive_after))
    dead -= int(np.count_nonzero(existing & ~alive_before & alive_after))
    new_count = count + len(new_ids)
    if dead > max(_MIN_CAPACITY, int(new_count * _DEAD_SHARE)):
        return False  # mostly dead rows: written whole, without them
    ordered = bool(first["sorted"]) and (
        not new_ids or not count or int(new_ids[0]) > int(known_ids[-1])
    )

    for column in COLUMNS:
        vectors, norms, valid = staged[column]
        layout = layouts[column]
        _scatter(paths[column], layout.vectors, (capacity, layout.width), _VECTOR_DTYPE, write_rows, vectors)
        _scatter(paths[column], layout.norms, (capacity,), _VECTOR_DTYPE, write_rows, norms)
        _scatter(paths[column], layout.flags, (capacity,), _FLAG_DTYPE, write_rows, valid.astype(_FLAG_DTYPE))
        if new_ids:
            _scatter(paths[column], layout.ids, (capacity,), _ID_DTYPE,
                     np.arange(count, new_count), np.asarray(new_ids, dtype=_ID_DTYPE))
    # The mark before the headers: files whose header a crash left behind the
    # mark are rebuilt, never trusted.
    token = catalog_changes.set_mark(conn, _MARK, changes.seq)
    for column in COLUMNS:
        _write_header(paths[column], count=new_count, layout=layouts[column], seq=changes.seq,
                      token=token, dead=dead, ordered=ordered)
    return True


def _scatter(path: Path, offset: int, shape: tuple[int, ...], dtype: np.dtype,
             rows: np.ndarray, values: np.ndarray) -> None:
    """Write ``values`` into the given rows of one region of the file, in place.

    Written run by run (consecutive rows, as appended ones are, go in one
    write): flushing a writable map instead syncs the whole mapped region,
    a cost that grows with the file rather than with what changed.
    """
    rows = np.asarray(rows, dtype=np.int64)
    if not len(rows):
        return
    values = np.ascontiguousarray(values, dtype=dtype).reshape(len(rows), -1)
    row_bytes = values[0].nbytes
    order = np.argsort(rows, kind="stable")
    rows, values = rows[order], values[order]
    breaks = np.flatnonzero(np.diff(rows) != 1) + 1
    fd = os.open(path, os.O_RDWR)
    try:
        for run in np.split(np.arange(len(rows)), breaks):
            first = int(rows[run[0]])
            os.pwrite(fd, values[run[0] : run[-1] + 1].tobytes(), offset + first * row_bytes)
    finally:
        os.close(fd)
