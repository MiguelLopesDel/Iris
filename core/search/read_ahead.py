"""Reading ahead, into the kernel's page cache, what a person is about to open.

Someone who opens an item of a set (the gallery, an album, a search) usually
goes on to its neighbours; someone scrolling a grid goes on to the next page.
On a hard disk each of those costs seeks: the next page's thumbnails and the
inodes of its originals, a neighbour's row and its original. Read while the
disk has nothing else to do, the next click finds them in memory.

The memory is the kernel's page cache, which gives pages back the moment
anything else wants them: nothing read here is kept in Python. Each file is
read in chunks into one reused buffer.

The server is shared by many people on one disk, so read-ahead only fills the
gaps between real requests:

* **Never ahead of a request.** One worker thread, at the idle I/O class and
  the lowest CPU priority (core/polite). Before each chunk it waits while any
  request is in progress or ended less than ``quiet_s`` ago (:data:`REQUESTS`,
  counted by the server for every request). A request that arrives meanwhile
  finds at most one chunk of read-ahead in the disk's queue.
* **Bounded.** A byte budget per read-ahead, a cap on the read-aheads waiting,
  and one per session: a newer one (the person moved on) replaces the waiting
  one and stops the running one at its next chunk.
* **Dropped, not delayed.** A read-ahead that could not start within
  ``max_age_s`` is no longer about what the person looks at: it is dropped, as
  is any while the machine is already under disk or CPU pressure. A ``small``
  one (a page of thumbnails, a few reads) is kept under pressure: a disk
  shared with other services is always under some, and that is when the next
  page costs the most without it.
* **Except what every list reads.** A ``patient`` read-ahead is not a guess
  about one person's next click but a small index all of a library's lists
  share (record_catalog.short_column_reads), read once when the library opens.
  It also waits for quiet moments, but is kept until it is done, and between
  its pieces the guesses waiting go first.
* **Off** with the ``read_ahead`` instance setting.

The thumbnails of the page just served are another matter (:class:`PageReads`):
they are no guess, the client asks for them right away.

``posix_fadvise(WILLNEED)`` is not used for the guesses: it queues the whole
range at once and cannot be withdrawn, so a request arriving right after would
wait behind all of it. Chunks read one at a time keep that wait to one chunk.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import count

from core.instance.polite import Foreground, make_current_thread_polite

logger = logging.getLogger("iris.read_ahead")

#: The requests in progress, counted by the server (one per HTTP request).
REQUESTS = Foreground(
    quiet_s=float(os.environ.get("IRIS_READ_AHEAD_QUIET_S", "") or 0.15)
)

CHUNK = 256 * 1024


@dataclass(frozen=True)
class Read:
    """Bytes of a file to bring into the page cache.

    ``offset`` below zero counts from the end (a video's index is often there);
    ``length`` None reads to the end. The budget cuts what is left.
    """

    path: str
    offset: int = 0
    length: int | None = None


@dataclass(frozen=True)
class Call:
    """Work that warms something other than a file range (a page's rows)."""

    run: Callable[[], object]


Piece = Read | Call
Plan = Callable[[], Iterable[Piece]]


@dataclass
class Job:
    session: Hashable
    plan: Plan
    budget: int
    created: float
    number: int
    # The scheduling request's context: the plan reads the library it was for.
    context: contextvars.Context
    # Kept until done, whatever its age or the machine's pressure; others go first.
    patient: bool = False
    # A few reads: worth doing on a machine under pressure too.
    small: bool = False
    spent: int = 0


@dataclass
class Stats:
    scheduled: int = 0
    replaced: int = 0
    dropped_old: int = 0
    dropped_full: int = 0
    dropped_busy: int = 0
    stopped: int = 0
    finished: int = 0
    bytes_read: int = 0
    reads: list[tuple[str, int, int]] = field(default_factory=list)


class ReadAhead:
    """A queue of read-aheads, one per session, served by one polite thread.

    ``record_reads`` keeps each range read in ``stats.reads`` (measurements
    and tests only).
    """

    def __init__(
        self,
        *,
        requests: Foreground = REQUESTS,
        enabled: Callable[[], bool] = lambda: True,
        machine_busy: Callable[[], bool] = lambda: False,
        chunk: int = CHUNK,
        max_age_s: float = 5.0,
        max_pending: int = 16,
        poll_s: float = 0.02,
        clock: Callable[[], float] = time.monotonic,
        record_reads: bool = False,
    ) -> None:
        self._requests = requests
        self._enabled = enabled
        self._machine_busy = machine_busy
        self._chunk = chunk
        self.max_age_s = max_age_s
        self._max_pending = max_pending
        self._poll_s = poll_s
        self._clock = clock
        self._record_reads = record_reads
        self._numbers = count(1)
        self._lock = threading.Condition()
        self._pending: OrderedDict[Hashable, Job] = OrderedDict()
        self._latest: dict[Hashable, int] = {}
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._buffer = memoryview(bytearray(chunk))
        self.stats = Stats()

    # ── Scheduling (request threads) ─────────────────────────────────────────

    def schedule(self, session: Hashable, plan: Plan, *, budget: int, patient: bool = False, small: bool = False) -> bool:
        """Queue ``plan`` for ``session``, replacing that session's earlier one.

        Cheap and never blocking: the plan runs on the worker, so it may stat
        and read; here nothing is touched but the queue. The plan runs in a
        copy of the caller's context (the request's user and library).
        ``patient``: wait for quiet as long as it takes instead of being dropped.
        ``small``: not dropped for the machine's pressure.
        """
        if budget <= 0 or not self._enabled():
            return False
        with self._lock:
            job = Job(
                session, plan, budget, self._clock(), next(self._numbers), contextvars.copy_context(), patient, small
            )
            if self._pending.pop(session, None) is not None or session in self._latest:
                self.stats.replaced += 1
            self._latest[session] = job.number
            self._pending[session] = job
            guesses = [key for key, waiting in self._pending.items() if not waiting.patient]
            for oldest in guesses[: max(len(guesses) - self._max_pending, 0)]:
                self._forget(self._pending.pop(oldest))
                self.stats.dropped_full += 1
            self.stats.scheduled += 1
            self._lock.notify()
        return True

    # ── Worker ───────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stopping.clear()
        self._thread = threading.Thread(target=self._serve, name="iris-read-ahead", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stopping.set()
        with self._lock:
            self._lock.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _serve(self) -> None:
        make_current_thread_polite()
        while not self._stopping.is_set():
            job = self._take(wait=True)
            if job is not None:
                self._run(job)

    def run_pending(self) -> int:
        """Run what is queued on the calling thread, newest first; the count run (tests)."""
        ran = 0
        while (job := self._take(wait=False)) is not None:
            self._run(job)
            ran += 1
        return ran

    def _take(self, *, wait: bool, patient: bool = True) -> Job | None:
        """The next job to run; without ``patient``, only one that is not."""
        with self._lock:
            while not self._pending:
                if not wait or self._stopping.is_set():
                    return None
                self._lock.wait(1.0)
            # Newest first: the last thing someone asked for is the likeliest next.
            newest = next((key for key in reversed(self._pending) if not self._pending[key].patient), None)
            if newest is not None:
                return self._pending.pop(newest)
            return self._pending.popitem(last=True)[1] if patient else None

    def _forget(self, job: Job) -> None:
        if self._latest.get(job.session) == job.number:
            del self._latest[job.session]

    def _current(self, job: Job) -> bool:
        with self._lock:
            return self._latest.get(job.session) == job.number

    def _turn(self, job: Job) -> bool:
        """Wait for a moment without requests; False when the job should end instead."""
        while True:
            if self._stopping.is_set() or not self._current(job):
                self.stats.stopped += 1
                return False
            if not self._enabled():
                self.stats.stopped += 1
                return False
            if not self._requests.busy():
                return True
            if not job.patient and self._clock() - job.created > self.max_age_s:
                self.stats.dropped_old += 1
                return False
            self._stopping.wait(self._poll_s)

    def _run(self, job: Job) -> None:
        try:
            if not job.patient and self._clock() - job.created > self.max_age_s:
                self.stats.dropped_old += 1
                return
            if not (job.patient or job.small) and self._machine_busy():
                self.stats.dropped_busy += 1
                return
            pieces: Iterator[Piece] = job.context.run(lambda: iter(job.plan()))
            while job.spent < job.budget:
                while job.patient and (guess := self._take(wait=False, patient=False)) is not None:
                    self._run(guess)
                if not self._turn(job):
                    return
                piece = job.context.run(next, pieces, None)
                if piece is None:
                    self.stats.finished += 1
                    return
                if isinstance(piece, Call):
                    job.context.run(piece.run)
                elif not self._read(job, piece):
                    return
            self.stats.finished += 1
        except Exception as exc:  # read-ahead is a guess: a failure only means no gain
            logger.debug("read-ahead failed: %s", exc)
        finally:
            with self._lock:
                self._forget(job)

    def _read(self, job: Job, piece: Read) -> bool:
        """Read ``piece`` chunk by chunk, within the budget; False when the job should end."""
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(piece.path, flags | getattr(os, "O_NOATIME", 0))
        except PermissionError:
            try:
                fd = os.open(piece.path, flags)
            except OSError:
                return True
        except OSError:
            return True  # gone or never there: nothing to warm
        try:
            size = os.fstat(fd).st_size
            start = piece.offset if piece.offset >= 0 else max(0, size + piece.offset)
            end = size if piece.length is None else min(size, start + piece.length)
            end = min(end, start + job.budget - job.spent)
            position = start
            try:
                while position < end:
                    if position > start and not self._turn(job):
                        return False
                    n = min(self._chunk, end - position)
                    got = os.preadv(fd, [self._buffer[:n]], position)
                    if got <= 0:
                        break
                    position += got
                    job.spent += got
                    self.stats.bytes_read += got
            finally:
                if self._record_reads and position > start:
                    self.stats.reads.append((piece.path, start, position))
            return True
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


# A gap up to this many bytes between two reads is read through: a hard disk
# streams it in less time than it takes to move over it.
_JOIN_GAP = 256 * 1024


# The kernel cuts a longer request short, to its read-ahead window (128 KB by
# default) or the disk's largest transfer. Asked in a row, they merge in its queue.
_ADVISED = 128 * 1024


def joined(reads: Iterable[Read], gap: int = _JOIN_GAP) -> list[Read]:
    """``reads`` in file order, those close to each other made one; whole files as they are."""
    ranges: list[tuple[str, int, int]] = []
    whole: list[Read] = []
    for read in reads:
        if read.length is None:
            whole.append(read)
        else:
            ranges.append((read.path, read.offset, read.offset + read.length))
    spans: list[tuple[str, int, int]] = []
    for path, start, end in sorted(ranges):
        if spans and spans[-1][0] == path and start <= spans[-1][2] + gap:
            spans[-1] = (path, spans[-1][1], max(spans[-1][2], end))
        else:
            spans.append((path, start, end))
    return [Read(path, start, end - start) for path, start, end in spans] + whole


class PageReads:
    """Asks the kernel for what a page just served is about to be asked for.

    The requests that follow a list come at once, so nothing waits for a quiet
    moment here: each range is queued with ``posix_fadvise(WILLNEED)``, which
    returns before the disk has read it. Bounded: a page's ranges only, a cap on
    the bytes of one page, and past ``max_waiting`` pages a page is let go (its
    requests then read for themselves, as they would anyway).
    """

    def __init__(self, *, budget: int = 8 * 1024**2, max_waiting: int = 16) -> None:
        self._budget = budget
        self._waiting = threading.BoundedSemaphore(max_waiting)
        self._workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="iris-page-reads")

    def submit(self, plan: Callable[[], Iterable[Read]]) -> Future | None:
        """Run ``plan`` and ask for its ranges, off the calling thread and in its context."""
        if not hasattr(os, "posix_fadvise") or not self._waiting.acquire(blocking=False):
            return None
        try:
            return self._workers.submit(contextvars.copy_context().run, self._ask, plan)
        except RuntimeError:  # the process is ending
            self._waiting.release()
            return None

    def _ask(self, plan: Callable[[], Iterable[Read]]) -> None:
        try:
            left = self._budget
            for read in plan():
                if read.length is None:
                    continue  # its own file: opening it here is the seek its request pays
                length = min(read.length, left)
                if length <= 0:
                    break
                fd = os.open(read.path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
                try:
                    for start in range(read.offset, read.offset + length, _ADVISED):
                        size = min(_ADVISED, read.offset + length - start)
                        os.posix_fadvise(fd, start, size, os.POSIX_FADV_WILLNEED)
                finally:
                    os.close(fd)
                left -= length
        except Exception as exc:  # only a head start: the requests read for themselves
            logger.debug("a page's thumbnails were not asked for ahead: %s", exc)
        finally:
            self._waiting.release()


@dataclass
class _Shown:
    window: tuple[int, ...]
    # The items opened in the latest burst, as indices into ``window``.
    low: int | None = None
    high: int | None = None
    step: int = 0
    at: float = float("-inf")


class SetWindows:
    """The part of a set each session was last shown, to find an item's neighbours.

    A detail request names one item; the set it was opened from is the last
    list the same session was served. Kept small: a window around the page
    served, for a bounded number of sessions.

    Items opened within ``burst_s`` of each other are one opening: a viewer
    that loads the neighbours of the item shown (the app's pager does) asks for
    three items at once, and the guess is then what lies beyond all three.
    """

    def __init__(
        self,
        *,
        sessions: int = 128,
        window: int = 600,
        reach: int = 2,
        burst_s: float = 0.5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sessions = sessions
        self._window = window
        self._reach = reach
        self._burst_s = burst_s
        self._clock = clock
        self._lock = threading.Lock()
        self._sets: OrderedDict[Hashable, _Shown] = OrderedDict()

    def remember(self, session: Hashable, positions, start: int, end: int) -> None:
        """Keep ``positions`` around ``[start, end)`` (the slice served) for ``session``."""
        total = len(positions)
        margin = max(0, (self._window - (end - start)) // 2)
        low = max(0, start - margin)
        high = min(total, max(end, low) + margin)
        window = tuple(int(p) for p in positions[low:high][: self._window])
        with self._lock:
            self._sets[session] = _Shown(window)
            self._sets.move_to_end(session)
            while len(self._sets) > self._sessions:
                self._sets.popitem(last=False)

    def opened(self, session: Hashable, position: int) -> list[int]:
        """``position`` was opened: the items to warm, nearest first.

        Going forward (this opening lies after the previous one), up to
        ``reach`` items ahead come first and one behind; going back, the
        reverse; otherwise both sides in turn. Empty when the item is not in
        the session's set.
        """
        with self._lock:
            shown = self._sets.get(session)
            if shown is None:
                return []
            try:
                here = shown.window.index(int(position))
            except ValueError:
                return []
            now = self._clock()
            if shown.low is not None and shown.high is not None and now - shown.at <= self._burst_s:
                shown.low, shown.high = min(shown.low, here), max(shown.high, here)
            else:
                if shown.low is not None and shown.high is not None:
                    centre = (shown.low + shown.high) / 2
                    shown.step = (here > centre) - (here < centre)
                shown.low = shown.high = here
            shown.at = now
            low, high, step, window = shown.low, shown.high, shown.step, shown.window
        ahead = [high + d for d in range(1, self._reach + 1)]
        behind = [low - d for d in range(1, self._reach + 1)]
        if step > 0:
            order = ahead + behind[:1]
        elif step < 0:
            order = behind + ahead[:1]
        else:
            order = [i for pair in zip(ahead, behind, strict=True) for i in pair]
        return [window[i] for i in order if 0 <= i < len(window)]
