"""What reading parts of a mapped file costs where it lives: measured, never assumed.

A hard disk pays milliseconds to move to a place and then streams a hundred or
more megabytes a second; an SSD pays microseconds to move; a file already in
the page cache costs only the CPU that reads it. Whether scattered rows are
read one by one or as one contiguous span, and whether a summary is worth
reading first, follows from those numbers, so they are measured on the
machine instead of being written down for one:

* the disk: once per device and process, a few single-page reads at spread
  places and one contiguous read, all around the page cache (``O_DIRECT``),
  give the cost of a seek and the streaming rate;
* the CPU: the rate at which a matrix-vector product consumes bytes, timed
  on an array as large as the reads it prices;
* the cache: ``mincore`` says which pages of a mapping the kernel holds now.

A gap between two needed ranges is read through when reading (and scoring)
it costs less than what skipping it adds: the seek to the next range and
copying that range out on its own.

Self-contained (no module of the project): anyone may import it.
"""

from __future__ import annotations

import ctypes
import functools
import math
import mmap
import os
import random
import statistics
import sys
import threading
import time
import warnings
from dataclasses import dataclass

import numpy as np

PAGE = mmap.PAGESIZE

# Measurement tolerances, not tuning: a measurement stops when another sample
# would not move it by more than this share, and a streaming read must be long
# enough that the seek before it is at most this share of its time.
_SETTLED = 0.2
_SEEK_SHARE = 0.05
# The fewest samples a median is taken of: with fewer, one outlier is the answer.
_MIN_SAMPLES = 5


@dataclass(frozen=True)
class DiskProfile:
    """The cost of moving to a place on a device and the rate it then reads at."""

    seek_seconds: float
    bytes_per_second: float

    @property
    def break_even_bytes(self) -> float:
        """Bytes that take as long to read as one seek: smaller gaps are read through."""
        if math.isinf(self.bytes_per_second):
            return 0.0
        return self.seek_seconds * self.bytes_per_second


# A file that cannot be read around the cache (tmpfs, a filesystem without
# O_DIRECT) lives in memory: no seek, no transfer.
MEMORY = DiskProfile(0.0, math.inf)

_lock = threading.Lock()
_profiles: dict[int, DiskProfile] = {}
_cpu_rates: dict[tuple[int, str, bool], float] = {}
_call_seconds: dict[tuple[int, str, bool], float] = {}


def profile_for(path: str | os.PathLike[str]) -> DiskProfile:
    """The measured profile of the device ``path`` lives on (measured on first use)."""
    try:
        device = os.stat(path).st_dev
    except OSError:
        return MEMORY
    with _lock:
        known = _profiles.get(device)
        if known is None:
            known = _measure(os.fspath(path))
            if known is None:
                # Nothing to time here (a directory, a file of a page or less, a
                # failed read): no answer for the device, so a later file on it
                # is still measured.
                return MEMORY
            _profiles[device] = known
        return known


def _settled(samples: list[float]) -> bool:
    if len(samples) < _MIN_SAMPLES:
        return False
    whole = statistics.median(samples)
    half = statistics.median(samples[: len(samples) // 2 + 1])
    return whole > 0 and abs(half - whole) <= _SETTLED * whole


# Databases measured, kept open (see _let_go), by device and inode.
_held: dict[tuple[int, int], int] = {}


def _open_direct(path: str, flags: int) -> int:
    found = os.stat(path)
    held = _held.get((found.st_dev, found.st_ino))
    return os.open(path, flags) if held is None else held


def _let_go(fd: int) -> None:
    """Close ``fd``, unless it is of an SQLite database: that one stays open.

    Closing any descriptor of a file drops every POSIX lock this process has
    on it, SQLite's own included. Another process closing the database then
    took itself for its last user and removed the WAL under this one, whose
    next statements failed with "disk I/O error". One descriptor per database
    is kept, and used again.
    """
    found = os.fstat(fd)
    key = (found.st_dev, found.st_ino)
    if key in _held:
        return
    with mmap.mmap(-1, PAGE) as page:  # page-aligned, as O_DIRECT asks
        try:
            os.preadv(fd, [page], 0)
            database = page[:16] == b"SQLite format 3\x00"
        except OSError:
            database = True  # unknown: a descriptor kept costs less than a lock lost
    if database:
        _held[key] = fd
    else:
        os.close(fd)


def _measure(path: str) -> DiskProfile | None:
    """The device's profile timed on ``path``; MEMORY where reads cannot bypass the cache, None if not timed."""
    direct = getattr(os, "O_DIRECT", 0)
    if not direct:
        return MEMORY
    if not os.path.isfile(path):
        return None
    try:
        size = os.path.getsize(path)
        fd = _open_direct(path, os.O_RDONLY | direct)
    except OSError:
        return MEMORY
    try:
        pages = size // PAGE
        if pages < 2:
            return None
        page = mmap.mmap(-1, PAGE)  # page-aligned, as O_DIRECT asks
        spread = random.Random(pages)
        samples: list[float] = []
        try:
            while not _settled(samples) and len(samples) < pages:
                offset = spread.randrange(pages) * PAGE
                start = time.perf_counter()
                os.preadv(fd, [page], offset)
                samples.append(time.perf_counter() - start)
        except OSError:
            return None
        finally:
            page.close()
        seek = statistics.median(samples)
        # Stream from the start, doubling the read until the seek before it is
        # a small share of its time (or the file ends).
        length, rate = PAGE, math.inf
        while True:
            length = min(length * 2, pages * PAGE)
            block = mmap.mmap(-1, length)
            try:
                start = time.perf_counter()
                read = os.preadv(fd, [block], 0)
                spent = time.perf_counter() - start
            except OSError:
                return None
            finally:
                block.close()
            if spent > seek:
                rate = read / (spent - seek)
            if spent * _SEEK_SHARE >= seek or length >= pages * PAGE:
                break
        return DiskProfile(seek, rate)
    finally:
        _let_go(fd)


@functools.cache
def _largest_cache_bytes() -> int:
    """The largest CPU cache the system reports, in bytes (0 when it reports none).

    Read once: the cache does not change while the process runs, and reading
    it from sysfs on every product cost more than the product itself.
    """
    sizes = []
    for name in ("SC_LEVEL4_CACHE_SIZE", "SC_LEVEL3_CACHE_SIZE", "SC_LEVEL2_CACHE_SIZE"):
        try:
            sizes.append(int(os.sysconf(name)))
        except (ValueError, OSError):
            continue
    return max(sizes, default=0)


# A measured rate needs an array that outgrows the CPU's caches, as a scan of
# the vectors does: this many times the largest cache, so the cache does not
# flatter the rate. A fallback size stands in only when the system reports no
# cache at all.
_PAST_CACHE = 4
_UNREPORTED_CACHE = 32 * 1024 * 1024


def cpu_bytes_per_second(width: int, dtype: np.dtype | type = np.float32) -> float:
    """Bytes of stored rows (of ``dtype``) a matrix-vector product consumes per second.

    Measured once per width and type, on an array larger than the CPU's caches,
    as the scans it prices are, and through ``scored_product``: rows narrower
    than float32 are widened block by block, and that costs too. Kept apart
    for the numpy and the torch way of widening (``_loaded_torch``): the rate
    is the one of the way a scan takes now.
    """
    dtype = np.dtype(dtype)
    key = (width, dtype.str, _loaded_torch() is not None)
    with _lock:
        known = _cpu_rates.get(key)
    if known is not None:
        return known
    sample_bytes = _PAST_CACHE * (_largest_cache_bytes() or _UNREPORTED_CACHE)
    rows = max(1, int(sample_bytes // (dtype.itemsize * width)))
    matrix = np.ones((rows, width), dtype=dtype)
    vector = np.ones(width, dtype=np.float32)
    samples: list[float] = []
    while not _settled(samples):
        start = time.perf_counter()
        scored_product(matrix, vector)
        samples.append(time.perf_counter() - start)
    rate = matrix.nbytes / max(statistics.median(samples), 1e-9)
    with _lock:
        _cpu_rates[key] = rate
    return rate


def product_call_seconds(width: int, dtype: np.dtype | type = np.float32) -> float:
    """Seconds one ``scored_product`` call costs whatever it scores, measured once per width and type.

    Thousands of short spans scored one call each spend their time in the
    calls: a span whose rows are scored in less than this is better gathered
    with the others. Timed on a single row, whose own scoring is negligible.
    """
    dtype = np.dtype(dtype)
    key = (width, dtype.str, _loaded_torch() is not None)
    with _lock:
        known = _call_seconds.get(key)
    if known is not None:
        return known
    row, vector = np.ones((1, width), dtype=dtype), np.ones(width, dtype=np.float32)
    samples: list[float] = []
    while not _settled(samples):
        start = time.perf_counter()
        scored_product(row, vector)
        samples.append(time.perf_counter() - start)
    seconds = statistics.median(samples)
    with _lock:
        _call_seconds[key] = seconds
    return seconds


@functools.cache
def _core_cache_bytes() -> int:
    """The CPU's level-2 cache in bytes, as the system reports it (0 when it does not).

    Read once: the cache does not change while the process runs, and reading
    it from sysfs on every product cost more than the product itself.
    """
    try:
        size = int(os.sysconf("SC_LEVEL2_CACHE_SIZE"))
        if size > 0:
            return size
    except (ValueError, OSError):
        pass
    try:
        for index in sorted(os.listdir("/sys/devices/system/cpu/cpu0/cache")):
            folder = f"/sys/devices/system/cpu/cpu0/cache/{index}"
            if not index.startswith("index"):
                continue
            with open(f"{folder}/level", encoding="ascii") as level:
                if level.read().strip() != "2":
                    continue
            with open(f"{folder}/size", encoding="ascii") as size_file:
                text = size_file.read().strip().upper()
            units = {"K": 1024, "M": 1024 * 1024}
            return int(text[:-1]) * units[text[-1]] if text[-1] in units else int(text)
    except (OSError, ValueError, KeyError, IndexError):
        pass
    return 0


def block_rows(width: int) -> int:
    """Rows a narrow matrix is widened by at once: they and their float32 copy fit in the core's cache.

    Widening in blocks that stay in the cache measured several times faster
    than in blocks that spill out of it. Sized from the largest cache only
    when the system reports no level-2 cache.
    """
    cache = _core_cache_bytes() or _largest_cache_bytes() or _UNREPORTED_CACHE
    # Half the cache: the block read and its float32 copy share it.
    return max(1, int(cache // (2 * np.dtype(np.float32).itemsize * max(int(width), 1))))


def _loaded_torch():
    """torch, when this process has already imported it; None otherwise.

    Never imported here: loading it costs hundreds of megabytes, far more
    than the conversion it would speed up. Where it is loaded (a model
    encoded the query) it widens float16 several times faster than numpy.
    """
    return sys.modules.get("torch")


def _as_tensor(torch, array: np.ndarray):
    """``array`` as a torch tensor sharing its memory, or None when torch cannot take it as is.

    Read-only maps are taken too: torch warns that writing to them is not
    allowed, and nothing here writes to them.
    """
    if array.dtype not in _TORCH_WIDENS or not array.flags.c_contiguous:
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return torch.from_numpy(array)


# The narrow types torch converts (numpy types it maps to a tensor type).
_TORCH_WIDENS = frozenset(np.dtype(name) for name in ("float16", "int8", "uint8", "int16"))


def widened(block: np.ndarray, out: np.ndarray | None = None) -> np.ndarray:
    """``block`` as float32, written into ``out`` when given (a buffer of at least its shape).

    float32 blocks are returned as they are. Narrower ones are converted by
    torch when it is loaded (``_loaded_torch``), by numpy otherwise; both
    give the same values (the conversion to float32 is exact).
    """
    if block.dtype == np.float32:
        return block
    target = np.empty(block.shape, dtype=np.float32) if out is None else out[: len(block)]
    torch = _loaded_torch()
    source = None if torch is None else _as_tensor(torch, block)
    if source is not None:
        torch.from_numpy(target).copy_(source)
    else:
        np.copyto(target, block)
    return target


def scored_product(matrix: np.ndarray, other: np.ndarray) -> np.ndarray:
    """``matrix @ other`` in float32, for rows stored as float32 or narrower.

    float32 rows are multiplied where they lie. Narrower rows (float16
    sidecars) are widened a block at a time into one reused buffer, so the
    product never holds a float32 copy of the whole matrix; numpy, given
    mixed types, would make one. With torch loaded, torch widens and
    multiplies (several times faster); otherwise numpy does. Both give the
    float32 product of the same widened rows.
    """
    other = np.ascontiguousarray(other, dtype=np.float32)
    if matrix.dtype == np.float32:
        return matrix @ other
    rows, width = matrix.shape
    out = np.empty((rows, *other.shape[1:]), dtype=np.float32)
    torch = _loaded_torch()
    source = None if torch is None else _as_tensor(torch, matrix)
    if source is not None:
        # Each of torch's threads widens its share of a block in its own cache.
        step = min(block_rows(width) * max(torch.get_num_threads(), 1), max(rows, 1))
        buffer = torch.empty((step, width), dtype=torch.float32)
        weights, product = torch.from_numpy(other), torch.from_numpy(out)
        for start in range(0, rows, step):
            block = source[start : start + step]
            wide = buffer[: len(block)]
            wide.copy_(block)
            torch.matmul(wide, weights, out=product[start : start + len(block)])
        return out
    step = min(block_rows(width), max(rows, 1))
    buffer = np.empty((step, width), dtype=np.float32)
    for start in range(0, rows, step):
        block = widened(matrix[start : start + step], buffer)
        out[start : start + len(block)] = block @ other
    return out


def available_memory_bytes() -> int | None:
    """Memory the kernel could give without swapping (MemAvailable); None where it does not say."""
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


_libc_mincore: list = []


def _mincore():
    """libc's ``mincore``, loaded once; None where there is none."""
    if not _libc_mincore:
        try:
            _libc_mincore.append(ctypes.CDLL(None, use_errno=True).mincore)
        except (OSError, AttributeError):
            _libc_mincore.append(None)
    return _libc_mincore[0]


def resident_pages(array: np.ndarray) -> tuple[np.ndarray, int] | None:
    """Which pages of a mapped array the kernel holds, and the array's byte offset in the first.

    None when the platform cannot tell (no ``mincore``): every page is then
    priced as a disk read.
    """
    if array.nbytes == 0:
        return np.zeros(0, dtype=bool), 0
    address = array.ctypes.data
    start = address - address % PAGE
    length = address + array.nbytes - start
    count = (length + PAGE - 1) // PAGE
    vector = (ctypes.c_ubyte * count)()
    mincore = _mincore()
    if mincore is None:
        return None
    failed = mincore(ctypes.c_void_p(start), ctypes.c_size_t(length), vector)
    if failed:
        return None
    return (np.frombuffer(vector, dtype=np.uint8) & 1).astype(bool), address - start


def fetch(array: np.memmap, first: int, last: int, disk: DiskProfile) -> int:
    """Bring bytes ``[first, last)`` of a mapped array into the page cache, reading what is missing in order.

    A pass over a cold map advised for random access faults in one page at a
    time: the disk gets thousands of small requests, each waiting for the
    platter to come round (a scan priced as one 92 MB stream took 22 s as
    21,000 faults). Read here with plain reads, in file order, the missing
    runs arrive as a stream; cached gaps shorter than a seek's worth of
    reading are read through. Nothing is read when the pages are cached, the
    file is in memory, or the platform cannot tell what is cached. Returns the
    bytes read.
    """
    filename = getattr(array, "filename", None)
    if not filename or last <= first or math.isinf(disk.bytes_per_second):
        return 0
    # Ask which pages are cached only for the range read: over a whole large
    # file, once per span of a scan, mincore cost more than the reading.
    asked, skipped = array, 0
    if array.flags.c_contiguous:
        asked, skipped = array.reshape(-1).view(np.uint8)[first:last], first
    residency = resident_pages(asked)
    if residency is None:
        return 0
    resident, lead = residency
    page_first = (lead + first - skipped) // PAGE
    page_last = min((lead + last - skipped + PAGE - 1) // PAGE, len(resident))
    missing = page_first + np.flatnonzero(~resident[page_first:page_last])
    if not len(missing):
        return 0
    gap_pages = max(int(disk.break_even_bytes // PAGE), 0)
    breaks = np.flatnonzero(np.diff(missing) > gap_pages + 1) + 1
    run_firsts = missing[np.r_[0, breaks]]
    run_lasts = missing[np.r_[breaks - 1, len(missing) - 1]] + 1
    # File offset of the first page asked about: the range starts ``lead`` bytes into it.
    origin = int(getattr(array, "offset", 0)) + skipped - lead
    # One request per seek's worth of bytes at least, so a run streams.
    buffer = bytearray(max(PAGE, int(disk.break_even_bytes) // PAGE * PAGE))
    view = memoryview(buffer)
    read = 0
    fd = os.open(filename, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        for run_first, run_last in zip(run_firsts.tolist(), run_lasts.tolist(), strict=True):
            position, end = origin + run_first * PAGE, origin + run_last * PAGE
            while position < end:
                got = os.preadv(fd, [view[: min(len(buffer), end - position)]], position)
                if got <= 0:
                    break
                position += got
                read += got
    finally:
        os.close(fd)
    return read


@dataclass(frozen=True)
class ReadPlan:
    """Groups of the asked ranges read as one span each, and the estimated seconds.

    Group ``g`` holds ranges ``firsts[g]`` to ``lasts[g]``, inclusive;
    ``missing[g]`` of its pages are not cached.
    """

    firsts: np.ndarray
    lasts: np.ndarray
    seconds: float
    missing: np.ndarray


def plan(
    starts: np.ndarray, ends: np.ndarray, resident: np.ndarray | None, lead: int,
    disk: DiskProfile, cpu_rate: float,
) -> ReadPlan:
    """Join sorted byte ranges ``[start, end)`` whose gaps cost less to read than to skip.

    ``resident`` is the page residency of the mapping (``resident_pages``),
    ``lead`` the byte offset of the ranges' origin in its first page. A gap is
    read through when its uncached pages streamed plus its bytes scored cost
    less than what skipping it adds: the seek to the next range (none if that
    range is cached) and copying that range out on its own, which a range read
    through is spared (it is scored where it is mapped).
    """
    starts = np.asarray(starts, dtype=np.int64)
    ends = np.asarray(ends, dtype=np.int64)
    if not len(starts):
        empty = np.zeros(0, dtype=np.int64)
        return ReadPlan(empty, empty, 0.0, empty)
    if resident is None:
        resident = np.zeros(int((lead + ends[-1] + PAGE - 1) // PAGE), dtype=bool)
    missing = np.concatenate([[0], np.cumsum(~resident)])  # missing[p] = uncached pages before p

    def uncached(first_byte: np.ndarray, last_byte: np.ndarray) -> np.ndarray:
        """Uncached pages among those holding bytes [first, last)."""
        first = (lead + first_byte) // PAGE
        last = np.maximum((lead + last_byte + PAGE - 1) // PAGE, first)
        last = np.minimum(last, len(resident))
        first = np.minimum(first, last)
        return missing[last] - missing[first]

    stream = 0.0 if math.isinf(disk.bytes_per_second) else 1.0 / disk.bytes_per_second
    gap_bytes = starts[1:] - ends[:-1]
    gap_missing = uncached(ends[:-1], starts[1:]) if len(gap_bytes) else np.zeros(0, dtype=np.int64)
    next_missing = uncached(starts[1:], ends[1:]) if len(gap_bytes) else np.zeros(0, dtype=np.int64)
    read_through = gap_missing * PAGE * stream + np.maximum(gap_bytes, 0) / cpu_rate
    next_bytes = (ends[1:] - starts[1:]) if len(gap_bytes) else np.zeros(0, dtype=np.int64)
    skip = np.where(next_missing > 0, disk.seek_seconds, 0.0) + next_bytes / cpu_rate
    join = (gap_bytes <= 0) | (read_through <= skip)
    breaks = np.flatnonzero(~join) + 1
    firsts = np.r_[0, breaks]
    lasts = np.r_[breaks - 1, len(starts) - 1]
    span_missing = uncached(starts[firsts], ends[lasts])
    seconds = float(
        (span_missing > 0).sum() * disk.seek_seconds
        + span_missing.sum() * PAGE * stream
        + (ends[lasts] - starts[firsts]).sum() / cpu_rate
    )
    return ReadPlan(firsts, lasts, seconds, span_missing)
