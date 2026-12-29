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
import math
import mmap
import os
import sqlite3
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

import core.catalog.catalog_changes as catalog_changes
from core.library import read_cost
from core.search.search_types import INFORMATIVE_DESCRIPTION

logger = logging.getLogger(__name__)

COLUMNS = ("embedding", "desc_embedding")

# Layout, every region sized for ``capacity`` rows so that appending never
# moves anything: header | vectors (capacity x width, float16 or float32) | norms
# (capacity float32) | ids (capacity int64) | flags (capacity uint8, 1 where
# the row holds a vector of the file's width). Rows past ``count`` are a hole
# in the file and take no disk.
# Version 3 was packed to ``count`` rows, so it could only be written whole;
# it also kept no norms, which every load then computed by reading every vector.
# Versions 4 and 5 differ only in the vectors' type: float32 (IRISVEC4) or
# float16 (IRISVEC5). float16 halves the bytes a cold search reads, for
# differences in the scores (about 1e-4 on unit vectors) that only swap
# near-ties, but every scan widens its rows back to float32 on the CPU: which
# costs less depends on the machine (see _vector_dtype). The norms stay
# float32, worked out from the catalogue's float32 vectors, so a score's
# length division adds no rounding of its own. A file of another version is
# not read: it is written again from the catalogue.
_FORMATS = {b"IRISVEC4": np.dtype("<f4"), b"IRISVEC5": np.dtype("<f2")}
_MAGICS = {dtype: magic for magic, dtype in _FORMATS.items()}
_HEADER_DTYPE = np.dtype([
    ("magic", "S8"), ("count", "<i8"), ("capacity", "<i8"), ("width", "<i8"),
    ("seq", "<i8"), ("token", "<i8"), ("dead", "<i8"), ("sorted", "<i8"),
])
_NORM_DTYPE = np.dtype("<f4")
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
    dtype: np.dtype  # the vectors' type, one of _FORMATS

    @property
    def vectors(self) -> int:
        return _HEADER_DTYPE.itemsize

    @property
    def norms(self) -> int:
        return self.vectors + self.capacity * self.width * self.dtype.itemsize

    @property
    def ids(self) -> int:
        return self.norms + self.capacity * _NORM_DTYPE.itemsize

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
    if not len(header) or bytes(header[0]["magic"]) not in _FORMATS:
        return None
    stored = header[0]
    count, capacity, width = int(stored["count"]), int(stored["capacity"]), int(stored["width"])
    if not (0 <= count <= capacity and width > 0):
        return None
    return stored if size == _vector_layout(stored).size else None


def _vector_layout(header: np.void) -> _Layout:
    """The layout a header describes, its vectors' type read from its magic."""
    return _Layout(int(header["capacity"]), int(header["width"]), _FORMATS[bytes(header["magic"])])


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


def dominant_width(conn: sqlite3.Connection, column: str, ids: Sequence[int] | None = None) -> int:
    """The vector width most rows of a column have, or 0 when none has one.

    One malformed or foreign row (a different model, a truncated write) must
    not decide the width: taken from the first row, it made every other
    vector "the wrong size" and switched off search for the whole library.

    With ``ids``, only those rows count. The whole column is a scan of every
    vector: a vector of a few KB is stored in the table's own pages, so
    ``LENGTH`` alone reads them all.
    """
    if ids is not None:
        itemsize = np.dtype(np.float32).itemsize
        sizes: dict[int, int] = {}
        wanted = [int(i) for i in ids]
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            marks = ",".join("?" * len(chunk))
            for size, count in conn.execute(
                f"SELECT LENGTH({column}), COUNT(*) FROM media_vectors "  # noqa: S608
                f"WHERE media_id IN ({marks}) AND {column} IS NOT NULL GROUP BY 1",
                chunk,
            ):
                sizes[int(size)] = sizes.get(int(size), 0) + int(count)
        return _dominant(sizes, itemsize)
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
    records = int(conn.execute("SELECT COUNT(*) FROM media").fetchone()[0])
    pairs = Counter(conn.execute(
        "SELECT LENGTH(v.embedding), LENGTH(v.desc_embedding)"
        " FROM media_vectors v JOIN media m ON m.id = v.media_id"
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
    # Its compact copy for exact nearest-neighbour search; None when missing
    # or behind, and then searches read the vectors themselves.
    summary: VectorSummary | None = None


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
        count = int(first["count"])
        columns: dict[str, MappedColumn] = {}
        ids = None
        identity: list[int] = []
        for column, header in headers.items():
            path = sidecar_path(db_path, column)
            layout = _vector_layout(header)
            if count:
                vectors = np.memmap(
                    path, dtype=layout.dtype, mode="r", offset=layout.vectors,
                    shape=(count, layout.width),
                )
                _advise_random(vectors)
            else:
                vectors = np.zeros((0, layout.width), dtype=layout.dtype)
            # Mapped too: opening the files costs the same whatever their size.
            # A later update writes into these in place, only on rows whose items
            # changed, which the reader then reads again anyway.
            norms = _region(path, layout.norms, count, _NORM_DTYPE)
            valid = _region(path, layout.flags, count, _FLAG_DTYPE).view(bool)
            if ids is None:
                ids = _region(path, layout.ids, count, _ID_DTYPE)
            summary = _open_summary(db_path, column, header) if count else None
            columns[column] = MappedColumn(vectors, norms, valid, layout.width, summary)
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
        records = int(conn.execute("SELECT COUNT(*) FROM media").fetchone()[0])
        capacity = max(_MIN_CAPACITY, int(records * _GROWTH))
        stored = _vector_dtype(db_path, records, widths)
        layouts = {column: _Layout(capacity, widths[column], stored) for column in COLUMNS}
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
                " JOIN media m ON m.id = v.media_id"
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
                        vector = np.zeros(widths[column], dtype=np.float32)
                    # Positive everywhere, so readers divide without a floored copy.
                    # Taken from the float32 vector, before it is narrowed.
                    norms[column].append(float(np.linalg.norm(vector)) or 1.0)
                    handles[column].write(vector.astype(stored).tobytes())
            for column, handle in handles.items():
                layout = layouts[column]
                handle.seek(layout.norms)
                handle.write(np.asarray(norms[column], dtype=_NORM_DTYPE).tobytes())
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


def _vector_dtype(db_path: Path, rows: int, widths: dict[str, int]) -> np.dtype:
    """The vectors' type for files written whole now: whichever scans them faster on this machine.

    A scan reads from disk what the page cache does not hold (the part of
    the files beyond the memory available), at the rate measured for the
    library's disk, and multiplies every row on the CPU, at the rate measured
    for that type (core.library.read_cost; float16 rows are widened first).
    float16 halves the reading, so it wins where the files do not stay in
    memory and the disk is slow; float32 where they are read from memory.
    """
    disk = read_cost.profile_for(db_path)
    available = read_cost.available_memory_bytes()

    def scan_seconds(dtype: np.dtype) -> float:
        sizes = {column: rows * width * dtype.itemsize for column, width in widths.items()}
        total = sum(sizes.values())
        if not total:
            return 0.0
        cold = 1.0 if available is None else max(0.0, 1.0 - available / total)
        reading = 0.0 if math.isinf(disk.bytes_per_second) else cold * total / disk.bytes_per_second
        scoring = sum(size / read_cost.cpu_bytes_per_second(widths[column], dtype) for column, size in sizes.items())
        return reading + scoring

    # A tie keeps float32: no rounding for nothing.
    return min(sorted(_FORMATS.values(), key=lambda dtype: -dtype.itemsize), key=scan_seconds)


def _write_header(
    path: Path, *, count: int, layout: _Layout, seq: int, token: int, dead: int, ordered: bool
) -> None:
    header = np.zeros(1, dtype=_HEADER_DTYPE)
    header[0] = (_MAGICS[layout.dtype], count, layout.capacity, layout.width, seq, token, dead, int(ordered))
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
            held = _follow(connection, db_path) or build(connection, db_path)
            if held:
                _ensure_summaries(connection, db_path)
            return held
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
    if count and dead >= count:
        # No row left with a vector: files an older version emptied when the
        # library moved to a model of another width, or nothing to keep.
        return False
    if not catalog_changes.has_mark(conn, _MARK, seq, token):
        return False
    changes = catalog_changes.since(conn, seq, limit=max(4096, int(count * _CHANGE_SHARE)))
    if changes is None:
        return False
    if changes.seq == seq:
        return True
    # An update keeps the files' type: changing it is a whole write, chosen anew then.
    layouts = {column: _vector_layout(headers[column]) for column in COLUMNS}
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
        current_summaries = _SummaryUpdate.prepare(
            conn, db_path, headers, layouts, count, write_rows, write_ids, {}
        )
        token = catalog_changes.set_mark(conn, _MARK, changes.seq)
        for column in COLUMNS:
            _write_header(paths[column], count=count, layout=layouts[column], seq=changes.seq,
                          token=token, dead=dead, ordered=bool(first["sorted"]))
        current_summaries.commit(count=count, seq=changes.seq, token=token)
        return True

    alive_before = np.zeros(len(write_rows), dtype=bool)
    alive_after = np.zeros(len(write_rows), dtype=bool)
    existing = write_rows < count
    staged: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for position, column in enumerate(COLUMNS):
        width = layouts[column].width
        vectors = np.zeros((len(write_rows), width), dtype=np.float32)
        valid = np.zeros(len(write_rows), dtype=bool)
        refused = 0
        for index, row_id in enumerate(write_ids.tolist()):
            blob = blobs.get(row_id, (None, None))[position]
            vector = as_vector(blob, width)
            if vector is not None:
                vectors[index] = vector
                valid[index] = True
            elif blob:
                refused += 1
        old_flags = np.fromfile(paths[column], dtype=_FLAG_DTYPE, count=count, offset=layouts[column].flags)
        if refused:
            # Another model's vectors, of another width. A stray one is left
            # out; when they take over (the library moved to that model) the
            # width is chosen anew by a whole write. Waiting for enough dead
            # rows would leave a small library without any vector for good.
            kept = int(np.count_nonzero(old_flags)) + int(np.count_nonzero(valid))
            kept -= int(np.count_nonzero(old_flags[write_rows[existing]]))
            if kept <= max(refused, (count + len(new_ids)) // 2):
                return False
        alive_before[existing] |= old_flags[write_rows[existing]].astype(bool)
        alive_after |= valid
        # Norms from the float32 vectors, as a whole write takes them; the rows
        # staged as the file will hold them, so the summary codes what is read.
        norms = np.linalg.norm(vectors, axis=1).astype(_NORM_DTYPE)
        norms[norms == 0] = 1.0
        staged[column] = (vectors.astype(layouts[column].dtype), norms, valid)
    dead += int(np.count_nonzero(existing & alive_before & ~alive_after))
    dead -= int(np.count_nonzero(existing & ~alive_before & alive_after))
    new_count = count + len(new_ids)
    if dead > max(_MIN_CAPACITY, int(new_count * _DEAD_SHARE)):
        return False  # mostly dead rows: written whole, without them
    ordered = bool(first["sorted"]) and (
        not new_ids or not count or int(new_ids[0]) > int(known_ids[-1])
    )

    summaries = _SummaryUpdate.prepare(
        conn, db_path, headers, layouts, count, write_rows, write_ids, staged
    )
    for column in COLUMNS:
        vectors, norms, valid = staged[column]
        layout = layouts[column]
        _scatter(paths[column], layout.vectors, (capacity, layout.width), layout.dtype, write_rows, vectors)
        _scatter(paths[column], layout.norms, (capacity,), _NORM_DTYPE, write_rows, norms)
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
    summaries.commit(count=new_count, seq=changes.seq, token=token)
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


# ---------------------------------------------------------------------------
# The summary: each sidecar in a quarter of the space, for exact search
# ---------------------------------------------------------------------------
# Finding a query's nearest items read every vector: two float16 matrices,
# about 3 GB for a million items, on every search. The summary keeps each
# unit vector as one signed byte per dimension, in a basis rotated so the
# dimensions carry decreasing variance (they then quantize far better: on real
# CLIP vectors a reread of 0.6-0.8% of the rows, against 2-5% unrotated), and
# with each row the most its approximate score can be off. A search scans the
# summary, then reads exactly only the rows whose score could still reach the
# best ones -- the same rows, in the same order, a full scan finds.
#
# It also keeps the sums of the counted unit vectors and of their outer
# products, from which the mean and spread of any query's scores over the
# whole catalogue follow without reading a vector.
#
# And it splits the rows into regions of similar vectors (about the square
# root of their number), so a first answer can come from the regions nearest
# a query before the whole summary is read. Regions only order the reading:
# the exact answer never depends on them.
#
# Layout: header | rotation (width x width float32) | scale (width float32) |
# sum (width float64) | outer sum (width x width float64) | codes (capacity x
# width int8) | bound (capacity float32) | counted (capacity uint8) | region
# (capacity int32, -1 without a vector) | centres (regions x _REGION_DIMS
# float32). Its rows are the sidecar's rows, and it carries the sidecar's
# change number and token: a summary that disagrees with its sidecar is not
# used, and is written again.
_SUMMARY_MAGIC = b"IRISSQ82"
_SUMMARY_HEADER = np.dtype([
    ("magic", "S8"), ("count", "<i8"), ("capacity", "<i8"), ("width", "<i8"),
    ("seq", "<i8"), ("token", "<i8"), ("counted", "<i8"), ("regions", "<i8"),
])
_REGION_DTYPE = np.dtype("<i4")
_FLOAT_DTYPE = np.dtype("<f4")
# Regions are told apart in the first rotated dimensions (those of most
# variance): the whole width would make assigning a million rows cost a
# minute, these a few seconds.
_REGION_DIMS = 64
_REGION_ROUNDS = 8
_CODE_DTYPE = np.dtype("i1")
_SUM_DTYPE = np.dtype("<f8")
_LEVELS = 127
# Rows the rotation and scale are worked out from, spread over the file.
_TRAIN_ROWS = 32768
# Rows scored at once: their decoded block stays in the CPU cache (measured,
# 4096 rows took 0.22 s per million, 16384 rows 3 s).
_SCAN_ROWS = 4096
# Added to every row's bound: covers float32 rounding in the scores and the
# rotation's distance from exactly orthogonal. It can only widen the reread.
_BOUND_SLACK = 1e-3


@dataclass(frozen=True)
class _SummaryLayout:
    capacity: int
    width: int
    regions: int = 0

    @property
    def rotation(self) -> int:
        return _SUMMARY_HEADER.itemsize

    @property
    def scale(self) -> int:
        return self.rotation + self.width * self.width * _FLOAT_DTYPE.itemsize

    @property
    def sum(self) -> int:
        return self.scale + self.width * _FLOAT_DTYPE.itemsize

    @property
    def outer(self) -> int:
        return self.sum + self.width * _SUM_DTYPE.itemsize

    @property
    def codes(self) -> int:
        return self.outer + self.width * self.width * _SUM_DTYPE.itemsize

    @property
    def bound(self) -> int:
        return self.codes + self.capacity * self.width * _CODE_DTYPE.itemsize

    @property
    def counted(self) -> int:
        return self.bound + self.capacity * _FLOAT_DTYPE.itemsize

    @property
    def region(self) -> int:
        return self.counted + self.capacity * _FLAG_DTYPE.itemsize

    @property
    def centres(self) -> int:
        return self.region + self.capacity * _REGION_DTYPE.itemsize

    @property
    def dims(self) -> int:
        return min(self.width, _REGION_DIMS)

    @property
    def size(self) -> int:
        return self.centres + self.regions * self.dims * _FLOAT_DTYPE.itemsize


def summary_path(db_path: Path, column: str) -> Path:
    return db_path.with_name(f"{db_path.stem}.{column}.sq8")


def cold_spans(db_path: Path) -> list[tuple[Path, int, int]]:
    """The parts of a library's vector files the kernel does not hold: (path, offset, length).

    A search by content scans the summaries and rereads scattered rows of the
    vectors; on a hard disk each of those rows is a seek, and a new query
    asks for other rows than the last one. Read once in order, the files cost
    about as much as one such search, and every search after it reads memory.

    Cached runs shorter than the device's break-even gap (a seek's worth of
    reading, measured by core.library.read_cost) are read through, so the
    pieces left are long runs. Nothing is returned when the platform cannot
    tell what is cached, or when what is missing would not fit in the memory
    the machine has available: reading it would only push out other pages.
    """
    spans: list[tuple[Path, int, int]] = []
    for column in COLUMNS:
        for path in (sidecar_path(db_path, column), summary_path(db_path, column)):
            try:
                if path.stat().st_size == 0:
                    continue
                mapped = np.memmap(path, mode="r", dtype=np.uint8)
            except (OSError, ValueError):
                continue
            seen = read_cost.resident_pages(mapped)
            del mapped
            if seen is None:
                return []
            resident, _ = seen
            gap = read_cost.profile_for(path).break_even_bytes
            spans.extend((path, first, last - first) for first, last in _missing_runs(resident, gap))
    available = read_cost.available_memory_bytes()
    if available is None or sum(length for _, _, length in spans) > available:
        return []
    return spans


def keep_cached(db_path: Path) -> int:
    """Mark the cached pages of a library's vector files as in use; returns how many.

    Pages read once, ahead of the search that needs them, are the first the
    kernel gives up when other files are read: on a server whose disk was
    busy they were gone a minute after they were read, with gigabytes of
    memory available. Read again every so often they stay, for a few
    milliseconds and no disk read: pages not cached are left alone.

    The searches' own reads do not count for this: their maps are advised for
    random access (``_advise_random``), which the kernel takes as no sign of
    reuse. So the files are mapped here again, without the advice.
    """
    touched = 0
    for column in COLUMNS:
        for path in (sidecar_path(db_path, column), summary_path(db_path, column)):
            try:
                mapped = np.memmap(path, mode="r", dtype=np.uint8)
            except (OSError, ValueError):
                continue  # not built yet, or empty
            seen = read_cost.resident_pages(mapped)
            if seen is None:
                return touched
            pages = np.flatnonzero(seen[0]) * read_cost.PAGE
            mapped[pages].sum()
            touched += len(pages)
    return touched


def _missing_runs(resident: np.ndarray, gap_bytes: float) -> list[tuple[int, int]]:
    """Byte ranges of the pages not resident, joined across cached runs shorter than ``gap_bytes``."""
    page = read_cost.PAGE
    missing = np.flatnonzero(~resident)
    if missing.size == 0:
        return []
    # A run starts where the previous missing page is not the one just before.
    breaks = np.flatnonzero(np.diff(missing) > 1) + 1
    firsts = missing[np.concatenate(([0], breaks))]
    lasts = missing[np.concatenate((breaks - 1, [missing.size - 1]))] + 1
    runs: list[tuple[int, int]] = []
    for first, last in zip(firsts.tolist(), lasts.tolist(), strict=True):
        if runs and (first - runs[-1][1]) * page <= gap_bytes:
            runs[-1] = (runs[-1][0], last)
        else:
            runs.append((first, last))
    return [(first * page, last * page) for first, last in runs]


@dataclass(frozen=True)
class VectorSummary:
    """One sidecar's summary, mapped; its sums read into memory."""

    codes: np.ndarray  # (count, width) int8
    bound: np.ndarray  # (count,) float32: how far a row's approximate score can be from its score
    counted: np.ndarray  # (count,) bool: rows in the sums
    rotation: np.ndarray  # (width, width) float32, orthonormal rows
    scale: np.ndarray  # (width,) float32
    sum: np.ndarray  # (width,) float64
    outer: np.ndarray  # (width, width) float64
    total: int  # rows in the sums
    region: np.ndarray | None = None  # (count,) int32, -1 for rows without a vector
    centres: np.ndarray | None = None  # (regions, dims) float32, in the rotated basis

    def _weights(self, query: np.ndarray) -> np.ndarray:
        return ((self.rotation @ np.asarray(query, dtype=np.float32)) * self.scale).astype(np.float32)

    def approximate(self, query: np.ndarray) -> np.ndarray:
        """Each row's approximate cosine with a unit ``query``, a block at a time."""
        # Widened a cache-sized block at a time, as the cost model prices it.
        return read_cost.scored_product(self.codes, self._weights(query))

    def approximate_rows(self, query: np.ndarray, rows: np.ndarray) -> np.ndarray:
        """The approximate cosine of these rows only."""
        weights = self._weights(query)
        rows = np.asarray(rows, dtype=np.int64)
        out = np.empty(len(rows), dtype=np.float32)
        for start in range(0, len(rows), _SCAN_ROWS):
            chunk = rows[start : start + _SCAN_ROWS]
            out[start : start + len(chunk)] = self.codes[chunk].astype(np.float32) @ weights
        return out

    def nearest_regions(self, query: np.ndarray, share: float) -> np.ndarray | None:
        """Rows of the regions nearest ``query``, as few as reach ``share`` of the rows.

        None when the summary has no regions.
        """
        if self.region is None or self.centres is None or not len(self.centres):
            return None
        rotated = self.rotation[: self.centres.shape[1]] @ np.asarray(query, dtype=np.float32)
        region = np.asarray(self.region)
        sizes = np.bincount(region[region >= 0], minlength=len(self.centres))
        order = np.argsort(-(self.centres @ rotated), kind="stable")
        enough = int(np.ceil(share * sizes.sum()))
        taken = order[: int(np.searchsorted(np.cumsum(sizes[order]), enough)) + 1]
        chosen = np.zeros(len(self.centres) + 1, dtype=bool)
        chosen[taken + 1] = True  # shifted by one: region -1 maps to the unchosen slot 0
        return np.flatnonzero(chosen[region + 1])


def _summary_matches(header: np.void, vec_header: np.void) -> bool:
    return bytes(header["magic"]) == _SUMMARY_MAGIC and all(
        int(header[key]) == int(vec_header[key]) for key in ("count", "capacity", "width", "seq", "token")
    )


def _read_summary_header(path: Path) -> np.void | None:
    if not path.is_file():
        return None
    try:
        header = np.fromfile(path, dtype=_SUMMARY_HEADER, count=1)
        size = path.stat().st_size
    except (OSError, ValueError):
        return None
    if not len(header) or bytes(header[0]["magic"]) != _SUMMARY_MAGIC:
        return None
    stored = header[0]
    return stored if size == _layout_of(stored).size else None


def _layout_of(header: np.void) -> _SummaryLayout:
    return _SummaryLayout(int(header["capacity"]), int(header["width"]), int(header["regions"]))


def _open_summary(db_path: Path, column: str, vec_header: np.void) -> VectorSummary | None:
    """The column's summary when it holds the sidecar as ``vec_header`` describes it."""
    path = summary_path(db_path, column)
    header = _read_summary_header(path)
    if header is None or not _summary_matches(header, vec_header) or int(header["width"]) <= 1:
        return None
    count, width = int(header["count"]), int(header["width"])
    layout = _layout_of(header)
    try:
        codes = np.memmap(path, dtype=_CODE_DTYPE, mode="r", offset=layout.codes, shape=(count, width))
        return VectorSummary(
            codes=codes,
            bound=_region(path, layout.bound, count, _FLOAT_DTYPE),
            counted=_region(path, layout.counted, count, _FLAG_DTYPE).view(bool),
            rotation=np.memmap(path, dtype=_FLOAT_DTYPE, mode="r", offset=layout.rotation, shape=(width, width)),
            scale=np.fromfile(path, dtype=_FLOAT_DTYPE, count=width, offset=layout.scale),
            # Copied: a later update writes them in place, and the rows this
            # state reads are the ones they describe.
            sum=np.fromfile(path, dtype=_SUM_DTYPE, count=width, offset=layout.sum),
            outer=np.fromfile(path, dtype=_SUM_DTYPE, count=width * width, offset=layout.outer).reshape(width, width),
            total=int(header["counted"]),
            region=_region(path, layout.region, count, _REGION_DTYPE),
            centres=np.fromfile(
                path, dtype=_FLOAT_DTYPE, count=layout.regions * layout.dims, offset=layout.centres,
            ).reshape(layout.regions, layout.dims),
        )
    except (OSError, ValueError):
        return None


def _train(sample: np.ndarray, width: int) -> tuple[np.ndarray, np.ndarray]:
    """A rotation to the sample's principal axes, and a step per rotated dimension."""
    if len(sample) < 2:
        rotation = np.eye(width, dtype=np.float64)
    else:
        centered = sample - sample.mean(axis=0, dtype=np.float64).astype(np.float32)
        _, axes = np.linalg.eigh((centered.T @ centered).astype(np.float64))
        del centered
        rotation = axes[:, ::-1].T  # rows: axes of decreasing variance
    rotation = rotation.astype(np.float32)
    rotated = sample.astype(np.float32) @ rotation.T if len(sample) else np.zeros((0, width), np.float32)
    peak = np.abs(rotated).max(axis=0) if len(rotated) else np.zeros(width, np.float32)
    # Values past the sample's peak are clipped; the row's bound counts that too.
    scale = np.maximum(peak, 1e-6) / _LEVELS
    return rotation, scale.astype(np.float32)


def _train_regions(sample: np.ndarray, rotation: np.ndarray, rows: int) -> np.ndarray:
    """Centres of about sqrt(rows) regions of the sample, in the first rotated dimensions.

    Spherical k-means: a row belongs to the centre it has the highest dot
    product with, and a centre is the normalised mean of its rows.
    """
    dims = min(rotation.shape[0], _REGION_DIMS)
    if not len(sample):
        return np.zeros((0, dims), dtype=np.float32)
    points = np.asarray(sample, dtype=np.float32) @ np.asarray(rotation[:dims], dtype=np.float32).T
    points /= np.maximum(np.linalg.norm(points, axis=1, keepdims=True), 1e-12)
    count = int(min(len(points), max(1, round(np.sqrt(max(rows, 1))))))
    picks = np.linspace(0, len(points) - 1, count).astype(np.int64)
    centres = points[picks].copy()
    for _ in range(_REGION_ROUNDS):
        owner = np.argmax(points @ centres.T, axis=1)
        sums = np.zeros_like(centres)
        np.add.at(sums, owner, points)
        filled = np.linalg.norm(sums, axis=1) > 0
        centres[filled] = sums[filled] / np.linalg.norm(sums[filled], axis=1, keepdims=True)
    return centres.astype(np.float32)


def _assign(codes: np.ndarray, scale: np.ndarray, centres: np.ndarray) -> np.ndarray:
    """The region of each coded row: the centre nearest its first rotated dimensions."""
    if not len(centres):
        return np.full(len(codes), -1, dtype=_REGION_DTYPE)
    dims = centres.shape[1]
    weights = (np.asarray(centres, dtype=np.float32) * np.asarray(scale[:dims], dtype=np.float32)).T
    return np.argmax(np.asarray(codes[:, :dims], dtype=np.float32) @ weights, axis=1).astype(_REGION_DTYPE)


def _quantize(units: np.ndarray, rotation: np.ndarray, scale: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Codes of unit rows, and how far a cosine read from them can be from the true one.

    For a unit query q: cos = (Rq).(Rx) up to R's rounding, and the code
    gives (Rq).c, so the two differ by at most |Rx - c| (Cauchy-Schwarz).
    """
    # float32 is enough: its rounding (about 1e-6 here) is far inside the slack.
    rotated = np.asarray(units, dtype=np.float32) @ np.asarray(rotation, dtype=np.float32).T
    codes = np.clip(np.rint(rotated / scale), -_LEVELS, _LEVELS)
    error = np.linalg.norm(rotated - codes * scale, axis=1)
    return codes.astype(_CODE_DTYPE), (error + _BOUND_SLACK).astype(_FLOAT_DTYPE)


def _units(vectors: np.ndarray, norms: np.ndarray) -> np.ndarray:
    """Rows divided by the norms the sidecar keeps, as every score divides them."""
    return read_cost.widened(np.asarray(vectors)) / np.asarray(norms, dtype=np.float32)[:, None]


def _informative(conn: sqlite3.Connection, ids: np.ndarray) -> np.ndarray:
    """Whether each item's description says something (INFORMATIVE_DESCRIPTION)."""
    ids = np.asarray(ids, dtype=np.int64)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
    if not {"descricao_ia", "texto_extraido"} <= columns:
        return np.ones(len(ids), dtype=bool)
    out = np.zeros(len(ids), dtype=bool)
    if not len(ids):
        return out
    order = np.argsort(ids, kind="stable")
    sorted_ids = ids[order]
    low, high = int(sorted_ids[0]), int(sorted_ids[-1])
    if len(ids) > 2000:
        # Most of the catalogue: one pass in id order.
        cursor = conn.execute(
            f"SELECT id FROM media WHERE id BETWEEN ? AND ? AND ({INFORMATIVE_DESCRIPTION})",  # noqa: S608
            (low, high),
        )
        found = np.fromiter((row[0] for row in cursor), dtype=np.int64)
    else:
        found_list: list[int] = []
        for start in range(0, len(sorted_ids), 500):
            chunk = sorted_ids[start : start + 500].tolist()
            marks = ",".join("?" * len(chunk))
            found_list += [row[0] for row in conn.execute(
                f"SELECT id FROM media WHERE id IN ({marks}) AND ({INFORMATIVE_DESCRIPTION})",  # noqa: S608
                chunk,
            )]
        found = np.asarray(found_list, dtype=np.int64)
    out[order] = np.isin(sorted_ids, found)
    return out


def _counted(conn: sqlite3.Connection, column: str, ids: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """Rows a search of this column scores: a vector, and for descriptions, an informative one."""
    valid = np.asarray(valid, dtype=bool)
    if column != "desc_embedding":
        return valid.copy()
    return valid & _informative(conn, ids)


def _build_summary(conn: sqlite3.Connection, db_path: Path, column: str, vec_header: np.void) -> None:
    """Write the column's summary whole from its sidecar, streaming."""
    count, capacity, width = int(vec_header["count"]), int(vec_header["capacity"]), int(vec_header["width"])
    path = summary_path(db_path, column)
    if width <= 1:
        path.unlink(missing_ok=True)
        return
    vec_layout = _vector_layout(vec_header)
    vec_path = sidecar_path(db_path, column)
    def read(start: int, end: int) -> np.ndarray:
        # Read, not mapped: a pass over the whole file would otherwise count
        # every page of it as this process's memory.
        return np.fromfile(
            vec_path, dtype=vec_layout.dtype, count=(end - start) * width,
            offset=vec_layout.vectors + start * width * vec_layout.dtype.itemsize,
        ).reshape(end - start, width)

    norms = np.array(_region(vec_path, vec_layout.norms, count, _NORM_DTYPE))
    valid = np.array(_region(vec_path, vec_layout.flags, count, _FLAG_DTYPE)).astype(bool)
    ids = np.array(_region(vec_path, vec_layout.ids, count, _ID_DTYPE))
    counted = _counted(conn, column, ids, valid)
    rows = np.flatnonzero(valid)
    if len(rows) > _TRAIN_ROWS:
        rows = rows[np.linspace(0, len(rows) - 1, _TRAIN_ROWS).astype(np.int64)]
    sample = np.stack([read(int(row), int(row) + 1)[0] for row in rows]) if len(rows) else np.zeros((0, width), np.float32)
    units_sample = _units(sample, norms[rows])
    del sample
    rotation, scale = _train(units_sample, width)
    centres = _train_regions(units_sample, rotation, len(np.flatnonzero(valid)))
    del units_sample

    layout = _SummaryLayout(capacity, width, len(centres))
    temporary = path.with_suffix(".sq8.tmp")
    total = np.zeros(width, dtype=np.float64)
    outer = np.zeros((width, width), dtype=np.float64)
    try:
        with temporary.open("wb") as handle:
            handle.truncate(layout.size)
            handle.seek(layout.rotation)
            handle.write(rotation.astype(_FLOAT_DTYPE).tobytes())
            handle.write(scale.astype(_FLOAT_DTYPE).tobytes())
            bounds = np.empty(count, dtype=_FLOAT_DTYPE)
            regions = np.empty(count, dtype=_REGION_DTYPE)
            handle.seek(layout.codes)
            for start in range(0, count, _SCAN_ROWS * 4):
                end = min(start + _SCAN_ROWS * 4, count)
                units = _units(read(start, end), norms[start:end])
                codes, bound = _quantize(units, rotation, scale)
                alive = valid[start:end]
                codes[~alive] = 0
                bound[~alive] = np.inf  # never trusted: no vector to compare
                bounds[start:end] = bound
                region = _assign(codes, scale, centres)
                region[~alive] = -1
                regions[start:end] = region
                handle.write(codes.tobytes())
                # Products of a block in float32, sums across blocks in float64.
                summed = units[counted[start:end]]
                total += summed.sum(axis=0, dtype=np.float64)
                outer += (summed.T @ summed).astype(np.float64)
            handle.seek(layout.sum)
            handle.write(total.astype(_SUM_DTYPE).tobytes())
            handle.write(outer.astype(_SUM_DTYPE).tobytes())
            handle.seek(layout.bound)
            handle.write(bounds.tobytes())
            handle.seek(layout.counted)
            handle.write(counted.astype(_FLAG_DTYPE).tobytes())
            handle.seek(layout.region)
            handle.write(regions.tobytes())
            handle.seek(layout.centres)
            handle.write(centres.astype(_FLOAT_DTYPE).tobytes())
        _write_summary_header(temporary, vec_header, int(np.count_nonzero(counted)), regions=len(centres))
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _write_summary_header(path: Path, vec_header: np.void, counted: int, *, regions: int,
                          count: int | None = None, seq: int | None = None, token: int | None = None) -> None:
    header = np.zeros(1, dtype=_SUMMARY_HEADER)
    header[0] = (
        _SUMMARY_MAGIC,
        int(vec_header["count"]) if count is None else count,
        int(vec_header["capacity"]), int(vec_header["width"]),
        int(vec_header["seq"]) if seq is None else seq,
        int(vec_header["token"]) if token is None else token,
        counted, regions,
    )
    with path.open("r+b") as handle:
        handle.write(header.tobytes())


def _ensure_summaries(conn: sqlite3.Connection, db_path: Path) -> None:
    """Write whole any summary that does not hold its sidecar (missing, older, a crash)."""
    headers = _headers(db_path)
    if headers is None:
        return
    for column, vec_header in headers.items():
        header = _read_summary_header(summary_path(db_path, column))
        if header is not None and _summary_matches(header, vec_header):
            continue
        try:
            _build_summary(conn, db_path, column, vec_header)
        except (OSError, sqlite3.Error, ValueError, MemoryError):
            # Searches read the vectors themselves meanwhile.
            logger.warning("could not write the vector summary", exc_info=True)


class _SummaryUpdate:
    """The summaries' share of one in-place update of the sidecars.

    Prepared before the sidecar rows are overwritten (it needs the vectors
    they held, to take them out of the sums), written after their headers.
    A summary that did not hold its sidecar before is left alone: the
    refresh writes it whole afterwards.
    """

    def __init__(self, rows: np.ndarray) -> None:
        self.rows = rows
        self.writes: dict[str, tuple] = {}

    @classmethod
    def prepare(cls, conn, db_path: Path, headers, layouts, count: int, write_rows: np.ndarray,
                write_ids: np.ndarray, staged: dict[str, tuple]) -> _SummaryUpdate:
        update = cls(write_rows)
        for column, vec_header in headers.items():
            path = summary_path(db_path, column)
            header = _read_summary_header(path)
            if header is None or not _summary_matches(header, vec_header):
                continue
            layout = _layout_of(header)
            width = layout.width
            total = np.fromfile(path, dtype=_SUM_DTYPE, count=width, offset=layout.sum)
            outer = np.fromfile(path, dtype=_SUM_DTYPE, count=width * width, offset=layout.outer).reshape(width, width)
            counted_total = int(header["counted"])
            codes = bound = counted = region = None
            if column in staged and len(write_rows):
                vectors, norms, valid = staged[column]
                vec_layout = layouts[column]
                existing = np.flatnonzero(write_rows < count)
                if len(existing):
                    rows = write_rows[existing]
                    was = np.fromfile(path, dtype=_FLAG_DTYPE, count=count, offset=layout.counted)[rows].astype(bool)
                    if was.any():
                        vec_path = sidecar_path(db_path, column)
                        old = np.memmap(vec_path, dtype=vec_layout.dtype, mode="r", offset=vec_layout.vectors,
                                        shape=(count, width))[rows[was]]
                        old_norms = np.fromfile(vec_path, dtype=_NORM_DTYPE, count=count,
                                                offset=vec_layout.norms)[rows[was]]
                        units = _units(old, old_norms).astype(np.float64)
                        total -= units.sum(axis=0)
                        outer -= units.T @ units
                        counted_total -= len(units)
                rotation = np.fromfile(path, dtype=_FLOAT_DTYPE, count=width * width,
                                       offset=layout.rotation).reshape(width, width)
                scale = np.fromfile(path, dtype=_FLOAT_DTYPE, count=width, offset=layout.scale)
                units = _units(vectors, norms)
                codes, bound = _quantize(units, rotation, scale)
                codes[~valid] = 0
                bound[~valid] = np.inf
                centres = np.fromfile(
                    path, dtype=_FLOAT_DTYPE, count=layout.regions * layout.dims, offset=layout.centres,
                ).reshape(layout.regions, layout.dims)
                region = _assign(codes, scale, centres)
                region[~valid] = -1
                counted = _counted(conn, column, write_ids, valid)
                added = units[counted].astype(np.float64)
                total += added.sum(axis=0)
                outer += added.T @ added
                counted_total += len(added)
            update.writes[column] = (
                path, layout, vec_header, total, outer, counted_total, codes, bound, counted, region,
            )
        return update

    def commit(self, *, count: int, seq: int, token: int) -> None:
        for path, layout, vec_header, total, outer, counted_total, codes, bound, counted, region in (
            self.writes.values()
        ):
            if codes is not None:
                _scatter(path, layout.codes, (layout.capacity, layout.width), _CODE_DTYPE, self.rows, codes)
                _scatter(path, layout.bound, (layout.capacity,), _FLOAT_DTYPE, self.rows, bound)
                _scatter(path, layout.counted, (layout.capacity,), _FLAG_DTYPE, self.rows,
                         counted.astype(_FLAG_DTYPE))
                _scatter(path, layout.region, (layout.capacity,), _REGION_DTYPE, self.rows, region)
            fd = os.open(path, os.O_RDWR)
            try:
                os.pwrite(fd, total.astype(_SUM_DTYPE).tobytes(), layout.sum)
                os.pwrite(fd, outer.astype(_SUM_DTYPE).tobytes(), layout.outer)
            finally:
                os.close(fd)
            _write_summary_header(
                path, vec_header, counted_total, regions=layout.regions, count=count, seq=seq, token=token,
            )
