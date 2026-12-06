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

The sidecar is derived data and is rebuilt whenever it disagrees with the
catalogue, so a stale file degrades to a slower load rather than to wrong
vectors.
"""

from __future__ import annotations

import ctypes
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import numpy as np

# Written at the head of the file so a map can be validated without reading it.
# Layout: header | count x width float32 vectors | count int64 ids, in id order
# | count uint8 flags, 1 where the row holds a vector of the file's width.
# Version 1 had no ids and was validated by counting rows, a scan of the table;
# version 2 had no flags, so whether an item had a vector was read from every
# row of the catalogue at startup.
_MAGIC = b"IRISVEC3"
_HEADER_DTYPE = np.dtype(
    [("magic", "S8"), ("count", "<i8"), ("width", "<i8"), ("version", "<i8")]
)
_ID_DTYPE = np.dtype("<i8")
_FLAG_DTYPE = np.dtype("u1")

_MADV_RANDOM = 1


def _advise_random(array: np.ndarray) -> None:
    """Tell the kernel not to read ahead. Silently skipped where unsupported."""
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.madvise(
            ctypes.c_void_p(array.ctypes.data),
            ctypes.c_size_t(array.nbytes),
            ctypes.c_int(_MADV_RANDOM),
        )
    except Exception:
        pass


# Which rows a sidecar covers. Every map must describe the same rows in the
# same order, or a position means a different item in each of them: the
# description column is missing on rows the image column has, so selecting by
# each column separately produced files of different lengths that indexed as if
# they were parallel.
SELECTOR = "embedding"


def sidecar_path(db_path: Path, column: str) -> Path:
    return db_path.with_name(f"{db_path.stem}.{column}.vec")


def vectors_version(conn: sqlite3.Connection) -> int | None:
    """The catalogue's vector version (see core/indexer_db.ensure_vector_version).

    Triggers replace it with a random number whenever a vector is added,
    removed or changed, so a sidecar holding the same number holds the same
    vectors: checking one is a single-row read instead of a scan. None for a
    catalogue that never went through init_db; such a one is not mapped.
    """
    try:
        row = conn.execute("SELECT value FROM catalog_state WHERE key = 'vectors'").fetchone()
    except sqlite3.OperationalError:
        return None
    return int(row[0]) if row else None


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


def build(conn: sqlite3.Connection, db_path: Path, column: str) -> Path | None:
    """Write every embedding of one column to its sidecar, streaming.

    Streamed on purpose: collecting the rows first would need the whole column
    in memory, which is the cost this exists to remove. Read inside one
    transaction, so the version written is the version of the rows read.
    """
    path = sidecar_path(db_path, column)
    temporary = path.with_suffix(".vec.tmp")
    opened = not conn.in_transaction
    if opened:
        conn.execute("BEGIN")
    try:
        version = vectors_version(conn)
        if version is None:
            return None
        width = dominant_width(conn, column)
        ids: list[int] = []
        flags = bytearray()
        with temporary.open("wb") as handle:
            handle.write(b"\0" * _HEADER_DTYPE.itemsize)
            for row_id, blob in conn.execute(
                f"SELECT media_id, {column} FROM media_vectors"  # noqa: S608
                f" WHERE {SELECTOR} IS NOT NULL ORDER BY media_id"
            ):
                vector = as_vector(blob, width)
                flags.append(vector is not None)
                if vector is None:
                    # Absent here, malformed, or left by an older model: a zero row
                    # keeps this file the same length and order as every other
                    # sidecar, which is what lets one position mean one item
                    # across all of them.
                    vector = np.zeros(width or 1, dtype=np.float32)
                handle.write(vector.tobytes())
                ids.append(int(row_id))
            handle.write(np.asarray(ids, dtype=_ID_DTYPE).tobytes())
            handle.write(bytes(flags))
    finally:
        if opened:
            conn.execute("COMMIT")
    if not ids:
        temporary.unlink(missing_ok=True)
        return None

    header = np.zeros(1, dtype=_HEADER_DTYPE)
    header[0] = (_MAGIC, len(ids), width or 1, version)
    with temporary.open("r+b") as handle:
        handle.write(header.tobytes())
    # Renamed at the end so a reader never sees a half-written map.
    temporary.replace(path)
    return path


def open_map(
    conn: sqlite3.Connection, db_path: Path, column: str, *, rebuild: bool = True
) -> np.ndarray | None:
    """The column as a read-only memory map, built or rebuilt if it disagrees.

    Returns None when there is nothing to map, so callers fall back to reading
    the column themselves rather than serving an empty matrix.
    """
    path = sidecar_path(db_path, column)
    version = vectors_version(conn)
    if version is None:
        return None
    header = _header(path, version)
    if header is None:
        if not rebuild or build(conn, db_path, column) is None:
            return None
        header = _header(path, vectors_version(conn))
        if header is None:
            return None
    mapped = np.memmap(
        path,
        dtype=np.float32,
        mode="r",
        offset=_HEADER_DTYPE.itemsize,
        shape=(int(header["count"]), int(header["width"])),
    )
    _advise_random(mapped)
    return mapped


def refresh(db_path: Path) -> None:
    """Bring both sidecars up to date with the catalogue, rebuilding only a stale one.

    What used to be a FAISS index rebuild after indexing: search reads the
    sidecars, so they are what has to follow the vectors. Doing it here, when
    the vectors change, spares the next start the rebuild.
    """
    if not Path(db_path).exists():
        return
    conn = sqlite3.connect(db_path)
    try:
        for column in ("embedding", "desc_embedding"):
            open_map(conn, Path(db_path), column)
    finally:
        conn.close()


def mapped_ids(db_path: Path, column: str) -> np.ndarray:
    """The catalogue id of each row of a sidecar, in its order (mapped, not read)."""
    path = sidecar_path(db_path, column)
    header = np.fromfile(path, dtype=_HEADER_DTYPE, count=1)[0]
    count, width = int(header["count"]), int(header["width"])
    return np.memmap(
        path, dtype=_ID_DTYPE, mode="r", offset=_HEADER_DTYPE.itemsize + count * width * 4, shape=(count,)
    )


def mapped_valid(db_path: Path, column: str) -> np.ndarray:
    """Per sidecar row, whether it holds a vector rather than a zero filler."""
    path = sidecar_path(db_path, column)
    header = np.fromfile(path, dtype=_HEADER_DTYPE, count=1)[0]
    count, width = int(header["count"]), int(header["width"])
    offset = _HEADER_DTYPE.itemsize + count * (width * 4 + _ID_DTYPE.itemsize)
    return np.fromfile(path, dtype=_FLAG_DTYPE, count=count, offset=offset).astype(bool)


def _header(path: Path, version: int | None) -> np.void | None:
    """The file's header when it describes this version of the catalogue, else None.

    A mismatch costs a rebuild, never a wrong answer, because the file is
    derived data.
    """
    if version is None or not path.is_file():
        return None
    try:
        header = np.fromfile(path, dtype=_HEADER_DTYPE, count=1)
    except (OSError, ValueError):
        return None
    if not len(header) or bytes(header[0]["magic"]) != _MAGIC:
        return None
    stored = header[0]
    if int(stored["version"]) != version:
        return None
    count, width = int(stored["count"]), int(stored["width"])
    body = path.stat().st_size - _HEADER_DTYPE.itemsize
    row = width * 4 + _ID_DTYPE.itemsize + _FLAG_DTYPE.itemsize
    return stored if body == count * row else None
