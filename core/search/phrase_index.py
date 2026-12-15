"""What Iris's annotations mean, as vectors beside the catalogue: the search by meaning.

Each item's annotation is kept as one small vector of its whole text
(core/phrase_encoder), so that "carinha sorrindo" finds "a smiley face", which
no word of the query does. Only the annotation: the words written on the image
and the tags are the word search's (core/text_index).

Vectors are stored as int8, 384 bytes an item, in ``annotation_phrases`` in
SQLite as the durable source of truth: written beside ``media`` and
``media_vectors``, they would mark the item as changed and make every reader of
the catalogue follow it. For file-backed catalogues, :func:`search` mirrors
them into a derived memory-mapped sidecar (``<db>.phrases.vec``) with
precomputed inverse norms and—for large high-dimensional catalogues—an exact
orthogonal PCA-48 int8 summary with a Cauchy-Schwarz residual bound so queries
skip items that cannot reach ``floor`` without touching their full vectors.
Small mutations update the sidecar in place via ``phrase_deltas``; missing or
stale sidecars are rebuilt transparently from SQLite.

Work comes from a queue filled by plain triggers (a new item, a changed
annotation), as the translations' does, so finding it never reads the library.
The tables appear the first time a catalogue is indexed (:func:`ensure`): an
instance that never turns this on has none of it.

A utility: it imports nothing of Iris. Callers pass the encoder and what reads
the sentence out of an annotation.
"""
from __future__ import annotations

import contextlib
import ctypes
import mmap
import os
import secrets
import sqlite3
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

TABLE = "annotation_phrases"
QUEUE = "phrase_queue"
# One row: the model the vectors are of, whether the first pass is over, and
# a token identifying this table generation for the derived sidecar.
STATE = "phrase_state"
# Append-only log of media_ids mutated in annotation_phrases, so the derived
# sidecar can apply small edits in place without scanning SQLite.
DELTAS = "phrase_deltas"
# Items encoded per transaction.
BATCH = 32
_READ = 8192
_SCAN_ROWS = 16384
# Cosine below which an annotation is not about the query. Measured on invented
# annotations (scripts/phrase_quality.py): at CLOSE nearly nine right answers in
# ten stay and nine searches in ten with no answer show nothing; ABOUT is for who
# asked for the annotations and prefers a doubtful answer to none.
CLOSE = 0.40
ABOUT = 0.30

_SIDECAR_MAGIC = b"IRISPHR1"
_HEADER_DTYPE = np.dtype([
    ("magic", "S8"),
    ("count", "<i8"),
    ("capacity", "<i8"),
    ("width", "<i8"),
    ("summary_dims", "<i8"),
    ("seq", "<i8"),
    ("token", "<i8"),
    ("dead", "<i8"),
    ("reserved", "<i8"),
])
_ID_DTYPE = np.dtype("<i8")
_FLOAT_DTYPE = np.dtype("<f4")
_INT8_DTYPE = np.dtype("i1")
_MIN_CAPACITY = 1024
_GROWTH = 1.5
_DEAD_SHARE = 0.25
_SUMMARY_MIN_ROWS = 1024
_SUMMARY_MIN_WIDTH = 65
_SUMMARY_MAX_DIMS = 48
_TRAIN_ROWS = 4096
_MADV_RANDOM = 1

_TRIGGERS = {
    f"{QUEUE}_insert": (
        "AFTER INSERT ON media WHEN COALESCE(new.descricao_ia, '') <> ''",
        f"INSERT OR IGNORE INTO {QUEUE} (media_id) VALUES (new.id);",
    ),
    f"{QUEUE}_annotation": (
        "AFTER UPDATE OF descricao_ia ON media WHEN old.descricao_ia IS NOT new.descricao_ia",
        f"INSERT OR IGNORE INTO {QUEUE} (media_id) VALUES (new.id);",
    ),
    f"{QUEUE}_delete": (
        "AFTER DELETE ON media",
        f"DELETE FROM {TABLE} WHERE media_id = old.id; DELETE FROM {QUEUE} WHERE media_id = old.id;",
    ),
}

_DELTA_TRIGGERS = {
    f"{DELTAS}_insert": (
        f"AFTER INSERT ON {TABLE}",
        f"INSERT INTO {DELTAS} (media_id) VALUES (new.media_id);",
    ),
    f"{DELTAS}_update": (
        f"AFTER UPDATE ON {TABLE}",
        f"INSERT INTO {DELTAS} (media_id) VALUES (new.media_id);",
    ),
    f"{DELTAS}_delete": (
        f"AFTER DELETE ON {TABLE}",
        f"INSERT INTO {DELTAS} (media_id) VALUES (old.media_id);",
    ),
}


def sidecar_path(db_path: Path) -> Path:
    return db_path.with_name(f"{db_path.stem}.phrases.vec")


def _lock_path(db_path: Path) -> Path:
    return db_path.with_name(f"{db_path.stem}.phrases.vec.lock")


def _db_file_path(conn: sqlite3.Connection) -> Path | None:
    try:
        for _seq, name, filename in conn.execute("PRAGMA database_list"):
            if name == "main" and filename:
                return Path(filename)
    except sqlite3.Error:
        return None
    return None


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))  # noqa: S608


def _new_token() -> int:
    return secrets.randbits(62) + 1


def _ensure_delta_tracking(conn: sqlite3.Connection) -> bool:
    """Add phrase_deltas and phrase_state.token to an existing index without re-encoding."""
    if not _has_table(conn, STATE):
        return False
    need_token = not _has_column(conn, STATE, "token")
    need_deltas = not _has_table(conn, DELTAS)
    marks = ", ".join("?" * len(_DELTA_TRIGGERS))
    triggers = conn.execute(
        f"SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' AND name IN ({marks})",  # noqa: S608
        tuple(_DELTA_TRIGGERS),
    ).fetchone()[0]
    if not need_token and not need_deltas and triggers == len(_DELTA_TRIGGERS):
        return True
    try:
        with conn:
            if need_token:
                conn.execute(f"ALTER TABLE {STATE} ADD COLUMN token INTEGER NOT NULL DEFAULT 0")  # noqa: S608
                conn.execute(f"UPDATE {STATE} SET token = ? WHERE token = 0", (_new_token(),))  # noqa: S608
            if need_deltas:
                conn.execute(f"CREATE TABLE IF NOT EXISTS {DELTAS} (seq INTEGER PRIMARY KEY AUTOINCREMENT, media_id INTEGER NOT NULL)")  # noqa: S608
            for name, (event, body) in _DELTA_TRIGGERS.items():
                conn.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {event} BEGIN {body} END")
        return True
    except sqlite3.OperationalError:
        # Read-only connection: caller falls back to SQLite scan.
        return False


def _complete(conn: sqlite3.Connection, model: str) -> bool:
    """Whether the tables and every trigger are there, and the vectors are ``model``'s."""
    if not _has_table(conn, STATE):
        return False
    marks = ", ".join("?" * len(_TRIGGERS))
    triggers = conn.execute(
        f"SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' AND name IN ({marks})", tuple(_TRIGGERS)  # noqa: S608
    ).fetchone()[0]
    row = conn.execute(f"SELECT model FROM {STATE}").fetchone()
    return triggers == len(_TRIGGERS) and row is not None and row[0] == model


def ensure(conn: sqlite3.Connection, model: str) -> None:
    """Create the tables and queue the annotated items, once per ``model``. Idempotent.

    Vectors of another model cannot be compared with this one's queries, and a
    missing trigger means changes nobody queued: either starts over.
    """
    if _complete(conn, model):
        _ensure_delta_tracking(conn)
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for name in (*_TRIGGERS, *_DELTA_TRIGGERS):
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        for table in (TABLE, QUEUE, STATE, DELTAS):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute(f"CREATE TABLE {TABLE} (media_id INTEGER PRIMARY KEY, vector BLOB NOT NULL)")
        conn.execute(f"CREATE TABLE {QUEUE} (media_id INTEGER PRIMARY KEY)")
        conn.execute(
            f"CREATE TABLE {STATE} (model TEXT NOT NULL, filled INTEGER NOT NULL DEFAULT 0,"
            " token INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute(f"CREATE TABLE {DELTAS} (seq INTEGER PRIMARY KEY AUTOINCREMENT, media_id INTEGER NOT NULL)")
        conn.execute(f"INSERT INTO {STATE} (model, token) VALUES (?, ?)", (model, _new_token()))
        for name, (event, body) in (*_TRIGGERS.items(), *_DELTA_TRIGGERS.items()):
            conn.execute(f"CREATE TRIGGER {name} {event} BEGIN {body} END")
        conn.execute(
            f"INSERT INTO {QUEUE} (media_id) SELECT id FROM media WHERE COALESCE(descricao_ia, '') <> ''"  # noqa: S608
        )


def ready(conn: sqlite3.Connection, model: str) -> bool:
    """Whether the whole library was encoded once: before that, a search would miss most of it."""
    if not _has_table(conn, STATE):
        return False
    row = conn.execute(f"SELECT model, filled FROM {STATE}").fetchone()
    return row is not None and row[0] == model and bool(row[1])


def progress(conn: sqlite3.Connection) -> tuple[int, int]:
    """Annotations encoded, and items waiting."""
    if not _has_table(conn, STATE):
        return 0, 0
    return (int(conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]),  # noqa: S608
            int(conn.execute(f"SELECT COUNT(*) FROM {QUEUE}").fetchone()[0]))  # noqa: S608


def to_bytes(vector: np.ndarray) -> bytes:
    """A vector as int8, its largest component at 127; the length is worked out when read."""
    largest = float(np.abs(vector).max())
    if largest <= 0:
        raise ValueError("a null vector has no direction to store")
    return np.round(vector * (127.0 / largest)).astype(np.int8).tobytes()


def index_batch(
    conn: sqlite3.Connection,
    encode: Callable[[Sequence[str]], np.ndarray],
    sentence_of: Callable[[str | None], str],
    limit: int = BATCH,
) -> int:
    """Encode up to ``limit`` queued annotations; return how many items it looked at.

    An annotation changed while it was being encoded stays queued. An item
    whose annotation says nothing (or no longer does) keeps no vector.
    """
    _ensure_delta_tracking(conn)
    rows = conn.execute(
        f"SELECT q.media_id, m.descricao_ia FROM {QUEUE} q LEFT JOIN media m ON m.id = q.media_id"  # noqa: S608
        " ORDER BY q.media_id LIMIT ?", (limit,),
    ).fetchall()
    if not rows:
        conn.execute(f"UPDATE {STATE} SET filled = 1 WHERE filled = 0")  # noqa: S608
        conn.commit()
        return 0
    sentences = [(int(media_id), annotation, sentence_of(annotation)) for media_id, annotation in rows]
    texts = list(dict.fromkeys(sentence for _, _, sentence in sentences if sentence))
    vectors = dict(zip(texts, encode(texts), strict=True)) if texts else {}
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for media_id, annotation, sentence in sentences:
            current = conn.execute("SELECT descricao_ia FROM media WHERE id = ?", (media_id,)).fetchone()
            if current is not None and current[0] != annotation:
                continue
            conn.execute(f"DELETE FROM {QUEUE} WHERE media_id = ?", (media_id,))  # noqa: S608
            if current is None or not sentence:
                conn.execute(f"DELETE FROM {TABLE} WHERE media_id = ?", (media_id,))  # noqa: S608
                continue
            conn.execute(
                f"INSERT OR REPLACE INTO {TABLE} (media_id, vector) VALUES (?, ?)",  # noqa: S608
                (media_id, to_bytes(vectors[sentence])),
            )
    return len(rows)


# ── Memory-mapped sidecar & exact PCA-48 summary ────────────────────────────


@dataclass(frozen=True)
class _Layout:
    capacity: int
    width: int
    summary_dims: int

    @property
    def ids(self) -> int:
        return _HEADER_DTYPE.itemsize

    @property
    def inv_norms(self) -> int:
        return self.ids + self.capacity * _ID_DTYPE.itemsize

    @property
    def vectors(self) -> int:
        return self.inv_norms + self.capacity * _FLOAT_DTYPE.itemsize

    @property
    def rot(self) -> int:
        return self.vectors + self.capacity * self.width * _INT8_DTYPE.itemsize

    @property
    def head(self) -> int:
        return self.rot + self.summary_dims * self.width * _FLOAT_DTYPE.itemsize

    @property
    def head_scale(self) -> int:
        return self.head + self.capacity * self.summary_dims * _INT8_DTYPE.itemsize

    @property
    def tail_norm(self) -> int:
        return self.head_scale + self.capacity * _FLOAT_DTYPE.itemsize

    @property
    def head_err(self) -> int:
        return self.tail_norm + self.capacity * _FLOAT_DTYPE.itemsize

    @property
    def size(self) -> int:
        if self.summary_dims <= 0:
            return self.rot
        return self.head_err + self.capacity * _FLOAT_DTYPE.itemsize


def _advise_random(array: np.ndarray) -> None:
    """Tell the kernel not to read ahead on sparse candidate verification."""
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


@contextlib.contextmanager
def _locked(db_path: Path, *, exclusive: bool) -> Iterator[None]:
    try:
        import fcntl
    except ImportError:  # pragma: no cover - not on POSIX
        yield
        return
    try:
        handle = _lock_path(db_path).open("a+b")
    except OSError:
        yield
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def _read_header(path: Path) -> np.void | None:
    if not path.is_file():
        return None
    try:
        header = np.fromfile(path, dtype=_HEADER_DTYPE, count=1)
        size = path.stat().st_size
    except (OSError, ValueError):
        return None
    if not len(header) or bytes(header[0]["magic"]) != _SIDECAR_MAGIC:
        return None
    stored = header[0]
    count = int(stored["count"])
    capacity = int(stored["capacity"])
    width = int(stored["width"])
    summary_dims = int(stored["summary_dims"])
    if not (0 <= count <= capacity and width > 0 and 0 <= summary_dims <= width):
        return None
    return stored if size == _Layout(capacity, width, summary_dims).size else None


def _write_header(
    path: Path,
    *,
    count: int,
    capacity: int,
    width: int,
    summary_dims: int,
    seq: int,
    token: int,
    dead: int,
) -> None:
    header = np.zeros(1, dtype=_HEADER_DTYPE)
    header[0] = (_SIDECAR_MAGIC, count, capacity, width, summary_dims, seq, token, dead, 0)
    with path.open("r+b") as handle:
        handle.write(header.tobytes())


def _project_rows(
    vectors: np.ndarray,
    inv_norms: np.ndarray,
    rot: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Quantize projections onto orthonormal ``rot`` and compute exact residual + error bounds."""
    units = vectors.astype(np.float32) * inv_norms[:, None]
    proj = units @ rot.T
    proj_norm2 = np.einsum("ij,ij->i", proj, proj)
    tail_norm = np.sqrt(np.maximum(0.0, 1.0 - proj_norm2)).astype(np.float32)
    max_abs = np.maximum(np.abs(proj).max(axis=1), 1e-12).astype(np.float32)
    head = np.round(proj * (127.0 / max_abs[:, None])).astype(np.int8)
    head_scale = (max_abs / 127.0).astype(np.float32)
    head_err = np.linalg.norm(proj - head.astype(np.float32) * head_scale[:, None], axis=1).astype(np.float32)
    return head, head_scale, tail_norm, head_err


def _current_state(conn: sqlite3.Connection) -> tuple[int, int] | None:
    """Return ``(token, max_delta_seq)`` or None if delta tracking is unavailable."""
    if not _has_table(conn, STATE):
        return None
    if not _has_column(conn, STATE, "token") or not _has_table(conn, DELTAS):
        if not _ensure_delta_tracking(conn):
            return None
    row = conn.execute(f"SELECT token FROM {STATE}").fetchone()  # noqa: S608
    if row is None:
        return None
    token = int(row[0])
    if token == 0:
        try:
            with conn:
                token = _new_token()
                conn.execute(f"UPDATE {STATE} SET token = ? WHERE token = 0", (token,))  # noqa: S608
        except sqlite3.OperationalError:
            return None
    seq_row = conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {DELTAS}").fetchone()  # noqa: S608
    return token, int(seq_row[0])


def _summary_dims_for(count: int, width: int) -> int:
    if count >= _SUMMARY_MIN_ROWS and width >= _SUMMARY_MIN_WIDTH:
        return min(_SUMMARY_MAX_DIMS, width // 4)
    return 0


def _build_sidecar(conn: sqlite3.Connection, db_path: Path, token: int, seq: int) -> Path | None:
    """Build ``<db>.phrases.vec`` atomically from ``annotation_phrases``."""
    first = conn.execute(f"SELECT LENGTH(vector) FROM {TABLE} LIMIT 1").fetchone()  # noqa: S608
    path = sidecar_path(db_path)
    if first is None or not first[0]:
        path.unlink(missing_ok=True)
        return None
    width = int(first[0])
    count = int(conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0])  # noqa: S608
    if count <= 0:
        path.unlink(missing_ok=True)
        return None

    capacity = max(_MIN_CAPACITY, int(count * _GROWTH))
    summary_dims = _summary_dims_for(count, width)
    layout = _Layout(capacity, width, summary_dims)
    temporary = path.with_suffix(".vec.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.truncate(layout.size)

        ids_map = np.memmap(temporary, dtype=_ID_DTYPE, mode="r+", offset=layout.ids, shape=(capacity,))
        inv_map = np.memmap(temporary, dtype=_FLOAT_DTYPE, mode="r+", offset=layout.inv_norms, shape=(capacity,))
        vec_map = np.memmap(temporary, dtype=_INT8_DTYPE, mode="r+", offset=layout.vectors, shape=(capacity, width))

        written = 0
        cursor = conn.execute(f"SELECT media_id, vector FROM {TABLE} ORDER BY media_id")  # noqa: S608
        while rows := cursor.fetchmany(_READ):
            valid_rows = [(int(mid), blob) for mid, blob in rows if blob and len(blob) == width]
            if not valid_rows:
                continue
            n = len(valid_rows)
            if written + n > capacity:
                break
            chunk_ids = np.fromiter((mid for mid, _ in valid_rows), dtype=_ID_DTYPE, count=n)
            chunk_vecs = np.frombuffer(b"".join(blob for _, blob in valid_rows), dtype=_INT8_DTYPE).reshape(n, width)
            norms = np.sqrt(np.einsum("ij,ij->i", chunk_vecs.astype(np.float32), chunk_vecs.astype(np.float32)))
            inv = np.where(norms > 0, 1.0 / np.maximum(norms, 1e-12), 0.0).astype(np.float32)
            ids_map[written : written + n] = chunk_ids
            inv_map[written : written + n] = inv
            vec_map[written : written + n] = chunk_vecs
            written += n

        if written == 0:
            del ids_map, inv_map, vec_map
            temporary.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            return None

        if summary_dims > 0:
            step = max(1, written // _TRAIN_ROWS)
            sample_idx = np.arange(0, written, step, dtype=np.int64)[:_TRAIN_ROWS]
            sample_units = vec_map[sample_idx].astype(np.float32) * inv_map[sample_idx, None]
            _u, _s, vt = np.linalg.svd(sample_units, full_matrices=False)
            rot = np.ascontiguousarray(vt[:summary_dims], dtype=_FLOAT_DTYPE)
            del sample_units

            rot_map = np.memmap(
                temporary, dtype=_FLOAT_DTYPE, mode="r+", offset=layout.rot, shape=(summary_dims, width)
            )
            head_map = np.memmap(
                temporary, dtype=_INT8_DTYPE, mode="r+", offset=layout.head, shape=(capacity, summary_dims)
            )
            scale_map = np.memmap(
                temporary, dtype=_FLOAT_DTYPE, mode="r+", offset=layout.head_scale, shape=(capacity,)
            )
            tail_map = np.memmap(
                temporary, dtype=_FLOAT_DTYPE, mode="r+", offset=layout.tail_norm, shape=(capacity,)
            )
            err_map = np.memmap(
                temporary, dtype=_FLOAT_DTYPE, mode="r+", offset=layout.head_err, shape=(capacity,)
            )
            rot_map[:] = rot
            for start in range(0, written, _SCAN_ROWS):
                end = min(start + _SCAN_ROWS, written)
                head, head_scale, tail_norm, head_err = _project_rows(
                    vec_map[start:end], inv_map[start:end], rot
                )
                head_map[start:end] = head
                scale_map[start:end] = head_scale
                tail_map[start:end] = tail_norm
                err_map[start:end] = head_err
            rot_map.flush()
            head_map.flush()
            scale_map.flush()
            tail_map.flush()
            err_map.flush()
            del rot_map, head_map, scale_map, tail_map, err_map

        ids_map.flush()
        inv_map.flush()
        vec_map.flush()
        del ids_map, inv_map, vec_map

        _write_header(
            temporary,
            count=written,
            capacity=capacity,
            width=width,
            summary_dims=summary_dims,
            seq=seq,
            token=token,
            dead=0,
        )
        os.replace(temporary, path)
        return path
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _apply_deltas(
    conn: sqlite3.Connection,
    path: Path,
    header: np.void,
    token: int,
    seq: int,
) -> bool:
    """Apply small ``phrase_deltas`` updates in place; return False if a full rebuild is better."""
    count = int(header["count"])
    capacity = int(header["capacity"])
    width = int(header["width"])
    summary_dims = int(header["summary_dims"])
    dead = int(header["dead"])
    prev_seq = int(header["seq"])

    if summary_dims == 0 and count >= _SUMMARY_MIN_ROWS and width >= _SUMMARY_MIN_WIDTH:
        return False

    changed_ids = [
        int(row[0])
        for row in conn.execute(
            f"SELECT DISTINCT media_id FROM {DELTAS} WHERE seq > ? AND seq <= ?",  # noqa: S608
            (prev_seq, seq),
        )
    ]
    if not changed_ids:
        _write_header(
            path,
            count=count,
            capacity=capacity,
            width=width,
            summary_dims=summary_dims,
            seq=seq,
            token=token,
            dead=dead,
        )
        return True

    if len(changed_ids) > max(256, count // 8):
        return False

    current_blobs: dict[int, bytes] = {}
    for start in range(0, len(changed_ids), 500):
        chunk = changed_ids[start : start + 500]
        marks = ",".join("?" * len(chunk))
        for mid, blob in conn.execute(
            f"SELECT media_id, vector FROM {TABLE} WHERE media_id IN ({marks})",  # noqa: S608
            chunk,
        ):
            if blob and len(blob) != width:
                return False
            if blob:
                current_blobs[int(mid)] = blob

    layout = _Layout(capacity, width, summary_dims)
    ids_map = np.memmap(path, dtype=_ID_DTYPE, mode="r+", offset=layout.ids, shape=(capacity,))
    inv_map = np.memmap(path, dtype=_FLOAT_DTYPE, mode="r+", offset=layout.inv_norms, shape=(capacity,))
    vec_map = np.memmap(path, dtype=_INT8_DTYPE, mode="r+", offset=layout.vectors, shape=(capacity, width))

    live_ids = np.asarray(ids_map[:count])
    changed_arr = np.asarray(changed_ids, dtype=_ID_DTYPE)
    matches = np.flatnonzero(np.isin(live_ids, changed_arr))
    pos_by_id = {int(live_ids[idx]): int(idx) for idx in matches}

    new_ids = [mid for mid in changed_ids if mid in current_blobs and mid not in pos_by_id]
    deleted_ids = [mid for mid in changed_ids if mid not in current_blobs and mid in pos_by_id]
    if count + len(new_ids) > capacity:
        return False
    if (dead + len(deleted_ids)) > max(64, int(capacity * _DEAD_SHARE)):
        return False
    if summary_dims == 0 and (count + len(new_ids)) >= _SUMMARY_MIN_ROWS and width >= _SUMMARY_MIN_WIDTH:
        return False

    rot = None
    head_map = scale_map = tail_map = err_map = None
    if summary_dims > 0:
        rot = np.fromfile(
            path, dtype=_FLOAT_DTYPE, count=summary_dims * width, offset=layout.rot
        ).reshape(summary_dims, width)
        head_map = np.memmap(
            path, dtype=_INT8_DTYPE, mode="r+", offset=layout.head, shape=(capacity, summary_dims)
        )
        scale_map = np.memmap(
            path, dtype=_FLOAT_DTYPE, mode="r+", offset=layout.head_scale, shape=(capacity,)
        )
        tail_map = np.memmap(
            path, dtype=_FLOAT_DTYPE, mode="r+", offset=layout.tail_norm, shape=(capacity,)
        )
        err_map = np.memmap(
            path, dtype=_FLOAT_DTYPE, mode="r+", offset=layout.head_err, shape=(capacity,)
        )

    for mid in deleted_ids:
        pos = pos_by_id[mid]
        ids_map[pos] = -1
        inv_map[pos] = 0.0
        dead += 1

    upserts = [mid for mid in changed_ids if mid in current_blobs]
    if upserts:
        rows_vec = np.frombuffer(
            b"".join(current_blobs[mid] for mid in upserts), dtype=_INT8_DTYPE
        ).reshape(len(upserts), width)
        norms = np.sqrt(np.einsum("ij,ij->i", rows_vec.astype(np.float32), rows_vec.astype(np.float32)))
        invs = np.where(norms > 0, 1.0 / np.maximum(norms, 1e-12), 0.0).astype(np.float32)
        summary_rows = _project_rows(rows_vec, invs, rot) if rot is not None else None
        for i, mid in enumerate(upserts):
            pos = pos_by_id.get(mid)
            if pos is None:
                pos = count
                count += 1
            ids_map[pos] = mid
            inv_map[pos] = invs[i]
            vec_map[pos] = rows_vec[i]
            if summary_rows is not None:
                head_map[pos] = summary_rows[0][i]
                scale_map[pos] = summary_rows[1][i]
                tail_map[pos] = summary_rows[2][i]
                err_map[pos] = summary_rows[3][i]

    ids_map.flush()
    inv_map.flush()
    vec_map.flush()
    if head_map is not None:
        head_map.flush()
        scale_map.flush()
        tail_map.flush()
        err_map.flush()

    _write_header(
        path,
        count=count,
        capacity=capacity,
        width=width,
        summary_dims=summary_dims,
        seq=seq,
        token=token,
        dead=dead,
    )
    return True


def _ensure_sidecar(conn: sqlite3.Connection, db_path: Path, token: int, seq: int) -> tuple[Path, np.void] | None:
    """Ensure ``<db>.phrases.vec`` matches ``(token, seq)``; return ``(path, header)`` or None if empty."""
    path = sidecar_path(db_path)
    with _locked(db_path, exclusive=False):
        header = _read_header(path)
        if header is not None and int(header["token"]) == token and int(header["seq"]) == seq:
            return path, header

    with _locked(db_path, exclusive=True):
        header = _read_header(path)
        if header is not None and int(header["token"]) == token and int(header["seq"]) == seq:
            return path, header
        if (
            header is not None
            and int(header["token"]) == token
            and int(header["seq"]) < seq
            and _apply_deltas(conn, path, header, token, seq)
        ):
            updated = _read_header(path)
            if updated is not None:
                return path, updated
        built = _build_sidecar(conn, db_path, token, seq)
        if built is None:
            return None
        fresh = _read_header(built)
        return (built, fresh) if fresh is not None else None


def _search_sidecar(
    path: Path,
    header: np.void,
    query: np.ndarray,
    floor: float,
    allowed_ids: Collection[int] | None = None,
) -> list[tuple[int, float]]:
    count = int(header["count"])
    capacity = int(header["capacity"])
    width = int(header["width"])
    summary_dims = int(header["summary_dims"])
    if count == 0 or query.size != width:
        return []
    if allowed_ids is not None and not allowed_ids:
        return []

    layout = _Layout(capacity, width, summary_dims)
    ids = np.memmap(path, dtype=_ID_DTYPE, mode="r", offset=layout.ids, shape=(capacity,))[:count]
    inv_norms = np.memmap(path, dtype=_FLOAT_DTYPE, mode="r", offset=layout.inv_norms, shape=(capacity,))[:count]
    vectors = np.memmap(path, dtype=_INT8_DTYPE, mode="r", offset=layout.vectors, shape=(capacity, width))[:count]

    allowed_sorted: np.ndarray | None = None
    if allowed_ids is not None:
        allowed_sorted = np.sort(np.fromiter((int(x) for x in allowed_ids), dtype=np.int64, count=len(allowed_ids)))

    def _chunk_mask(start: int, end: int) -> np.ndarray:
        alive = inv_norms[start:end] > 0
        if allowed_sorted is None or not alive.any():
            return alive
        chunk_ids = ids[start:end]
        pos = np.searchsorted(allowed_sorted, chunk_ids)
        in_bounds = pos < allowed_sorted.size
        matched = np.zeros(end - start, dtype=bool)
        if in_bounds.any():
            matched[in_bounds] = allowed_sorted[pos[in_bounds]] == chunk_ids[in_bounds]
        return alive & matched

    found_ids: list[np.ndarray] = []
    found_scores: list[np.ndarray] = []

    if summary_dims > 0:
        _advise_random(vectors)
        q_norm = float(np.linalg.norm(query))
        if q_norm <= 0:
            return []
        q_unit = (query / q_norm).astype(np.float32)
        rot = np.memmap(
            path, dtype=_FLOAT_DTYPE, mode="r", offset=layout.rot, shape=(summary_dims, width)
        )
        head = np.memmap(
            path, dtype=_INT8_DTYPE, mode="r", offset=layout.head, shape=(capacity, summary_dims)
        )[:count]
        head_scale = np.memmap(
            path, dtype=_FLOAT_DTYPE, mode="r", offset=layout.head_scale, shape=(capacity,)
        )[:count]
        tail_norm = np.memmap(
            path, dtype=_FLOAT_DTYPE, mode="r", offset=layout.tail_norm, shape=(capacity,)
        )[:count]
        head_err = np.memmap(
            path, dtype=_FLOAT_DTYPE, mode="r", offset=layout.head_err, shape=(capacity,)
        )[:count]

        q_head = rot @ q_unit
        q_head_norm = float(np.linalg.norm(q_head))
        q_tail_norm = float(np.sqrt(max(0.0, 1.0 - float(q_head @ q_head))))
        bound_floor = floor - 1e-5

        cand_chunks: list[np.ndarray] = []
        for start in range(0, count, _SCAN_ROWS):
            end = min(start + _SCAN_ROWS, count)
            alive = _chunk_mask(start, end)
            if not alive.any():
                continue
            if allowed_sorted is not None:
                sel = np.flatnonzero(alive)
                idx = sel + start
                ub = (
                    (head[idx].astype(np.float32) @ q_head) * head_scale[idx]
                    + tail_norm[idx] * q_tail_norm
                    + head_err[idx] * q_head_norm
                ) * q_norm
                near = np.flatnonzero(ub >= bound_floor)
                if near.size:
                    cand_chunks.append(idx[near])
            else:
                ub = (
                    (head[start:end].astype(np.float32) @ q_head) * head_scale[start:end]
                    + tail_norm[start:end] * q_tail_norm
                    + head_err[start:end] * q_head_norm
                ) * q_norm
                near = np.flatnonzero(alive & (ub >= bound_floor))
                if near.size:
                    cand_chunks.append(near + start)

        if not cand_chunks:
            return []
        candidates = np.concatenate(cand_chunks)
        for start in range(0, len(candidates), _SCAN_ROWS):
            idx = candidates[start : start + _SCAN_ROWS]
            scores = (vectors[idx].astype(np.float32) @ query) * inv_norms[idx]
            near = np.flatnonzero(scores >= floor)
            if near.size:
                found_ids.append(np.asarray(ids[idx[near]], dtype=np.int64))
                found_scores.append(scores[near])
    else:
        for start in range(0, count, _SCAN_ROWS):
            end = min(start + _SCAN_ROWS, count)
            alive = _chunk_mask(start, end)
            if not alive.any():
                continue
            if allowed_sorted is not None:
                idx = np.flatnonzero(alive) + start
                scores = (vectors[idx].astype(np.float32) @ query) * inv_norms[idx]
                near = np.flatnonzero(scores >= floor)
                if near.size:
                    found_ids.append(np.asarray(ids[idx[near]], dtype=np.int64))
                    found_scores.append(scores[near])
            else:
                inv = inv_norms[start:end]
                scores = (vectors[start:end].astype(np.float32) @ query) * inv
                near = np.flatnonzero(alive & (scores >= floor))
                if near.size:
                    found_ids.append(np.asarray(ids[start + near], dtype=np.int64))
                    found_scores.append(scores[near])

    if not found_ids:
        return []
    all_ids, all_scores = np.concatenate(found_ids), np.concatenate(found_scores)
    order = np.lexsort((all_ids, -all_scores))
    return [(int(all_ids[i]), float(all_scores[i])) for i in order]


def _search_sqlite(
    conn: sqlite3.Connection,
    query: np.ndarray,
    floor: float,
    allowed_ids: Collection[int] | None = None,
) -> list[tuple[int, float]]:
    if allowed_ids is not None and not allowed_ids:
        return []
    found_ids: list[np.ndarray] = []
    found_scores: list[np.ndarray] = []

    def _score_rows(rows: list[tuple[int, bytes]]) -> None:
        if not rows:
            return
        vectors = np.frombuffer(b"".join(row[1] for row in rows), dtype=np.int8)
        vectors = vectors.reshape(len(rows), query.size).astype(np.float32)
        scores = (vectors @ query) / np.sqrt(np.einsum("ij,ij->i", vectors, vectors))
        near = np.flatnonzero(scores >= floor)
        if near.size:
            found_ids.append(np.array([rows[i][0] for i in near], dtype=np.int64))
            found_scores.append(scores[near])

    if allowed_ids is not None:
        id_list = [int(x) for x in allowed_ids]
        chunk_size = 900
        for start in range(0, len(id_list), chunk_size):
            batch = id_list[start : start + chunk_size]
            placeholders = ",".join("?" * len(batch))
            rows = conn.execute(
                f"SELECT media_id, vector FROM {TABLE} WHERE media_id IN ({placeholders})",  # noqa: S608
                batch,
            ).fetchall()
            _score_rows(rows)
    else:
        cursor = conn.execute(f"SELECT media_id, vector FROM {TABLE}")  # noqa: S608
        while rows := cursor.fetchmany(_READ):
            _score_rows(rows)
    if not found_ids:
        return []
    ids, scores = np.concatenate(found_ids), np.concatenate(found_scores)
    order = np.lexsort((ids, -scores))
    return [(int(ids[i]), float(scores[i])) for i in order]


def search(
    conn: sqlite3.Connection,
    query: np.ndarray,
    floor: float,
    allowed_ids: Collection[int] | None = None,
) -> list[tuple[int, float]]:
    """Items whose annotation is at least ``floor`` close to ``query`` (a unit vector), closest first.

    When ``allowed_ids`` is given, only those media ids are scored instead of the whole library.
    """
    if not _has_table(conn, STATE):
        return []
    if allowed_ids is not None and not allowed_ids:
        return []
    query = np.asarray(query, dtype=np.float32).reshape(-1)
    db_path = _db_file_path(conn)
    if db_path is not None and not conn.in_transaction:
        state = _current_state(conn)
        if state is not None:
            token, seq = state
            try:
                ensured = _ensure_sidecar(conn, db_path, token, seq)
            except OSError:
                ensured = None
            else:
                if ensured is None:
                    return []
                path, header = ensured
                with _locked(db_path, exclusive=False):
                    return _search_sidecar(path, header, query, floor, allowed_ids=allowed_ids)
    return _search_sqlite(conn, query, floor, allowed_ids=allowed_ids)
