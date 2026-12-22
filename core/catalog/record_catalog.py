"""Compact, on-demand view of the searchable catalogue.

``IndexRecord`` is a useful interchange object: the web server, duplicate
review and scripts can all consume one without knowing where its fields came
from.  It is not, however, a good *resident* catalogue representation.  Even
with ``__slots__``, one Python object and its many pointers per row dominate
memory long before the vectors do.

``RecordCatalog`` keeps those fields in columns and materialises an
``IndexRecord`` only at the sequence seam.  Callers deliberately still see a
read-only sequence, so the storage change stays local to the search engine.
The engine itself can read the scalar columns directly on hot paths.
"""

from __future__ import annotations

import contextlib
import mmap
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, overload

import numpy as np

from core.catalog.record_text import TEXT_COLUMNS, TextStore
from core.library import read_cost
from core.search import text_index
from core.search.search_types import (
    AUDIO_FINGERPRINT_INDEX,
    COLD_INDEX,
    COLD_INDEX_COLUMNS,
    IndexRecord,
)

_UNRESOLVED = object()
# What LazyPaths holds for a path not looked for yet.
UNRESOLVED = _UNRESOLVED


class LazyPaths(Sequence[str | None]):
    """Each item's file path, worked out the first time it is asked for.

    Finding a file means testing where it may live (library, media folder,
    original path), a stat each. Done for every item at start, that was most
    of the time the server took to open a catalogue; a request needs only the
    paths of the items it shows. A path once found is kept, and carried over
    to the next state of the catalogue unless its item changed.
    """

    def __init__(
        self, count: int, resolve: Callable[[int], str | None], values: np.ndarray | None = None
    ) -> None:
        self._resolve = resolve
        if values is None:
            values = np.empty(count, dtype=object)
            values[:] = _UNRESOLVED
        self._values = values

    @property
    def values(self) -> np.ndarray:
        """What was found so far, ``_UNRESOLVED`` elsewhere (for :meth:`carried`)."""
        return self._values

    @staticmethod
    def unresolved(count: int) -> np.ndarray:
        values = np.empty(count, dtype=object)
        values[:] = _UNRESOLVED
        return values

    def __len__(self) -> int:
        return len(self._values)

    @overload
    def __getitem__(self, index: int) -> str | None: ...

    @overload
    def __getitem__(self, index: slice) -> list[str | None]: ...

    def __getitem__(self, index: int | slice) -> str | None | list[str | None]:
        if isinstance(index, slice):
            return [self[position] for position in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self._values)
        value = self._values[index]
        if value is _UNRESOLVED:
            value = self._values[index] = self._resolve(index)
        return value

    def peek(self, index: int) -> str | None:
        """The path of one item, found if needed but not kept.

        For a pass over every item (a scan for missing files, the thumbnail
        warm-up): keeping each path it found held a string per item, more
        than a hundred megabytes for a million, for paths no request asked for.
        """
        value = self._values[index]
        return self._resolve(index) if value is _UNRESOLVED else value


class AlignedVectors:
    """One kind of vector (image or description), one row per catalogue position.

    Rows come from two places: the sidecar, a memory map the kernel owns, and
    a small block in memory for the items that changed after the sidecar was
    written. Each position points into one of them, or into neither when the
    item has no vector. A change therefore costs its own rows: nothing is
    re-read or re-stacked, and the catalogue never needs one dense matrix in
    the process.

    It behaves like the aligned matrix it replaces for the operations callers
    use -- ``shape``, ``len``, indexing by position or by positions, ``@`` --
    and :meth:`scores` gives every position's cosine with one query in a
    single pass over the map. ``np.asarray`` gives a dense matrix: the map
    itself when the positions are exactly its rows, a copy otherwise.
    """

    def __init__(
        self,
        width: int,
        present: np.ndarray,
        *,
        base: np.ndarray | None = None,
        base_norms: np.ndarray | None = None,
        base_row: np.ndarray | None = None,
        extra: np.ndarray | None = None,
        extra_norms: np.ndarray | None = None,
        extra_row: np.ndarray | None = None,
        summary: Any = None,
    ) -> None:
        size = len(present)
        self.width = int(width)
        # The sidecar's compact copy (vector_sidecar.VectorSummary), rows
        # aligned with ``base``; None to read the vectors themselves.
        self.summary = summary if base is not None else None
        self._moment_fix: tuple[int, np.ndarray, np.ndarray] | None = None
        self.present = np.asarray(present, dtype=bool)
        self.base = base
        # Written positive by the sidecar (1 where a row holds no vector), so
        # used as they are: a floored copy would cost a pass over all of them.
        self.base_norms = base_norms
        # Which sidecar file ``base`` maps (vector_sidecar.MappedSet.identity).
        self.base_identity: tuple[int, ...] | None = None
        self.base_row = (
            np.full(size, -1, dtype=np.int64) if base_row is None else np.asarray(base_row, dtype=np.int64)
        )
        self.extra = np.zeros((0, self.width), dtype=np.float32) if extra is None else extra
        if extra_norms is None:
            extra_norms = np.linalg.norm(self.extra, axis=1) if len(self.extra) else np.zeros(0)
        self.extra_norms = np.maximum(extra_norms, 1e-12).astype(np.float32)
        self.extra_row = (
            np.full(size, -1, dtype=np.int64) if extra_row is None else np.asarray(extra_row, dtype=np.int64)
        )
        if len(self.base_row) != size or len(self.extra_row) != size:
            raise ValueError("Vector rows and catalogue positions must stay aligned.")
        # Positions served by each source, worked out once per catalogue state
        # rather than per search.
        self._base_positions = np.flatnonzero(self.base_row >= 0)
        self._base_rows = self.base_row[self._base_positions]
        self._extra_positions = np.flatnonzero(self.extra_row >= 0)
        self._extra_rows = self.extra_row[self._extra_positions]
        self._identity = (
            base is not None
            and not len(self._extra_positions)
            and len(self._base_positions) == size == base.shape[0]
            and bool(np.array_equal(self._base_rows, np.arange(size)))
        )

    @property
    def extra_positions(self) -> np.ndarray:
        """Positions whose vector is held in memory rather than mapped."""
        return self._extra_positions

    # -- the matrix-like surface -------------------------------------------------

    @property
    def shape(self) -> tuple[int, int]:
        return (len(self.present), self.width)

    @property
    def dtype(self) -> np.dtype:
        return np.dtype(np.float32)

    @property
    def ndim(self) -> int:
        return 2

    def __len__(self) -> int:
        return len(self.present)

    def __getitem__(self, index):
        if isinstance(index, (int, np.integer)):
            position = int(index)
            if position < 0:
                position += len(self)
            if not 0 <= position < len(self):
                raise IndexError("vector index out of range")
            row = int(self.base_row[position])
            if row >= 0 and self.base is not None:
                return np.asarray(self.base[row], dtype=np.float32)
            row = int(self.extra_row[position])
            if row >= 0:
                return self.extra[row]
            return np.zeros(self.width, dtype=np.float32)
        positions = np.arange(len(self))[index] if isinstance(index, slice) else np.asarray(index)
        if positions.dtype == bool:
            positions = np.flatnonzero(positions)
        return self.gather(positions.astype(np.int64, copy=False))

    def gather(self, positions: np.ndarray) -> np.ndarray:
        """The rows of these positions, as a new (len, width) matrix."""
        out = np.zeros((len(positions), self.width), dtype=np.float32)
        if not len(positions):
            return out
        rows = self.base_row[positions]
        hit = rows >= 0
        if hit.any() and self.base is not None:
            out[hit] = self._take(rows[hit])
        rows = self.extra_row[positions]
        hit = rows >= 0
        if hit.any():
            out[hit] = self.extra[rows[hit]]
        return out

    def __array__(self, dtype=None, copy=None):
        if self._identity:
            dense = self.base
        else:
            dense = self.gather(np.arange(len(self), dtype=np.int64))
        # float32 whatever the mapped rows are stored as (``dtype`` says so).
        return np.asarray(dense, dtype=np.float32 if dtype is None else dtype)

    def __matmul__(self, other):
        """Raw dot products of every position with ``other`` (width,) or (width, k)."""
        other = np.asarray(other, dtype=np.float32)
        tail = other.shape[1:] if other.ndim == 2 else ()
        out = np.zeros((len(self), *tail), dtype=np.float32)
        if self.base is not None and len(self._base_positions):
            products = self._base_product(other)
            out[self._base_positions] = products[self._base_rows]
        if len(self._extra_positions):
            out[self._extra_positions] = (self.extra @ other)[self._extra_rows]
        return out

    # -- reading the mapped rows ------------------------------------------------

    def _base_product(self, other: np.ndarray) -> np.ndarray:
        """``base @ other`` over every mapped row.

        The map is advised for random access (no read-ahead), which suits
        picking rows and starves a pass over all of them: a cold pass then
        faults in one page at a time. What is not cached is read in order
        first (read_cost.fetch); already cached, that costs nothing.
        (Copying the file into arrays instead took 3-4 s per pass where the
        mapped pass takes 0.1 s.) Rows narrower than float32 are widened a
        cache-sized block at a time (read_cost.scored_product), never the
        whole column at once.
        """
        base = self.base
        if isinstance(base, np.memmap):
            read_cost.fetch(base, 0, base.nbytes, self._costs(base)[0])
        return read_cost.scored_product(base, other)

    def _take(self, rows: np.ndarray) -> np.ndarray:
        """These mapped rows, asked of the disk together before any is read.

        Touched one by one, scattered rows are read one by one, each waiting
        for the last: tens of thousands of them take seconds.
        Announced first, the disk serves them in parallel.
        """
        base = self.base
        rows = np.asarray(rows, dtype=np.int64)
        if len(rows) > 1:
            row_bytes = self.width * base.dtype.itemsize
            starts = np.unique(rows * row_bytes)
            self._will_need(starts, starts + row_bytes)
        return np.asarray(base[rows], dtype=np.float32)

    def _will_need(self, starts: np.ndarray, ends: np.ndarray) -> None:
        """Ask the kernel for these byte ranges of the mapped rows at once (runs of pages join)."""
        base = self.base
        filename = getattr(base, "filename", None)
        if not (isinstance(base, np.memmap) and filename and hasattr(os, "posix_fadvise")) or not len(starts):
            return
        first = base.offset + np.asarray(starts, dtype=np.int64)
        first -= first % _PAGE
        last = base.offset + np.asarray(ends, dtype=np.int64)
        # Runs of overlapping or touching pages become one request.
        breaks = np.flatnonzero(first[1:] > last[:-1]) + 1
        try:
            fd = os.open(filename, os.O_RDONLY)
        except OSError:
            return
        try:
            for run_first, run_last in zip(
                first[np.r_[0, breaks]].tolist(), last[np.r_[breaks - 1, len(last) - 1]].tolist(),
                strict=True,
            ):
                os.posix_fadvise(fd, run_first, run_last - run_first, os.POSIX_FADV_WILLNEED)
        finally:
            os.close(fd)

    # -- what a read costs here (core.library.read_cost) ---------------------------

    def _costs(self, array: np.ndarray) -> tuple[read_cost.DiskProfile, float]:
        """The measured disk profile of ``array``'s file and the CPU's rate of scoring its rows.

        The rate is in bytes of the rows as stored: rows narrower than float32
        (float16 vectors, int8 codes) are widened before scoring, and that is
        measured with the product.
        """
        filename = getattr(array, "filename", None)
        disk = read_cost.profile_for(filename) if isinstance(array, np.memmap) and filename else read_cost.MEMORY
        return disk, read_cost.cpu_bytes_per_second(self.width, array.dtype)

    def measure_costs(self) -> None:
        """Measure now what pricing this matrix's reads needs (``_costs``).

        Each is measured once in a process, on first use; asked ahead, after
        the catalogue loads, the first search does not wait for the timings.
        """
        if self.base is not None:
            self._costs(self.base)
            read_cost.product_call_seconds(self.width, self.base.dtype)
            if self.summary is not None:
                self._costs(self.summary.codes)

    def _plan(self, sorted_rows: np.ndarray) -> read_cost.ReadPlan:
        """How to read these mapped rows (sorted, unique): which join into one span, at what cost."""
        disk, cpu = self._costs(self.base)
        row_bytes = self.width * self.base.dtype.itemsize
        residency = read_cost.resident_pages(self.base)
        resident, lead = residency if residency is not None else (None, 0)
        starts = sorted_rows * row_bytes
        return read_cost.plan(starts, starts + row_bytes, resident, lead, disk, cpu)

    def _scan_is_cheaper(self, rows: np.ndarray, limit: int) -> bool:
        """Whether scoring every one of these mapped rows costs less than the summary's way.

        The summary's way reads the whole summary, then rereads about twice
        ``limit`` rows spread over the file; priced with the measured disk, the
        pages already cached and the CPU, against reading the rows' span once.
        """
        summary = self.summary
        if summary is None or not len(rows) or 2 * limit >= len(rows):
            return True
        rows = np.sort(np.asarray(rows, dtype=np.int64))
        row_bytes = self.width * self.base.dtype.itemsize
        disk, cpu = self._costs(self.base)
        residency = read_cost.resident_pages(self.base)
        resident, lead = residency if residency is not None else (None, 0)
        scan = read_cost.plan(
            rows[:1] * row_bytes, (rows[-1:] + 1) * row_bytes, resident, lead, disk, cpu
        ).seconds
        codes = summary.codes
        code_disk, code_cpu = self._costs(codes)
        code_residency = read_cost.resident_pages(codes)
        code_resident, code_lead = code_residency if code_residency is not None else (None, 0)
        summary_cost = read_cost.plan(
            np.zeros(1, dtype=np.int64), np.full(1, codes.nbytes, dtype=np.int64),
            code_resident, code_lead, code_disk, code_cpu,
        ).seconds
        sample = rows[np.unique(np.linspace(0, len(rows) - 1, 2 * limit).astype(np.int64))]
        reread = self._plan(sample).seconds
        return scan <= summary_cost + reread

    # -- what the search engine needs -------------------------------------------

    def norms(self) -> np.ndarray:
        """Each position's vector length; 1 where it has none, so a division is harmless."""
        out = np.ones(len(self), dtype=np.float32)
        if self.base_norms is not None and len(self._base_positions):
            out[self._base_positions] = self.base_norms[self._base_rows]
        if len(self._extra_positions):
            out[self._extra_positions] = self.extra_norms[self._extra_rows]
        return out

    def scores(self, query: np.ndarray) -> np.ndarray:
        """Cosine of a unit ``query`` with every position; -inf where it has no vector."""
        out = np.full(len(self), -np.inf, dtype=np.float32)
        if self.base is not None and len(self._base_positions):
            base = self._base_product(query) / self.base_norms
            if self._identity:
                out[:] = base
            else:
                out[self._base_positions] = base[self._base_rows]
        if len(self._extra_positions):
            out[self._extra_positions] = (self.extra @ query)[self._extra_rows] / self.extra_norms[self._extra_rows]
        out[~self.present] = -np.inf
        return out


    # -- nearest items, exactly, without reading every vector -------------------

    def nearest(self, query: np.ndarray, limit: int, mask: np.ndarray | None = None) -> np.ndarray:
        """The ``limit`` positions with the highest cosine to a unit ``query``, best first.

        Among positions with a vector (and in ``mask`` when given); ties go to
        the lower position. With a summary, every row is scored from it
        first; a row's true score lies within its bound of that, so only the
        rows whose bound still reaches the ``limit``-th best lower end are
        read and scored exactly. The answer is the full scan's.
        """
        query = np.asarray(query, dtype=np.float32).reshape(-1)
        allowed = self.present if mask is None else self.present & np.asarray(mask, dtype=bool)
        limit = max(int(limit), 0)
        base_keep = allowed[self._base_positions] if len(self._base_positions) else np.zeros(0, dtype=bool)
        positions = self._base_positions[base_keep]
        rows = self._base_rows[base_keep]
        extra_positions = self._extra_positions[allowed[self._extra_positions]]
        if self._scan_is_cheaper(rows, limit):
            # Scoring them all costs no more here (few rows, a cached file, a
            # disk where seeks cost more than the reads they skip, or no summary).
            return self._best_of(positions, rows, extra_positions, query, limit)
        approximate = self.summary.approximate(query)[rows]
        bound = np.asarray(self.summary.bound)[rows]
        extra_scores = self._extra_scores(extra_positions, query)
        lower = np.concatenate([approximate - bound, extra_scores])
        k = min(limit, len(lower))
        if k == 0:
            return np.zeros(0, dtype=np.int64)
        threshold = np.partition(lower, len(lower) - k)[len(lower) - k]
        upper = approximate + bound
        reread = np.flatnonzero(upper >= threshold)
        # Twice ``limit`` rows with the highest upper ends first: the
        # ``limit``-th best of their exact scores is a lower bound of the true
        # cut, and usually right at it, so the rest is read only past it.
        first = reread[np.argsort(-upper[reread], kind="stable")[: 2 * k]]
        exact = self._exact(rows[first], query)
        if len(exact) >= k:
            known = np.concatenate([exact, extra_scores])
            threshold = max(threshold, float(np.partition(known, len(known) - k)[len(known) - k]))
        rest = reread[upper[reread] >= threshold]
        rest = np.setdiff1d(rest, first, assume_unique=True)
        return self._best_of(
            np.concatenate([positions[first], positions[rest]]),
            np.concatenate([rows[first], rows[rest]]),
            extra_positions, query, limit, extra_scores,
            known=np.concatenate([exact, self._exact(rows[rest], query)]),
        )

    def nearest_first(
        self, query: np.ndarray, limit: int, mask: np.ndarray | None = None, share: float | None = None,
    ) -> np.ndarray:
        """A first, quick answer to ``nearest``: the regions nearest ``query`` only.

        Rows of the regions that make up ``share`` of the summary, ranked by
        their approximate score (rows held in memory are scored exactly). Not
        the exact answer, which ``nearest`` gives: a guess at its top for a
        screen to show while that is worked out. Without regions, it is
        ``nearest``.
        """
        query = np.asarray(query, dtype=np.float32).reshape(-1)
        summary = self.summary
        share = _FIRST_SHARE if share is None else share
        candidates = None if summary is None else summary.nearest_regions(query, share)
        if candidates is None or self._scan_is_cheaper(self._base_rows, limit):
            return self.nearest(query, limit, mask)
        allowed = self.present if mask is None else self.present & np.asarray(mask, dtype=bool)
        positions = self._row_positions()[candidates]
        keep = positions >= 0
        keep[keep] = allowed[positions[keep]]
        rows, positions = candidates[keep], positions[keep]
        extra_positions = self._extra_positions[allowed[self._extra_positions]]
        scores = np.concatenate([
            summary.approximate_rows(query, rows), self._extra_scores(extra_positions, query),
        ])
        positions = np.concatenate([positions, extra_positions])
        order = np.lexsort((positions, -scores))[: max(int(limit), 0)]
        return positions[order]

    def _row_positions(self) -> np.ndarray:
        """Catalogue position of each mapped row, -1 for rows no position uses."""
        cached = self.__dict__.get("_row_position")
        if cached is None:
            rows = 0 if self.base is None else self.base.shape[0]
            cached = np.full(rows, -1, dtype=np.int64)
            cached[self._base_rows] = self._base_positions
            self.__dict__["_row_position"] = cached
        return cached

    def _exact(self, rows: np.ndarray, query: np.ndarray) -> np.ndarray:
        """Exact cosines of these mapped rows (read in file order)."""
        if not len(rows) or self.base is None:
            return np.zeros(0, dtype=np.float32)
        order = np.argsort(rows, kind="stable")
        scores = np.empty(len(rows), dtype=np.float32)
        sorted_rows = rows[order]
        unique_rows = np.unique(sorted_rows)
        unique_scores = np.empty(len(unique_rows), dtype=np.float32)
        layout = self._plan(unique_rows)
        # A span scored in less time than the call that scores it is gathered with
        # the rows on their own: cached files leave thousands of spans of a few rows.
        row_bytes = self.width * self.base.dtype.itemsize
        disk, cpu = self._costs(self.base)
        span_bytes = (unique_rows[layout.lasts] - unique_rows[layout.firsts] + 1) * row_bytes
        short = span_bytes / cpu < read_cost.product_call_seconds(self.width, self.base.dtype)
        alone = (layout.firsts == layout.lasts) | short
        # Rows read through to their neighbours: one span each, scored where it
        # is mapped (no private copy) and the rows asked for picked out.
        spans = np.flatnonzero(~alone)
        if isinstance(self.base, np.memmap):
            # What the plan priced as a stream is read as one: in order, before
            # scoring, so the pass below finds its pages cached.
            for group in spans[layout.missing[spans] > 0].tolist():
                read_cost.fetch(
                    self.base, int(unique_rows[layout.firsts[group]]) * row_bytes,
                    (int(unique_rows[layout.lasts[group]]) + 1) * row_bytes, disk,
                )
        for group in spans.tolist():
            lo, hi = int(layout.firsts[group]), int(layout.lasts[group])
            first, last = int(unique_rows[lo]), int(unique_rows[hi])
            span = read_cost.scored_product(self.base[first : last + 1], query) / self.base_norms[first : last + 1]
            unique_scores[lo : hi + 1] = span[unique_rows[lo : hi + 1] - first]
        # Rows on their own: asked of the disk together, then gathered.
        lone = np.flatnonzero(np.repeat(alone, layout.lasts - layout.firsts + 1))
        if len(lone):
            picked = unique_rows[lone]
            unique_scores[lone] = (self._take(picked) @ query) / self.base_norms[picked]
        scores[order] = unique_scores[np.searchsorted(unique_rows, sorted_rows)]
        return scores

    def _extra_scores(self, positions: np.ndarray, query: np.ndarray) -> np.ndarray:
        if not len(positions):
            return np.zeros(0, dtype=np.float32)
        rows = self.extra_row[positions]
        return (self.extra[rows] @ query) / self.extra_norms[rows]

    def _best_of(
        self, positions: np.ndarray, rows: np.ndarray, extra_positions: np.ndarray,
        query: np.ndarray, limit: int, extra_scores: np.ndarray | None = None,
        known: np.ndarray | None = None,
    ) -> np.ndarray:
        """Score these rows exactly (unless ``known``) and keep the ``limit`` best (ties: lower position)."""
        scores = self._exact(rows, query) if known is None else known
        if extra_scores is None:
            extra_scores = self._extra_scores(extra_positions, query)
        positions = np.concatenate([positions, extra_positions]).astype(np.int64)
        scores = np.concatenate([scores, extra_scores]).astype(np.float32)
        finite = np.isfinite(scores)
        positions, scores = positions[finite], scores[finite]
        return positions[np.lexsort((positions, -scores))[:limit]]

    def score_moments(self, query: np.ndarray) -> tuple[float, float] | None:
        """Mean and standard deviation of a unit ``query``'s cosine over every position with a vector.

        From the summary's sums (mean = q.S/n, mean square = q'Oq/n), with
        the few rows this state holds differently from the summary added or
        taken out; None without a summary.
        """
        if self.summary is None:
            return None
        count, total, outer = self._moment_correction()
        count += int(self.summary.total)
        if count <= 0:
            return None
        q = np.asarray(query, dtype=np.float64).reshape(-1)
        total = np.asarray(self.summary.sum, dtype=np.float64) + total
        outer = np.asarray(self.summary.outer, dtype=np.float64) + outer
        mean = float(q @ total) / count
        square = float(q @ outer @ q) / count
        return mean, float(np.sqrt(max(square - mean * mean, 0.0)))

    def _moment_correction(self) -> tuple[int, np.ndarray, np.ndarray]:
        """What turns the summary's sums into this state's: rows in one and not the other."""
        if self._moment_fix is None:
            summary = self.summary
            counted = np.asarray(summary.counted, dtype=bool)
            held = np.zeros(len(counted), dtype=bool)
            present_rows = self._base_rows[self.present[self._base_positions]]
            held[present_rows[present_rows < len(held)]] = True
            add = np.flatnonzero(held & ~counted)
            drop = np.flatnonzero(counted & ~held)
            extra = self._extra_positions[self.present[self._extra_positions]]
            units = []
            signs = []
            if len(add) or len(drop):
                rows = np.concatenate([add, drop])
                units.append(np.asarray(self.base[rows], dtype=np.float64) / self.base_norms[rows][:, None])
                signs.append(np.concatenate([np.ones(len(add)), -np.ones(len(drop))]))
            if len(extra):
                rows = self.extra_row[extra]
                units.append(np.asarray(self.extra[rows], dtype=np.float64) / self.extra_norms[rows][:, None])
                signs.append(np.ones(len(extra)))
            if units:
                stacked, weight = np.concatenate(units), np.concatenate(signs)
                total = weight @ stacked
                outer = (stacked * weight[:, None]).T @ stacked
            else:
                total = np.zeros(self.width)
                outer = np.zeros((self.width, self.width))
            self._moment_fix = (len(add) - len(drop) + len(extra), total, outer)
        return self._moment_fix


# How much of the summary a first answer reads: the regions nearest the query
# until they hold this share of the rows. On real CLIP vectors, 10% held all
# of an image's ten nearest images for most queries (at worst five of them).
_FIRST_SHARE = 0.10
# The kernel's page size: scattered reads are announced to it in whole pages.
_PAGE = mmap.PAGESIZE


# Columns a request needs only for the items it shows. Kept in memory for every
# item they were most of the catalogue: 560 of 630 MB for a million items, three
# spellings of each path and four hashes. They are read by id instead.
COLD_COLUMNS = (
    "caminho", "relative_path", "storage_path", "source_path",
    "content_hash", "perceptual_hash", "thumb_hash", "audio_fingerprint",
)
# Read as "" when empty, like the columns they replace; the others keep None.
# content_hash keeps None: the API answers null for an item not hashed yet.
COLD_AS_TEXT = frozenset({"caminho", "perceptual_hash", "thumb_hash", "audio_fingerprint"})
# A run of consecutive positions (a loop over the catalogue) reads this many
# rows per statement; a lone item (a gallery page, a detail) reads one.
_READ_AHEAD = 512
_COLD_CACHE = 16384


class ColdStore:
    """The :data:`COLD_COLUMNS` of each item, read from SQLite by id when asked for."""

    def __init__(self, db, present: Sequence[str], db_ids: np.ndarray) -> None:
        self._db = db
        self._present = tuple(name for name in COLD_COLUMNS if name in present)
        self._ids = db_ids
        self._cache: OrderedDict[int, tuple[Any, ...]] = OrderedDict()
        self._last = -2
        self._lock = threading.Lock()
        self._empty = tuple("" if name in COLD_AS_TEXT else None for name in COLD_COLUMNS)

    def rebind(self, db_ids: np.ndarray, changed: Iterable[int]) -> ColdStore:
        """The same store for the catalogue's next state: its cache, less the changed items."""
        store = ColdStore.__new__(ColdStore)
        store.__dict__.update(self.__dict__)
        store._ids = db_ids
        store._last = -2
        with self._lock:
            for db_id in changed:
                self._cache.pop(int(db_id), None)
        return store

    def __len__(self) -> int:
        return len(self._ids)

    def view(self, name: str) -> ColdView:
        return ColdView(self, COLD_COLUMNS.index(name))

    def row(self, index: int) -> tuple[Any, ...]:
        db_id = int(self._ids[index])
        with self._lock:
            cached = self._cache.get(db_id)
            sequential = index == self._last + 1
            self._last = index
            if cached is not None:
                self._cache.move_to_end(db_id)
                return cached
        stop = min(index + _READ_AHEAD, len(self._ids)) if sequential else index + 1
        self._read([int(db_id) for db_id in self._ids[index:stop]])
        with self._lock:
            return self._cache.get(db_id, self._empty)

    def prefetch(self, indices: Iterable[int]) -> None:
        """Read these items together, so asking for each one finds it here."""
        ids = [int(self._ids[index]) for index in indices]
        with self._lock:
            missing = [db_id for db_id in dict.fromkeys(ids) if db_id not in self._cache]
        for start in range(0, len(missing), _READ_AHEAD):
            self._read(missing[start : start + _READ_AHEAD])

    def _rows(self, db_ids: list[int]) -> dict[int, dict[str, Any]]:
        """Each item's cold columns by name: from the small index, the long ones from the table.

        Asked by id, SQLite goes to the table, whose rows carry all their text;
        so the index is named. A catalogue without it is read from the table.
        """
        conn = self._db.get_connection()
        marks = ",".join("?" * len(db_ids))
        short = [name for name in self._present if name in COLD_INDEX_COLUMNS]
        rest = [name for name in self._present if name not in COLD_INDEX_COLUMNS]
        found: dict[int, dict[str, Any]] = {}
        if short:
            select = f"SELECT id, {', '.join(short)} FROM media"
            where = f"WHERE id IN ({marks})"
            try:
                rows = conn.execute(f"{select} INDEXED BY {COLD_INDEX} {where}", db_ids).fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute(f"{select} {where}", db_ids).fetchall()
            found = {int(row[0]): dict(zip(short, row[1:], strict=True)) for row in rows}
        for name in rest:  # only audio_fingerprint: rare, and found by a partial index
            # Named: without it SQLite looks each id up in the table, which reads
            # every item's row (its text included) to find the few that have one.
            select = f"SELECT id, {name} FROM media"
            where = f"WHERE id IN ({marks}) AND COALESCE({name}, '') != ''"
            try:
                rows = conn.execute(f"{select} INDEXED BY {AUDIO_FINGERPRINT_INDEX} {where}", db_ids).fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute(f"{select} {where}", db_ids).fetchall()
            for db_id, value in rows:
                found.setdefault(int(db_id), {})[name] = value
        return found

    def _read(self, db_ids: list[int]) -> None:
        found: dict[int, tuple[Any, ...]] = {}
        try:
            read = self._rows(db_ids)
        except Exception:
            read = {}  # an unreadable row shows as empty rather than failing the page
        for db_id, by_name in read.items():
            found[db_id] = tuple(
                (by_name.get(name) or "") if name in COLD_AS_TEXT else by_name.get(name)
                for name in COLD_COLUMNS
            )
        with self._lock:
            for db_id in db_ids:
                self._cache[db_id] = found.get(db_id, self._empty)
                self._cache.move_to_end(db_id)
            while len(self._cache) > max(_COLD_CACHE, len(db_ids)):
                self._cache.popitem(last=False)


# A library's short columns are read through once when it opens: those of the
# newest items, up to this many (about 60 MB of index) ...
_READ_THROUGH_ITEMS = 250_000
# ... and for this much reading at most: a large catalogue whose pages lie all
# over the file (never rewritten in order) would keep a hard disk seeking.
_READ_THROUGH_SECONDS = 10.0
# One piece: about 100 pages (400 KB), so a request arriving waits behind little.
_READ_THROUGH_STEP = 2000
# The same piece of the word index, which is asked for by page.
_READ_THROUGH_PAGES = 100


def short_column_reads(
    db_path: Path | str,
    *,
    items: int = _READ_THROUGH_ITEMS,
    step: int = _READ_THROUGH_STEP,
    seconds: float = _READ_THROUGH_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[Callable[[], object]]:
    """Pieces of work that bring the short columns' index into the kernel's page cache.

    An album, a search, the favourites or a person's photos show items that
    are not neighbours by id, and each lies on its own page of the index: a
    disk seek per item, whatever the shape of the index, for a few hundred
    bytes. Read in order, the whole index costs about as much as one such
    album (one long run after core.catalog.catalog_layout's rewrite), and every list
    after it finds its pages in memory. Nothing is kept in the process.

    Newest items first: each piece walks the index entries of ``step`` ids,
    counted and not returned. Ids are handed out in order, so deleted items
    only make a piece smaller.

    With them go the word index's document sizes (core/text_index), a few
    bytes per item: ranking a common word asks for the size of every item
    holding it, so the first search read that whole table in far-off pages.
    """
    # mode=rw: a library deleted meanwhile is not created again, empty.
    address = f"{Path(db_path).absolute().as_uri()}?mode=rw"
    with contextlib.closing(sqlite3.connect(address, uri=True, timeout=5, check_same_thread=False)) as conn:
        newest = int(conn.execute("SELECT MAX(id) FROM media").fetchone()[0] or 0)
        walks = [f"SELECT COUNT(*) FROM media INDEXED BY {COLD_INDEX} WHERE id > ? AND id <= ?"]
        if text_index.has_sizes(conn):
            walks.append(f"SELECT COUNT(*) FROM {text_index.SIZES} WHERE id > ? AND id <= ?")
        spent = 0.0

        def read(last: int) -> None:
            nonlocal spent
            started = clock()
            for walk in walks:
                conn.execute(walk, (last - step, last)).fetchone()
            spent += clock() - started

        for last in range(newest, max(newest - items, 0), -step):
            if spent >= seconds:
                return
            yield partial(read, last)


def word_index_reads(
    db_path: Path | str,
    *,
    pages: int = _READ_THROUGH_PAGES,
    seconds: float = _READ_THROUGH_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[Callable[[], object]]:
    """Pieces of work that bring the word index (core/text_index) into the kernel's page cache.

    A search looks each of its words up there, and each word's list of items
    lies on pages of its own. The index keeps a row per page, so counting its
    rows in order, ``pages`` at a time, reads it whole. Nothing is kept in the
    process; past ``seconds`` of reading, the rest is left for the next time.
    """
    address = f"{Path(db_path).absolute().as_uri()}?mode=rw"
    with contextlib.closing(sqlite3.connect(address, uri=True, timeout=5, check_same_thread=False)) as conn:
        if not text_index.exists(conn):
            return
        walk = (
            "SELECT MAX(id), COUNT(*) FROM"  # noqa: S608
            f" (SELECT id FROM {text_index.PAGES} WHERE id > ? ORDER BY id LIMIT ?)"
        )
        last: int | None = -1  # the index's row ids are not negative
        spent = 0.0

        def read() -> None:
            nonlocal last, spent
            started = clock()
            reached, count = conn.execute(walk, (last, pages)).fetchone()
            last = int(reached) if count == pages else None
            spent += clock() - started

        while last is not None and spent < seconds:
            yield read


class ColdView(Sequence[Any]):
    """One cold column, indexed by catalogue position like the resident ones."""

    def __init__(self, store: ColdStore, position: int) -> None:
        self._store = store
        self._position = position

    def __len__(self) -> int:
        return len(self._store)

    @overload
    def __getitem__(self, index: int) -> Any: ...

    @overload
    def __getitem__(self, index: slice) -> list[Any]: ...

    def __getitem__(self, index: int | slice) -> Any:
        if isinstance(index, slice):
            return [self[position] for position in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError("record index out of range")
        return self._store.row(index)[self._position]


@dataclass(frozen=True, slots=True)
class RecordColumns:
    """Aligned scalar columns for one searchable record per position."""

    arquivo: tuple[str, ...]
    caminho: Sequence[str]
    resolved_path: Sequence[str | None]
    relative_path: Sequence[str | None]
    content_hash: Sequence[str]
    file_size: np.ndarray
    file_mtime: np.ndarray
    library_id: np.ndarray
    storage_path: Sequence[str | None]
    source_path: Sequence[str | None]
    db_id: np.ndarray
    audio_fingerprint: Sequence[str]
    audio_embedding: tuple[np.ndarray | None, ...]
    perceptual_hash: Sequence[str]
    thumb_hash: Sequence[str]
    # The text of each item when it was read with the rows (catalogues without
    # ids); None when text is read by id.
    eager_text: Sequence[tuple[str, ...] | None] | None
    image_present: np.ndarray | None = None
    # The change number of each item's last change (core/catalog_changes).
    changed_seq: np.ndarray | None = None

    def __len__(self) -> int:
        return len(self.arquivo)


class IdPositions(Mapping[int, int]):
    """Database id -> catalogue position, by binary search on the ids.

    The catalogue keeps its rows in id order, so finding one item needs no
    dictionary of every item (building one cost a pass over the whole
    catalogue for each lookup). Ids that are not positive are not items.
    """

    def __init__(self, sorted_ids: np.ndarray) -> None:
        self._ids = np.asarray(sorted_ids, dtype=np.int64)

    def positions(self, ids: Iterable[int]) -> np.ndarray:
        """Where each of ``ids`` sits, or -1."""
        wanted = np.fromiter((int(i) for i in ids), dtype=np.int64)
        if not len(self._ids) or not len(wanted):
            return np.full(len(wanted), -1, dtype=np.int64)
        found = np.minimum(np.searchsorted(self._ids, wanted), len(self._ids) - 1)
        hit = (self._ids[found] == wanted) & (wanted > 0)
        return np.where(hit, found, -1).astype(np.int64)

    def get(self, key, default=None):
        try:
            position = int(self.positions((int(key),))[0])
        except (TypeError, ValueError):
            return default
        return default if position < 0 else position

    def __getitem__(self, key: int) -> int:
        position = self.get(key)
        if position is None:
            raise KeyError(key)
        return position

    def __contains__(self, key: object) -> bool:
        return self.get(key) is not None

    def __iter__(self) -> Iterator[int]:
        return (int(i) for i in self._ids if i > 0)

    def __len__(self) -> int:
        return int(np.count_nonzero(self._ids > 0))


class RecordCatalog(Sequence[IndexRecord]):
    """Read-only sequence adapter over :class:`RecordColumns`.

    Indexing is the only materialisation point.  An ``IndexRecord`` therefore
    survives only for the request or loop iteration that needs it; no list of
    them is retained for the life of a large server process.
    """

    def __init__(
        self,
        columns: RecordColumns,
        *,
        image_matrix: np.ndarray | AlignedVectors | None,
        desc_matrix: np.ndarray | AlignedVectors | None,
        desc_present: np.ndarray | None,
        text_store: TextStore | None,
        audio: AudioVectors | None = None,
        version: int | None = None,
    ) -> None:
        size = len(columns)
        if image_matrix is not None and image_matrix.shape[0] != size:
            raise ValueError("Image matrix and record columns must stay aligned.")
        if desc_matrix is not None and desc_matrix.shape[0] != size:
            raise ValueError("Description matrix and record columns must stay aligned.")
        if desc_present is not None and len(desc_present) != size:
            raise ValueError("Description presence and record columns must stay aligned.")
        self.columns = columns
        self._text_store = text_store
        if columns.image_present is None:
            image_present = np.full(size, image_matrix is not None, dtype=bool)
        else:
            if len(columns.image_present) != size:
                raise ValueError("Image presence and record columns must stay aligned.")
            image_present = np.asarray(columns.image_present, dtype=bool)
        self.image_vectors = _aligned(image_matrix, image_present)
        if desc_matrix is not None and desc_present is None:
            desc_present = np.ones(size, dtype=bool)
        self.desc_vectors = _aligned(desc_matrix, desc_present)
        self._image_present = image_present if self.image_vectors is None else self.image_vectors.present
        self._desc_present = None if self.desc_vectors is None else self.desc_vectors.present
        self.audio = audio
        # The catalogue's change number this state reflects (core/catalog_changes),
        # None for one that is not followed.
        self.version = version
        # How this state was made from the previous one (core/catalog_views),
        # set by IrisEngine.catch_up; None for a catalogue read whole.
        self.step = None

    def __len__(self) -> int:
        return len(self.columns)

    @overload
    def __getitem__(self, index: int) -> IndexRecord: ...

    @overload
    def __getitem__(self, index: slice) -> list[IndexRecord]: ...

    def __getitem__(self, index: int | slice) -> IndexRecord | list[IndexRecord]:
        if isinstance(index, slice):
            return [self.record_at(position) for position in range(*index.indices(len(self)))]
        return self.record_at(index)

    def __iter__(self) -> Iterator[IndexRecord]:
        for index in range(len(self)):
            yield self.record_at(index)

    def prefetch_rows(self, positions: Sequence[int], *, text: bool = True) -> None:
        """Read the rows of these items together (paths, hashes and, unless ``text`` is False, text).

        The short columns come from a small index; the text lives in the table's
        rows, scattered over the file for items that are not neighbours by id.
        A response that does not show the text (a grid) leaves it unread.
        """
        store = getattr(self, "cold_store", None)
        if store is not None:
            store.prefetch(positions)
        if text and self._text_store is not None:
            self._text_store.prefetch_page(int(self.columns.db_id[p]) for p in positions)

    def record_at(self, index: int) -> IndexRecord:
        """Materialise one compatibility object from the compact columns."""
        if index < 0:
            index += len(self)
        if index < 0 or index >= len(self):
            raise IndexError("record index out of range")

        eager_text = None if self.columns.eager_text is None else self.columns.eager_text[index]
        text_values: dict[str, str] = {}
        if eager_text is not None:
            text_values = dict(zip(TEXT_COLUMNS, eager_text, strict=True))
        has_desc = self._desc_present is None or bool(self._desc_present[index])
        has_image = bool(self._image_present[index])
        return IndexRecord(
            index=index,
            arquivo=self.columns.arquivo[index],
            caminho=self.columns.caminho[index],
            resolved_path=None,
            paths=self.columns.resolved_path,
            embedding=(
                self.image_vectors[index]
                if has_image and self.image_vectors is not None
                else np.empty(0, dtype=np.float32)
            ),
            desc_embedding=self.desc_vectors[index] if has_desc and self.desc_vectors is not None else None,
            text_store=self._text_store,
            **text_values,
            relative_path=self.columns.relative_path[index],
            content_hash=self.columns.content_hash[index],
            file_size=_optional_int(self.columns.file_size[index]),
            file_mtime=_optional_float(self.columns.file_mtime[index]),
            library_id=_optional_int(self.columns.library_id[index]),
            storage_path=self.columns.storage_path[index],
            source_path=self.columns.source_path[index],
            db_id=int(self.columns.db_id[index]),
            audio_fingerprint=self.columns.audio_fingerprint[index],
            audio_embedding=self.columns.audio_embedding[index],
            perceptual_hash=self.columns.perceptual_hash[index],
            thumb_hash=self.columns.thumb_hash[index],
        )

    def text_record(self, index: int) -> IndexRecord:
        """A record holding only what ranking reads: its id and its text.

        ``record_at`` also fills the file columns (one query of the item's row),
        finds the file on disk (a few stats) and reads its vectors; ranking
        several thousand candidates spent most of its time there for fields it
        never looks at.
        """
        if index < 0:
            index += len(self)
        if index < 0 or index >= len(self):
            raise IndexError("record index out of range")
        eager_text = None if self.columns.eager_text is None else self.columns.eager_text[index]
        text_values: dict[str, str] = {}
        if eager_text is not None:
            text_values = dict(zip(TEXT_COLUMNS, eager_text, strict=True))
        return IndexRecord(
            index=index,
            arquivo=self.columns.arquivo[index],
            caminho="",
            resolved_path=None,
            embedding=np.empty(0, dtype=np.float32),
            desc_embedding=None,
            text_store=self._text_store,
            **text_values,
            db_id=int(self.columns.db_id[index]),
        )

    def db_id_at(self, index: int) -> int:
        return int(self.columns.db_id[index])

    @property
    def id_positions(self) -> Mapping[int, int]:
        """Database id -> position. Binary search when the rows are in id order, as loaded."""
        cached = self.__dict__.get("_id_positions")
        if cached is None:
            ids = np.asarray(self.columns.db_id, dtype=np.int64)
            if len(ids) < 2 or bool(np.all(ids[1:] > ids[:-1])):
                cached = IdPositions(ids)
            else:  # a catalogue read in another order (no id column)
                cached = {int(db_id): position for position, db_id in enumerate(ids) if db_id > 0}
            self.__dict__["_id_positions"] = cached
        return cached

    def filename_at(self, index: int) -> str:
        return self.columns.arquivo[index]

    def resolved_path_at(self, index: int) -> str | None:
        return self.columns.resolved_path[index]

    def has_image_embedding(self, index: int) -> bool:
        return bool(self._image_present[index])


def _aligned(matrix: np.ndarray | AlignedVectors | None, present: np.ndarray | None) -> AlignedVectors | None:
    """A matrix aligned to positions, as :class:`AlignedVectors` (kept as is when it already is)."""
    if matrix is None or isinstance(matrix, AlignedVectors):
        return matrix
    matrix = np.asarray(matrix, dtype=np.float32)
    size = matrix.shape[0]
    if present is None:
        present = np.ones(size, dtype=bool)
    return AlignedVectors(
        matrix.shape[1], np.asarray(present, dtype=bool),
        extra=matrix, extra_row=np.arange(size, dtype=np.int64),
    )


@dataclass(frozen=True)
class AudioVectors:
    """The catalogue's audio embeddings, few and searched in memory."""

    matrix: np.ndarray | None  # (n, width), normalised
    positions: list[int]  # catalogue position of each row
    index: Any  # a FAISS inner-product index over ``matrix``, or None


def _optional_int(value: np.integer[Any]) -> int | None:
    integer = int(value)
    return None if integer < 0 else integer


def _optional_float(value: np.floating[Any]) -> float | None:
    number = float(value)
    return None if np.isnan(number) else number


# Threads that look for a page's files. A hard disk answers several lookups
# asked together in little more than the time of one; asked in turn, each waits
# for the last.
_FILE_LOOKUPS = ThreadPoolExecutor(8, thread_name_prefix="iris-page-files")
_PAGE_LIMIT = 2000


def prefetch_page(
    records: Sequence[IndexRecord], positions: Iterable[int], *, text: bool = True, files: bool | None = None
) -> None:
    """Read from disk, together, what showing these items will ask for one by one.

    Their rows come in one query and their files are looked for in parallel
    (the path a full record answers). It only warms what is read again right
    after, so anything else is left to the caller. ``text=False`` is for a grid
    page, which shows no text and no path: neither its text is read nor, unless
    ``files`` says otherwise, its files looked for (its thumbnail addresses come
    from the rows).
    """
    if not isinstance(records, RecordCatalog):
        return
    wanted = [int(p) for p in positions if p is not None and 0 <= int(p) < len(records)][:_PAGE_LIMIT]
    if len(wanted) < 2:
        return
    records.prefetch_rows(wanted, text=text)
    if not (text if files is None else files):
        return
    paths = records.columns.resolved_path

    def look(part: list[int]) -> None:
        for position in part:
            path = paths[position]
            if path:
                with contextlib.suppress(OSError):
                    os.stat(path)

    workers = 8
    list(_FILE_LOOKUPS.map(look, [wanted[start::workers] for start in range(min(workers, len(wanted)))]))


def records_by_ids(records: Sequence[IndexRecord], db_ids: Iterable[int]) -> dict[int, IndexRecord]:
    """The records with these database ids, read from one catalogue state; missing ones left out.

    Looks each id up instead of going through every record of the catalogue.
    """
    wanted = [int(db_id) for db_id in db_ids if db_id is not None]
    if isinstance(records, RecordCatalog):
        positions = records.id_positions
        prefetch_page(records, [positions.get(db_id) for db_id in wanted])
        found = {}
        for db_id in wanted:
            position = positions.get(db_id)
            if position is not None:
                found[db_id] = records.record_at(position)
        return found
    wanted_set = set(wanted)
    return {record.db_id: record for record in records if record.db_id in wanted_set}
