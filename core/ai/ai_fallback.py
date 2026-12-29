"""The server processes AI itself: everything in the server mode, and in the automatic one
what no processing computer can take (ADR 0003).

It is one more consumer of the same queue (core/ai/ai_jobs.py): it leases items
under its own device id and stores results through the same validation as a
worker's, so a worker and the server never both keep a result for an item.
It takes a library's items only while no processing computer that serves that
library is connected and accepting (core/ai_dispatch.Dispatcher.available),
one item at a time, and looks again before each: a computer that comes back
gets the queue as soon as the item in hand is done.

It yields to everything else: its thread runs at the lowest priority, waits
while the machine is under pressure (core/polite.PressureGate), caps the
threads the models may use, and unloads them after an idle period. Everything
it needs is injected (server.py builds it), so it imports nothing of Iris.
"""
from __future__ import annotations

import logging
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_logger = logging.getLogger("iris.ai_fallback")

#: A run of results is settled (faces grouped, search index rebuilt) at most this
#: often while the queue keeps it busy, and always when it goes idle.
SETTLE_EVERY_S = 300.0
#: With nothing to wait for, look again this often (a setting changed, nobody said so).
IDLE_RECHECK_S = 30.0


@dataclass
class Library:
    """One account's library as the fallback sees it."""

    user_id: int
    handle: Any                     # passed back to the callbacks as it came


@dataclass
class Outcome:
    stored: int = 0
    redundant: int = 0
    failed: int = 0


class ServerFallback:
    """``libraries()``: the libraries AI may run on now (mode automatic, not paused, consent).

    ``claim(library)``: lease one job or return None; a job is a dict with ``id``,
    ``media_id``, ``filename``, ``steps`` and ``model_name``.
    ``original(library, job)``: the original's path, or None.
    ``run(job, path, workdir)``: the pipeline's result for the file, or None.
    ``store(library, job, result)``: "stored", or "redundant" when someone was faster.
    ``fail(library, job, error)``, ``release(library, job)``, ``settle(library)``.
    ``available(user_id)``: a processing computer can take this library's work.
    ``wait(timeout)``: block until work may have arrived or ``timeout``; ``wake()`` ends a wait.
    ``next_deadline()``: seconds until a lease may need taking back, or None.
    ``sweep()``: take back overdue leases (core/ai_dispatch.Dispatcher.sweep).
    ``polite()``: make the calling thread yield (core/polite).
    ``calm(stop)``: wait while the machine is under pressure.
    ``threads()``: the most threads the models may use now; ``set_threads(n)``
    applies it and returns the previous value.
    ``idle_unload()``: seconds without work after which the models are unloaded;
    ``unload()`` does it; ``loaded()`` says whether they are.
    """

    def __init__(self, *, libraries: Callable[[], list[Library]], claim, original, run, store, fail,
                 release, settle, available: Callable[[int], bool], wait: Callable[[float | None], None],
                 wake: Callable[[], None],
                 next_deadline: Callable[[], float | None], sweep: Callable[[], Any],
                 polite: Callable[[], None], calm: Callable[[threading.Event], None],
                 threads: Callable[[], int], set_threads: Callable[[int], int],
                 idle_unload: Callable[[], float], unload: Callable[[], None], loaded: Callable[[], bool],
                 clock: Callable[[], float] = time.monotonic):
        self._libraries, self._claim, self._original, self._run = libraries, claim, original, run
        self._store, self._fail, self._release, self._settle = store, fail, release, settle
        self._available, self._wait, self._next_deadline, self._sweep = available, wait, next_deadline, sweep
        self._wake = wake
        self._polite, self._calm = polite, calm
        self._threads, self._set_threads = threads, set_threads
        self._idle_unload, self._unload, self._loaded = idle_unload, unload, loaded
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._dirty: dict[int, Library] = {}
        self._last_settle = clock()
        self._last_work = clock()
        self.current: str = ""        # the job in hand, for the administrator's page
        self.totals = Outcome()

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="iris-ai-fallback", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._wake()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _loop(self) -> None:
        self._polite()
        while not self._stop.is_set():
            try:
                worked = self.step()
            except Exception:
                _logger.exception("server AI fallback step failed")
                worked = False
            if worked:
                continue
            self._idle()

    # -- one pass ------------------------------------------------------------

    def step(self) -> bool:
        """Process at most one item of each library no computer can take; True if any was."""
        self._sweep()
        worked = False
        for library in self._libraries():
            if self._stop.is_set():
                break
            if self._available(library.user_id):
                continue
            job = self._claim(library.handle)
            if job is None:
                continue
            # A computer may have connected while the claim ran: it gets the item.
            if self._available(library.user_id):
                self._release(library.handle, job)
                continue
            self._process(library, job)
            worked = True
        now = self._clock()
        if worked:
            self._last_work = now
            if now - self._last_settle > SETTLE_EVERY_S:
                self._settle_all()
        else:
            self._settle_all()
        return worked

    def _process(self, library: Library, job: dict) -> None:
        self._calm(self._stop)
        self.current = job["id"]
        previous = self._set_threads(self._threads())
        try:
            path = self._original(library.handle, job)
            if path is None:
                self._fail(library.handle, job, "arquivo não encontrado")
                self.totals.failed += 1
                return
            with tempfile.TemporaryDirectory(prefix="iris-ai-server-") as scratch:
                result = self._run(job, Path(path), Path(scratch))
            if result is None:
                self._fail(library.handle, job, "o pipeline não conseguiu processar este arquivo")
                self.totals.failed += 1
                return
            outcome = self._store(library.handle, job, result)
            if outcome == "redundant":
                self.totals.redundant += 1
            else:
                self.totals.stored += 1
                self._dirty[library.user_id] = library
        except Exception as exc:
            _logger.warning("server AI fallback item failed job=%s error_type=%s", job["id"], type(exc).__name__)
            self.totals.failed += 1
            try:
                self._fail(library.handle, job, f"{type(exc).__name__}: {exc}")
            except Exception:
                _logger.exception("recording the failure failed")
        finally:
            self._set_threads(previous)
            self.current = ""

    def _settle_all(self) -> None:
        dirty, self._dirty = self._dirty, {}
        for library in dirty.values():
            try:
                self._settle(library.handle)
            except Exception:
                _logger.exception("settling a library after the server's AI failed")
        self._last_settle = self._clock()

    def _idle(self) -> None:
        """Wait for work, a lease to take back, or the moment to unload the models."""
        timeout = IDLE_RECHECK_S
        deadline = self._next_deadline()
        if deadline is not None:
            timeout = min(timeout, deadline)
        if self._loaded():
            left = self._idle_unload() - (self._clock() - self._last_work)
            if left <= 0:
                self._unload()
            else:
                timeout = min(timeout, left)
        self._wait(max(0.05, timeout))
