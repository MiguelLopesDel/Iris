"""Handing AI work to processing computers, and taking it back, on learned deadlines.

With the instance in the automatic mode (ADR 0003) a processing computer gets
an item the moment it arrives, and the server processes it itself when no
computer can: none is connected, all are paused, or the one that took it went
quiet. This module decides; it touches no database. The server injects what
acting on a decision takes (``revoke``: give a lease back to the queue).

How work moves:

* A worker holds a claim open (long-poll). While it does, it is *connected*:
  a new item is handed to it at once, and the server does not process it.
* It acknowledges each item once downloaded (first confirmation), then sends
  heartbeats while its models run, and finally the results (second
  confirmation). A heartbeat may report how long the models took for which
  items, and says which of the items it holds are still its own.
* An item whose worker stopped sending heartbeats is revoked: its lease goes
  back to the queue and the worker is suspect until it shows life again.
* An item whose acknowledgement or result is overdue while its worker keeps
  sending heartbeats stays with it: the worker is slow, not gone. Its deadline
  is re-armed with twice the allowance (as TCP backs off its timer), and the
  worker no longer counts as accepting until the item is done, so new work
  goes elsewhere meanwhile. Past the ceiling since it was handed, it is revoked.

No deadline here is a fixed number of seconds. Each one is learned per worker
from what that worker did, the way TCP learns its retransmission timeout: an
exponentially weighted mean and mean deviation of the measured times, and a
deadline of ``mean + SPREAD_K * deviation``. Times are kept per model and per
kind of media (a video takes longer than a picture, a new model may be slower)
and only for the worker that produced them: other hardware, other load, other
numbers. Until a time was measured there is no deadline for it; liveness then
comes from the connection and the heartbeats alone.

The constants below are safety rails, not the timing model: they bound what
the learned numbers may become (a deadline is never below a few seconds, nor
above hours), and give the cadence of messages before anything was measured.
"""
from __future__ import annotations

import asyncio
import math
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

# -- Safety rails (see the module docstring) --------------------------------

#: Longest a claim is held open; proxies close requests idle for about a minute.
LONG_POLL_MAX_S = 25.0
#: A held claim looks again this often, for work no one announced (a setting changed).
LONG_POLL_RECHECK_S = 5.0
#: Weight of a new sample in the mean, and in the mean deviation (TCP's 1/8 and 1/4).
MEAN_GAIN = 0.125
SPREAD_GAIN = 0.25
#: Deviations of margin a deadline gives over the mean (TCP's RTO uses 4).
SPREAD_K = 4.0
#: Bounds of any learned deadline.
DEADLINE_FLOOR_S = 2.0
DEADLINE_CEILING_S = 6 * 3600.0
#: Heartbeats come about this many round trips apart, within these bounds.
HEARTBEAT_RTTS = 8.0
HEARTBEAT_MIN_S = 1.0
HEARTBEAT_MAX_S = 10.0
#: Before the gaps between heartbeats were measured, this many missed ones mean silence.
MISSED_HEARTBEATS = 3
#: Gaps measured before the learned silence bound replaces the count above.
MIN_GAP_SAMPLES = 4
#: Bounds of the time a worker has to poll again after a held claim ended.
REPOLL_GRACE_FLOOR_S = 3.0
REPOLL_GRACE_CEILING_S = 60.0
#: Download sizes below this count as this much: a tiny file still costs a round trip.
MIN_DOWNLOAD_MIB = 0.25

_VIDEO = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".3gp", ".ogv", ".gif"}
_PICTURE = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff", ".avif", ".svg"}


def media_kind(filename: str) -> str:
    """"picture", "video" or "other": kinds whose processing times are kept apart."""
    suffix = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if suffix in _VIDEO:
        return "video"
    if suffix in _PICTURE:
        return "picture"
    return "other"


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass
class Estimate:
    """A measured time: weighted mean and mean deviation, as TCP keeps its round trip."""

    mean: float | None = None
    spread: float = 0.0
    samples: int = 0

    def observe(self, value: float) -> None:
        value = max(0.0, float(value))
        if not math.isfinite(value):
            return
        if self.mean is None:
            self.mean, self.spread = value, value / 2
        else:
            self.spread += SPREAD_GAIN * (abs(value - self.mean) - self.spread)
            self.mean += MEAN_GAIN * (value - self.mean)
        self.samples += 1

    def bound(self) -> float | None:
        """The time it should not exceed, or None while nothing was measured."""
        if self.mean is None:
            return None
        return _clamp(self.mean + SPREAD_K * self.spread, DEADLINE_FLOOR_S, DEADLINE_CEILING_S)


@dataclass
class _Item:
    job_id: str
    device_id: str
    kind: str
    size: int
    model: str
    phase: str = "sent"          # "sent" -> "acked" -> "processed"
    since: float = 0.0           # when its current phase started
    deadline: float | None = None
    allowance: float = 0.0       # what the current deadline gave, from its start
    late: int = 0                # deadlines missed while the worker stayed alive
    handed_at: float = 0.0


@dataclass
class _Worker:
    device_id: str
    dispatch: bool = False        # speaks this protocol (ack, heartbeats)
    serves: frozenset[int] = frozenset()
    paused: str = ""
    polling: int = 0              # claims held open right now
    poll_ended: float | None = None  # an empty held claim ended then: the next one is due
    last_contact: float = 0.0
    last_heartbeat: float | None = None
    suspect: bool = False         # missed a deadline: not counted on until it shows life
    rtt: Estimate = field(default_factory=Estimate)
    repoll: Estimate = field(default_factory=Estimate)
    gaps: Estimate = field(default_factory=Estimate)
    download: Estimate = field(default_factory=Estimate)       # seconds per MiB
    processing: dict[tuple[str, str], Estimate] = field(default_factory=dict)  # (model, kind)

    def heartbeat_interval(self) -> float:
        rtt = self.rtt.mean
        if rtt is None:
            return HEARTBEAT_MAX_S / 2
        return _clamp(HEARTBEAT_RTTS * (rtt + 2 * self.rtt.spread), HEARTBEAT_MIN_S, HEARTBEAT_MAX_S)

    def silence_bound(self) -> float:
        if self.gaps.samples >= MIN_GAP_SAMPLES and (bound := self.gaps.bound()) is not None:
            return max(bound, self.heartbeat_interval())
        return MISSED_HEARTBEATS * self.heartbeat_interval()

    def repoll_grace(self) -> float:
        bound = self.repoll.bound()
        if bound is None:
            bound = (self.rtt.bound() or 0.0) * 2
        return _clamp(bound, REPOLL_GRACE_FLOOR_S, REPOLL_GRACE_CEILING_S)


class Dispatcher:
    """In-memory state of who holds what; thread-safe, one per server.

    ``revoke(job_id, device_id)`` gives one item's lease back to the queue; it
    is called outside the lock. ``clock`` is monotonic seconds (tests pass one).
    """

    def __init__(self, revoke: Callable[[str, str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self._revoke = revoke
        self._clock = clock
        self._lock = threading.Lock()
        self._workers: dict[str, _Worker] = {}
        self._items: dict[str, _Item] = {}
        self._taken: dict[str, str] = {}   # job id -> device it was taken from
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future]] = []
        self._wake = threading.Condition(self._lock)
        self._generation = 0
        #: Rails the HTTP layer needs (it does not import this module).
        self.long_poll_max = LONG_POLL_MAX_S
        self.long_poll_recheck = LONG_POLL_RECHECK_S

    # -- what workers say ------------------------------------------------------

    def seen(self, device_id: str, *, dispatch: bool, serves: Iterable[int], paused: str) -> None:
        """Any request of a worker: what it may serve now and whether it is paused."""
        now = self._clock()
        with self._lock:
            worker = self._worker(device_id)
            worker.dispatch = worker.dispatch or dispatch
            worker.serves = frozenset(serves)
            worker.paused = paused
            worker.last_contact = now
            if worker.poll_ended is not None and not worker.polling:
                worker.repoll.observe(now - worker.poll_ended)
                worker.poll_ended = None

    def poll_started(self, device_id: str) -> None:
        with self._lock:
            self._worker(device_id).polling += 1

    def poll_ended(self, device_id: str, *, handed_work: bool) -> None:
        """A held claim answered. Empty, the worker is expected back within its re-poll grace;
        with work, it is busy and its heartbeats say it is alive."""
        now = self._clock()
        with self._lock:
            worker = self._worker(device_id)
            worker.polling = max(0, worker.polling - 1)
            worker.last_contact = now
            worker.poll_ended = now if not worker.polling and not handed_work else None

    def contact(self, device_id: str) -> None:
        """Any other request of a worker (a result, a failure, a flush) is a sign of life."""
        with self._lock:
            if (worker := self._workers.get(device_id)) is not None:
                worker.last_contact = self._clock()

    def gone(self, device_id: str) -> None:
        """The worker said it stops (or was signed out): it is no longer counted on."""
        with self._lock:
            self._workers.pop(device_id, None)
        self.notify()

    def handed(self, device_id: str, jobs: Iterable[dict]) -> None:
        """Items just leased to a worker that speaks this protocol: they wait for its ack."""
        now = self._clock()
        with self._lock:
            worker = self._worker(device_id)
            for job in jobs:
                item = _Item(job["id"], device_id, media_kind(job.get("filename", "")),
                             int(job.get("size") or 0), str(job.get("model_name") or ""), since=now,
                             handed_at=now)
                self._items[item.job_id] = item
            self._schedule_downloads(worker, now)

    def acked(self, device_id: str, job_ids: Iterable[str], rtt: float | None = None) -> None:
        """First confirmation: the worker has these items' files."""
        now = self._clock()
        with self._lock:
            worker = self._alive(device_id, now, rtt)
            acked_any = False
            for job_id in job_ids:
                item = self._items.get(job_id)
                if item is None or item.device_id != device_id or item.phase != "sent":
                    continue
                worker.download.observe((now - item.since) / max(item.size / 2**20, MIN_DOWNLOAD_MIB))
                item.phase, item.since, item.deadline, item.late = "acked", now, None, 0
                acked_any = True
            if acked_any:
                # Files come one after another: the next one's download starts now.
                waiting = self._waiting(worker)
                if waiting:
                    waiting[0].since = now
            self._schedule_downloads(worker, now)
            self._schedule_processing(worker, now)
        self.notify()

    def interval(self, device_id: str) -> float:
        """How often this worker should send heartbeats (from its measured round trip)."""
        with self._lock:
            return self._worker(device_id).heartbeat_interval()

    def heartbeat(self, device_id: str, job_ids: Iterable[str], *, rtt: float | None = None,
                  processed: Iterable[str] = (), seconds: float | None = None) -> tuple[list[str], float]:
        """A worker is alive; ``processed`` items took ``seconds`` of its models together.

        Returns which of ``job_ids`` are still its own, and the interval for its next heartbeat.
        """
        now = self._clock()
        processed = [job_id for job_id in processed if job_id]
        with self._lock:
            worker = self._alive(device_id, now, rtt)
            if processed and seconds is not None:
                self._learn_processing(worker, processed, seconds)
            for job_id in processed:
                item = self._items.get(job_id)
                if item is not None and item.device_id == device_id:
                    item.phase, item.since, item.deadline, item.late = "processed", now, None, 0
            self._schedule_processing(worker, now)
            mine = [job_id for job_id in job_ids
                    if (item := self._items.get(job_id)) is not None and item.device_id == device_id]
            return mine, worker.heartbeat_interval()

    def finished(self, job_id: str, device_id: str | None = None) -> None:
        """A result or a failure arrived for the item: it is settled (from ``device_id``'s
        side only, when given: an item another device holds now stays tracked)."""
        with self._lock:
            item = self._items.get(job_id)
            if item is not None and device_id is not None and item.device_id != device_id:
                return
            self._items.pop(job_id, None)
            self._taken.pop(job_id, None)
            if item is not None and (worker := self._workers.get(item.device_id)) is not None:
                worker.suspect = False
                self._schedule_processing(worker, self._clock())

    def taken_from(self, job_id: str) -> str:
        """The worker an item was taken back from, if it was ("" otherwise)."""
        with self._lock:
            return self._taken.get(job_id, "")

    # -- what the server asks ----------------------------------------------------

    def available(self, user_id: int) -> bool:
        """Whether a processing computer can take this library's work right now."""
        now = self._clock()
        with self._lock:
            return any(self._counts(worker, user_id, now) for worker in self._workers.values())

    def connected(self) -> list[str]:
        now = self._clock()
        with self._lock:
            return [w.device_id for w in self._workers.values() if self._present(w, now)]

    def sweep(self) -> list[tuple[str, str]]:
        """Revoke overdue items and those of silent workers; returns what was revoked."""
        now = self._clock()
        revoked: list[tuple[str, str]] = []
        with self._lock:
            for item in list(self._items.values()):
                worker = self._workers.get(item.device_id)
                overdue = item.deadline is not None and now > item.deadline
                silent = worker is None or self._silent(worker, now)
                if overdue and not silent and now - item.handed_at < DEADLINE_CEILING_S:
                    # Slow but alive: it keeps the item, with twice the time.
                    item.late += 1
                    item.allowance = min(2 * max(item.allowance, DEADLINE_FLOOR_S), DEADLINE_CEILING_S)
                    item.deadline = now + item.allowance
                    continue
                if overdue or silent:
                    del self._items[item.job_id]
                    self._taken[item.job_id] = item.device_id
                    revoked.append((item.job_id, item.device_id))
                    if worker is not None:
                        worker.suspect = True
        for job_id, device_id in revoked:
            if self._revoke is not None:
                self._revoke(job_id, device_id)
        if revoked:
            self.notify()
        return revoked

    def next_deadline(self) -> float | None:
        """Seconds until the next item or worker may need taking back, or None."""
        now = self._clock()
        with self._lock:
            moments = [item.deadline for item in self._items.values() if item.deadline is not None]
            for item in self._items.values():
                worker = self._workers.get(item.device_id)
                if worker is not None:
                    moments.append(self._last_sign(worker) + worker.silence_bound())
        return max(0.0, min(moments) - now) if moments else None

    def describe(self) -> dict:
        """For the administrator's page: who is connected, who holds how much."""
        now = self._clock()
        with self._lock:
            held: dict[str, int] = {}
            for item in self._items.values():
                held[item.device_id] = held.get(item.device_id, 0) + 1
            return {
                "connected": [w.device_id for w in self._workers.values() if self._present(w, now)],
                "accepting": [w.device_id for w in self._workers.values()
                              if self._present(w, now) and not w.paused and not w.suspect
                              and not self._behind(w)],
                "held": held,
            }

    # -- waking whoever waits for work ---------------------------------------------

    def notify(self) -> None:
        """Work may have arrived (an upload, a revoked lease): wake held claims and the server."""
        with self._lock:
            self._generation += 1
            waiters, self._waiters = self._waiters, []
            self._wake.notify_all()
        for loop, future in waiters:
            loop.call_soon_threadsafe(_resolve, future)

    async def wait_for_work(self, timeout: float) -> None:
        """Return when notified or after ``timeout`` seconds (async, for a held claim)."""
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        with self._lock:
            self._waiters.append((loop, future))
        try:
            await asyncio.wait_for(future, timeout=max(0.0, timeout))
        except TimeoutError:
            pass
        finally:
            with self._lock:
                self._waiters = [(lp, f) for lp, f in self._waiters if f is not future]

    def wait(self, timeout: float | None) -> None:
        """Block the calling thread until notified or ``timeout`` (for the server's own worker)."""
        with self._lock:
            generation = self._generation
            self._wake.wait_for(lambda: self._generation != generation, timeout=timeout)

    # -- inside the lock -------------------------------------------------------------

    def _worker(self, device_id: str) -> _Worker:
        worker = self._workers.get(device_id)
        if worker is None:
            worker = self._workers[device_id] = _Worker(device_id)
        return worker

    def _alive(self, device_id: str, now: float, rtt: float | None) -> _Worker:
        worker = self._worker(device_id)
        if worker.last_heartbeat is not None:
            worker.gaps.observe(now - worker.last_heartbeat)
        worker.last_heartbeat = now
        worker.last_contact = now
        worker.suspect = False
        if rtt is not None:
            worker.rtt.observe(rtt)
        return worker

    def _last_sign(self, worker: _Worker) -> float:
        return max(worker.last_contact, worker.last_heartbeat or 0.0)

    def _silent(self, worker: _Worker, now: float) -> bool:
        if worker.polling:
            return False
        return now - self._last_sign(worker) > worker.silence_bound()

    def _present(self, worker: _Worker, now: float) -> bool:
        if not worker.dispatch:
            return False
        if worker.polling:
            return True
        holding = any(item.device_id == worker.device_id for item in self._items.values())
        if holding:
            return not self._silent(worker, now)
        return now - worker.last_contact <= worker.repoll_grace()

    def _counts(self, worker: _Worker, user_id: int, now: float) -> bool:
        return (self._present(worker, now) and not worker.paused and not worker.suspect
                and user_id in worker.serves and not self._behind(worker))

    def _behind(self, worker: _Worker) -> bool:
        """Missed a deadline on an item it still holds (slow, not gone)."""
        return any(i.late for i in self._items.values() if i.device_id == worker.device_id)

    def _waiting(self, worker: _Worker) -> list[_Item]:
        return sorted((i for i in self._items.values() if i.device_id == worker.device_id and i.phase == "sent"),
                      key=lambda i: i.since)

    def _schedule_downloads(self, worker: _Worker, now: float) -> None:
        """Downloads are one after another: only the one in progress has a deadline,
        from when it started and what a MiB takes this worker."""
        waiting = self._waiting(worker)
        rate = worker.download.bound()
        if not waiting or rate is None:
            return
        item = waiting[0]
        if item.late:
            return
        item.allowance = _clamp(rate * max(item.size / 2**20, MIN_DOWNLOAD_MIB), DEADLINE_FLOOR_S, DEADLINE_CEILING_S)
        item.deadline = item.since + item.allowance

    def _schedule_processing(self, worker: _Worker, now: float) -> None:
        """Once every item of the batch has its file, the models start: one deadline for all of them.

        Unknown while any of their kinds was never measured on this worker with this model.
        """
        mine = [i for i in self._items.values() if i.device_id == worker.device_id]
        if not mine or any(i.phase == "sent" for i in mine):
            return
        running = [i for i in mine if i.phase == "acked"]
        if not running:
            return
        total = 0.0
        for item in running:
            bound = worker.processing.get((item.model, item.kind), Estimate()).bound()
            if bound is None:
                for other in running:
                    other.deadline = None
                return
            total += bound
        start = max(i.since for i in running)
        allowance = _clamp(total, DEADLINE_FLOOR_S, DEADLINE_CEILING_S)
        for item in running:
            if not item.late:
                item.allowance, item.deadline = allowance, start + allowance

    def _learn_processing(self, worker: _Worker, job_ids: list[str], seconds: float) -> None:
        """Split a batch's model time over its items: by what each kind is known to take.

        A batch of one kind teaches that kind directly. In a mixed batch, the
        kinds already measured keep their share and the rest goes, evenly, to
        the one kind not measured yet; with more than one unknown nothing is learned.
        """
        items = [self._items[j] for j in job_ids if j in self._items]
        if not items or seconds <= 0:
            return
        groups: dict[tuple[str, str], int] = {}
        for item in items:
            groups[(item.model, item.kind)] = groups.get((item.model, item.kind), 0) + 1
        if len(groups) == 1:
            key, count = next(iter(groups.items()))
            worker.processing.setdefault(key, Estimate()).observe(seconds / count)
            return
        known = {key: worker.processing[key].mean for key in groups
                 if key in worker.processing and worker.processing[key].mean is not None}
        unknown = [key for key in groups if key not in known]
        if len(unknown) > 1:
            return
        if not unknown:
            expected = sum(known[key] * count for key, count in groups.items())
            if expected <= 0:
                return
            for key in groups:
                worker.processing[key].observe(seconds * known[key] / expected)
            return
        rest = seconds - sum(known[key] * groups[key] for key in known)
        if rest > 0:
            worker.processing.setdefault(unknown[0], Estimate()).observe(rest / groups[unknown[0]])


def _resolve(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)
