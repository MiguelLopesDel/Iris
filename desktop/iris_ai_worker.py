#!/usr/bin/env python3
"""iris-ai-worker: compute on this computer the AI a GPU-less server skips.

Signs in as a device of one account and processes that library's items that
have no AI data yet (see core/ai/ai_jobs.py): it claims a batch, downloads the
originals, runs the indexer pipeline the server would run -- same model, CLIP
embedding, OCR, taxonomy and faces -- on a scratch database, and posts the
results back. The server rebuilds its search indices once per batch.

Needs this repository and its Python environment with the models' runtime
(PyTorch, preferably with CUDA); run it with that environment's python:

  python desktop/iris_ai_worker.py login https://iris.example
  python desktop/iris_ai_worker.py status       # what it is doing, how many items wait
  python desktop/iris_ai_worker.py once         # work until the queue is empty
  python desktop/iris_ai_worker.py run          # keep checking for new uploads
  python desktop/iris_ai_worker.py pause [--for 2h]   # give the GPU back, for a game say
  python desktop/iris_ai_worker.py resume
  python desktop/iris_ai_worker.py install-service [--enable]
"""
from __future__ import annotations

import argparse
import contextlib
import getpass
import hashlib
import json
import os
import signal
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_for
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import iris_sync  # noqa: E402
from iris_sync import Client, SyncError  # noqa: E402

from core.ai.ai_pipeline import Pipeline, onnx_on_cpu_warning, read_results  # noqa: E402,F401


class WorkerConfig(iris_sync.Config):
    APP = "iris-ai-worker"


TEXT_COLUMNS = (
    "texto_extraido", "ocr_normalized", "descricao_ia", "tags", "visual_json",
    "objects", "style", "source_work", "humor", "context",
)
INT_COLUMNS = ("width", "height", "schema_version")

PAUSED = {
    "instance": "O administrador pausou o processamento por IA: nenhuma foto nova até ele retomar.",
    "computer": "Este computador está pausado no servidor: nenhuma foto nova até ser retomado.",
    "not_accepted": "O administrador deste servidor não aceita resultados de computadores das próprias pessoas.",
    "consent_off": "A análise por IA está desligada na sua conta: ligue em Privacidade e IA para processar suas fotos.",
    "hours": "Fora do horário escolhido no Iris para este computador: volta sozinho no horário.",
}

BATCH = 16
FLUSH_EVERY = 300  # seconds
# Annotations translated per claim, and for how long the worker translates
# before it looks at the photo queue again: photos come first, and a worker
# that does not come back to its claim soon stops counting as present.
TRANSLATE_BATCH = 256
TRANSLATE_BUDGET_S = 20.0
# Sentences the model generates at once: the server's eight leave room for a
# search; here no one waits on the GPU. 32 of like length ran about as fast as
# 64 with a third of the memory (some 0.7 GB), which leaves room on a small
# GPU for the photo models, still loaded when the translation starts.
TRANSLATE_CHUNK = 32
# After a network error the worker tries again soon, doubling the wait up to the
# idle interval: a resolver hiccup used to cost a whole interval of idle GPU.
RETRY_FIRST_SECONDS = 15
# The indexer and the model libraries print a lot; a run shows one line per batch.
VERBOSE = False


# Florence-2 also reads the text of images that have some (merged with RapidOCR's).
FLORENCE_OCR = True
# Florence-2 describes each image: the caption search reads. Loaded for OCR
# anyway, so a caption costs one more pass of a model already in memory.
CAPTIONS = True

# The pipeline is the server's too (core/ai/ai_pipeline.py); models stay loaded between batches.
_pipeline = Pipeline()

# What a server that hands work out on deadlines (ADR 0003) said about it, from
# its last answer to a claim: {"ack": True, "heartbeat": s, "long_poll": s}; None
# from an older server, with which the worker works as it always did.
_dispatch: dict | None = None
# Whether that last answer said this computer gets no work now (paused): then the
# worker waits its interval instead of asking again at once.
_paused = False
# What that last answer said is ahead: items waiting for AI, and uploads on their
# way (None from a server that does not say). ModelHold decides from it.
_outlook: dict = {"pending": 0, "incoming": None}


class _Signals:
    """Acks, heartbeats and goodbyes to a server that dispatches (ADR 0003).

    Every request's round trip is measured and sent along, so the server can
    learn this computer's timings; the heartbeat cadence is the server's answer.
    The items held (claimed, not yet answered) are tracked here: a heartbeat
    lists them, and a goodbye gives them back.
    """

    def __init__(self, client):
        self.client = client
        self.held: set[str] = set()
        self.rtt: float | None = None
        self.interval = 5.0
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    @property
    def active(self) -> bool:
        return bool(_dispatch and _dispatch.get("ack"))

    def _post(self, path: str, body: dict) -> tuple[int, dict]:
        started = time.monotonic()
        status, answer = self.client.request("POST", path, json_body=body)
        self.rtt = time.monotonic() - started
        return status, answer

    def hold(self, ids) -> None:
        with self.lock:
            self.held.update(ids)

    def drop(self, job_id: str) -> None:
        with self.lock:
            self.held.discard(job_id)

    def ack(self, job_id: str) -> None:
        if self.active:
            self._post("/api/ai-jobs/ack", {"ids": [job_id], "rtt": self.rtt})

    def beat(self, ids=None, processed: list[str] | None = None, seconds: float | None = None) -> set[str] | None:
        """One heartbeat; returns which of ``ids`` (default: all held) are still this computer's."""
        if not self.active:
            return None
        with self.lock:
            ids = list(self.held if ids is None else ids)
        body: dict = {"ids": ids, "rtt": self.rtt}
        if processed:
            body["processed"] = {"ids": processed, "seconds": seconds}
        status, answer = self._post("/api/ai-jobs/heartbeat", body)
        if status != 200:
            return None
        if answer.get("interval"):
            self.interval = float(answer["interval"])
        return set(answer.get("mine", []))

    def start(self) -> None:
        if self.thread is not None:
            return

        def loop() -> None:
            while not self.stop.wait(self.interval):
                with self.lock:
                    busy = bool(self.held)
                if busy:
                    with contextlib.suppress(Exception):
                        self.beat()
            if hasattr(self.client, "close_thread_connection"):
                with contextlib.suppress(Exception):
                    self.client.close_thread_connection()

        self.thread = threading.Thread(target=loop, name="iris-ai-heartbeat", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=5)
            self.thread = None
        self.stop = threading.Event()

    def bye(self) -> None:
        """Stopping or pausing: what is still held goes back to the queue at once.

        An unreachable or older server gets the items back by itself (silence,
        or the lease running out): no heartbeat may keep them here.
        """
        with self.lock:
            ids = list(self.held)
            self.held.clear()
        if not self.active:
            return
        with contextlib.suppress(Exception):
            self._post("/api/ai-jobs/bye", {"ids": ids})


def _configured() -> Pipeline:
    # The options are module settings the server's answers change between batches.
    _pipeline.florence_ocr, _pipeline.captions, _pipeline.verbose = FLORENCE_OCR, CAPTIONS, VERBOSE
    return _pipeline


def process_batch(files: list[Path], model_name: str, workdir: Path, *, faces: bool = True) -> dict[str, dict]:
    """Run the indexer on ``files``; results by file name (core/ai_pipeline.Pipeline.process_batch)."""
    return _configured().process_batch(files, model_name, workdir, faces=faces)


def process_faces(files: list[Path], workdir: Path) -> dict[str, dict]:
    """Face detection alone, for items that have everything else (a ``faces`` job)."""
    return _configured().process_faces(files, workdir)


def process_vectors(files: list[Path], model_name: str, texts: dict[str, dict], *,
                    alone: bool = False) -> dict[str, dict]:
    """Only the search vectors, for items that have their AI (a ``vectors`` job)."""
    return _configured().process_vectors(files, model_name, texts, alone=alone)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass
class _Batch:
    """One claimed batch: its jobs, their downloaded files and how long that took."""
    body: dict
    jobs: list[dict]
    queue: int
    scratch: tempfile.TemporaryDirectory | None = None
    files: dict[str, dict] = field(default_factory=dict)
    seconds: float = 0.0

    @property
    def media(self) -> Path:
        return Path(self.scratch.name) / "incoming"

    def cleanup(self) -> None:
        if self.scratch is not None:
            self.scratch.cleanup()
            self.scratch = None


def _log(message: str) -> None:
    # Under systemd stdout is a pipe: unflushed lines reached the journal in
    # bursts, all stamped with the same time.
    print(message, flush=True)


def work_once(client: Client, *, batch: int = BATCH, log=_log, limit: int | None = None,
              only: str = "",
              process: Callable[[list[Path], str, Path], dict[str, dict]] = process_batch,
              process_faces_only: Callable[[list[Path], Path], dict[str, dict]] = process_faces,
              process_vectors_only: Callable[..., dict[str, dict]] = process_vectors,
              progress: Callable[..., None] | None = None,
              wait: float = 0.0, signals: _Signals | None = None,
              paused: Callable[[], bool] = lambda: False, on_pause: Callable[[], None] = lambda: None,
              ) -> dict[str, int]:
    """Claim and process batches until the queue is empty or ``limit`` items were handled.

    ``only`` narrows a trial during a model change: "new" takes items with no
    AI at all, "processed" items that already have it (comparable side by side).

    ``progress(state=..., done=..., failed=..., queue=..., paused=...)`` follows
    it, for the Iris page ("working", then "idle" or "paused").

    With a server that dispatches (ADR 0003), the first claim is held open up to
    ``wait`` seconds until work arrives; each item is acknowledged once
    downloaded, heartbeats go out while items are held, the worker asks before
    each batch which items are still its own, and an item someone else already
    did is counted as ``skipped``, not as a failure.

    The models run here, on the calling thread; talking to the server does not
    wait for them. While a batch is processed, the next one is claimed and
    downloaded, and the previous one's results are sent: on a home server those
    round trips took as long as a fifth of each batch, with the GPU idle.

    Once ``paused()`` says so (the person paused this computer), the batch on
    the models is finished and sent, nothing more is claimed, what was claimed
    ahead is given back, and the run ends. ``on_pause`` is called once on the
    calling thread as soon as the models are still, before waiting for the
    network: that is when the GPU can be let go.
    """
    halted, told = threading.Event(), False

    def halt() -> bool:
        # Remembered: a run that began to wind down ends, even if resumed meanwhile.
        if paused():
            halted.set()
        return halted.is_set()

    def rest_if_paused() -> bool:
        nonlocal told
        if not halt():
            return False
        if not told:
            told = True
            on_pause()
        return True

    def result_of(future: Future) -> Any:
        """What another thread got from the server (a claim may be held open for long)."""
        while not wait_for([future], timeout=iris_sync.LOCAL_POLL).done:
            rest_if_paused()
        return future.result()

    totals = {"done": 0, "failed": 0}
    lock = threading.Lock()
    own_signals = signals is None
    signals = signals or _Signals(client)
    # Flushing makes the server group faces and rebuild the library's search
    # index: on a small server that took longer than the batch itself, so it
    # happens every few minutes and when the run ends, not after every batch.
    # It goes out on the sending thread, after the results it covers, so the
    # models do not wait for it either (it took about 40s on a home server).
    last_flush = time.monotonic()
    dirty = False

    def fail(job: dict, error: str) -> None:
        with lock:
            totals["failed"] += 1
        client.request("POST", f"/api/ai-jobs/{job['id']}/fail", json_body={"error": error[:500]})
        signals.drop(job["id"])
        log(f"Falha no item {job['id']}: {error}")

    def fetch(size: int, ahead: bool = False, hold: float = 0.0) -> _Batch:
        global _dispatch
        if halt():
            return _Batch(body={}, jobs=[], queue=0)
        started = time.monotonic()
        # Asking for captions also brings items that have AI but no caption.
        query = (f"limit={size}" + (f"&only={only}" if only else "") + ("&captions=1" if CAPTIONS else "")
                 + "&steps=faces,vectors" + ("&ahead=1" if ahead else "") + "&dispatch=1"
                 + (f"&wait={hold:g}" if hold > 0 else ""))
        status, body = client.request("POST", f"/api/ai-jobs/claim?{query}")
        if status != 200:
            raise SyncError(body.get("detail") or f"HTTP {status}")
        global _paused, _outlook
        _dispatch = body.get("dispatch") if isinstance(body.get("dispatch"), dict) else None
        _paused = bool(body.get("paused"))
        incoming = body.get("incoming")
        _outlook = {"pending": int(body.get("pending", 0)),
                    "incoming": int(incoming) if isinstance(incoming, int) else None}
        claimed = _Batch(body=body, jobs=body.get("jobs", []), queue=int(body.get("pending", 0)))
        if not claimed.jobs:
            return claimed
        signals.hold(job["id"] for job in claimed.jobs)
        if signals.active:
            signals.start()
        claimed.scratch = tempfile.TemporaryDirectory(prefix="iris-ai-")
        claimed.media.mkdir()
        for job in claimed.jobs:
            if halt():  # also a claim held open when the pause came: its items go back
                claimed.cleanup()
                claimed.jobs = []
                return claimed
            # Named by id: unique, and maps a result back to its job.
            target = claimed.media / f"{job['id']}{Path(job['filename']).suffix.lower()}"
            try:
                client.download(f"/api/ai-jobs/{job['id']}/file", target)
            except RuntimeError as exc:
                fail(job, str(exc))
                continue
            if job.get("sha256") and _sha256(target) != job["sha256"]:
                fail(job, "o arquivo baixado não confere com o da biblioteca")
                continue
            claimed.files[target.name] = job
            signals.ack(job["id"])
        claimed.seconds = time.monotonic() - started
        return claimed

    def still_mine(current: _Batch) -> None:
        """Drop the items the server took back meanwhile (someone else does them)."""
        mine = signals.beat([job["id"] for job in current.files.values()])
        if mine is None:
            return
        for name, job in list(current.files.items()):
            if job["id"] not in mine:
                del current.files[name]
                signals.drop(job["id"])
                with lock:
                    totals["skipped"] = totals.get("skipped", 0) + 1

    def run_models(current: _Batch) -> tuple[dict[str, dict], list[str]]:
        """Results by file name, and the names of jobs that ran only some steps."""
        files, media, workdir = current.files, current.media, Path(current.scratch.name)
        results: dict[str, dict] = {}
        faces_only = [name for name, job in files.items() if job.get("steps") == ["faces"]]
        vectors_only = [name for name, job in files.items() if job.get("steps") == ["vectors"]]
        if faces_only:
            faces_dir = workdir / "faces-only"
            faces_dir.mkdir()
            try:
                results.update(process_faces_only(sorted(media / name for name in faces_only), faces_dir))
            except Exception as exc:
                for name in faces_only:
                    fail(files.pop(name), f"{type(exc).__name__}: {exc}")
        # Libraries can be on different models while one is being moved: each
        # model's items go through the pipeline together. Items whose owner
        # turned face grouping off go through without the face detector: their
        # faces are not even computed here.
        by_model: dict[tuple[str, bool], list[str]] = {}
        for name, job in files.items():
            if name in faces_only or name in vectors_only:
                continue
            key = (job.get("model_name") or current.body.get("model_name", ""), job.get("faces", True) is not False)
            by_model.setdefault(key, []).append(name)
        for index, ((model_name, with_faces), names) in enumerate(by_model.items()):
            group_dir = workdir / f"model-{index}"
            group_dir.mkdir()
            try:
                paths = sorted(media / name for name in names)
                group = (process(paths, model_name, group_dir) if with_faces
                         else process(paths, model_name, group_dir, faces=False))
                results.update(group)
            except Exception as exc:  # the whole group: report each item
                for name in names:
                    fail(files.pop(name), f"{type(exc).__name__}: {exc}")
        # A model change: items that have their AI need only the new model's
        # vectors, from the encoder alone (after the whole pipeline, which may
        # lend its own). A batch of nothing else frees the other models.
        alone = not by_model
        vectors_by_model: dict[str, list[str]] = {}
        for name in vectors_only:
            model_name = files[name].get("model_name") or current.body.get("model_name", "")
            vectors_by_model.setdefault(model_name, []).append(name)
        for model_name, names in vectors_by_model.items():
            try:
                paths = sorted(media / name for name in names)
                texts = {name: files[name].get("text") or {} for name in names}
                results.update(process_vectors_only(paths, model_name, texts, alone=alone))
            except Exception as exc:
                for name in names:
                    fail(files.pop(name), f"{type(exc).__name__}: {exc}")
        return results, faces_only + vectors_only

    def send(current: _Batch, results: dict[str, dict], partial: list[str], captioned: bool,
             ai_seconds: float) -> None:
        started = time.monotonic()
        if results:
            # How long the models took for these items: the server learns this computer's pace.
            with contextlib.suppress(Exception):
                signals.beat(processed=[job["id"] for name, job in current.files.items() if name in results],
                             seconds=ai_seconds)
        for name, job in current.files.items():
            result = results.get(name)
            if result is None:
                fail(job, "o pipeline não conseguiu processar este arquivo")
                continue
            result["sha256"] = job.get("sha256", "")
            # Tells the server captioning ran: an item still without one is
            # not offered again for it.
            if name not in partial:
                result["captioned"] = captioned
            status, body = client.request("POST", f"/api/ai-jobs/{job['id']}/result", json_body=result)
            signals.drop(job["id"])
            if status == 200 and body.get("already_done"):
                with lock:
                    totals["skipped"] = totals.get("skipped", 0) + 1
            elif status == 200:
                with lock:
                    totals["done"] += 1
            else:
                fail(job, body.get("detail") or f"HTTP {status}")
        with lock:
            handled = totals["done"] + totals["failed"]
        if progress is not None:
            progress(state="working", done=totals["done"], failed=totals["failed"],
                     queue=max(0, current.queue - len(current.jobs)), paused="")
        goal = f"/{limit}" if limit else ""
        log(f"{len(current.jobs)} item(ns): baixar {current.seconds:.0f}s · IA {ai_seconds:.0f}s"
            f" · enviar {time.monotonic() - started:.0f}s · {handled}{goal} nesta execução"
            f" · {max(0, current.queue - len(current.jobs))} na fila")

    with ThreadPoolExecutor(1, thread_name_prefix="iris-ai-fetch") as fetcher, \
            ThreadPoolExecutor(1, thread_name_prefix="iris-ai-send") as sender:
        sending: Future | None = None
        flushing: Future | None = None

        def settle() -> None:
            # The last batch's results are on the server, and its errors surface here.
            # The sending thread runs in order, so a flush queued before them is done too.
            nonlocal sending
            if sending is not None:
                result_of(sending)
                sending = None

        def flush_in_background() -> None:
            nonlocal flushing
            if flushing is not None:
                result_of(flushing)  # the previous one, minutes ago: surfaces its error
            flushing = sender.submit(client.request, "POST", "/api/ai-jobs/flush")

        claimed = 0
        upcoming: Future | None = None
        # The first claim also takes back what an earlier run left leased here. With
        # a dispatching server it is held open until work arrives (ADR 0003).
        current = result_of(fetcher.submit(fetch, batch if limit is None else min(batch, limit), hold=wait))
        # An older server would hand a batch claimed ahead the very items still
        # in flight: with one, each batch is sent before the next is claimed.
        ahead = bool(current.body.get("claim_ahead"))
        try:
            while current.jobs and not rest_if_paused():
                claimed += len(current.jobs)
                room = None if limit is None else limit - claimed
                more = room is None or room > 0
                size = batch if room is None else min(batch, room)
                upcoming = fetcher.submit(fetch, size, True) if more and ahead else None
                # Options apply to the batch they came with, never to one already running.
                _apply_server_options(current.body.get("options") or {})
                still_mine(current)
                started = time.monotonic()
                results, partial = run_models(current)
                ai_seconds = time.monotonic() - started
                current.cleanup()
                rest_if_paused()
                settle()
                sending = sender.submit(send, current, results, partial, CAPTIONS, ai_seconds)
                dirty = True
                if time.monotonic() - last_flush > FLUSH_EVERY:
                    flush_in_background()
                    last_flush, dirty = time.monotonic(), False
                if not more:
                    break
                if upcoming is None:
                    settle()
                    current = fetch(size)
                    continue
                pending_upcoming = upcoming
                upcoming = None
                current = result_of(pending_upcoming)
                if not current.jobs and sending is not None:
                    # Claimed while the last batch was in flight: what it gave
                    # back (a failure to retry) is only free once it is sent.
                    settle()
                    current = fetch(size, True)
            _apply_server_options(current.body.get("options") or {})
            if not current.jobs and current.body.get("paused"):
                log(PAUSED.get(current.body["paused"], "Processamento pausado no servidor."))
            if progress is not None and not halted.is_set():
                progress(state="paused" if current.body.get("paused") else "idle",
                         done=totals["done"], failed=totals["failed"],
                         queue=int(current.body.get("pending", 0)), paused=current.body.get("paused") or "")
            settle()
            if flushing is not None:
                result_of(flushing)
            if halted.is_set():
                signals.bye()
        finally:
            if own_signals:
                signals.close()
            current.cleanup()
            if upcoming is not None and not upcoming.cancel():
                with contextlib.suppress(Exception):
                    upcoming.result().cleanup()
            if hasattr(client, "close_thread_connection"):
                for pool in (fetcher, sender):
                    with contextlib.suppress(Exception):
                        pool.submit(client.close_thread_connection).result()
        if dirty:
            client.request("POST", "/api/ai-jobs/flush")
    return totals



# ── Commands ────────────────────────────────────────────────────────────────


def _local_translator(name: str):
    """The server's translation model (core/annotation_translation), on this computer's GPU."""
    from core.ai import compute_device
    from core.search.annotation_translation import Translator

    return Translator(name, compute_device.resolve("auto"), chunk=TRANSLATE_CHUNK)


class Translations:
    """Translates the server's queue of annotations (core/annotation_translation) here.

    The server translates each account's annotations into its language on
    its CPU, which takes days for a whole library; here, on a GPU, minutes.
    While this worker keeps asking, the server leaves the queue to it. An
    older server answers 404: then translation stays with it.
    """

    def __init__(self, client: Client, *, translator: Callable[[str], Any] = _local_translator,
                 log=_log, clock: Callable[[], float] = time.monotonic,
                 paused: Callable[[], bool] = lambda: False) -> None:
        self.client = client
        self._paused = paused
        self._factory = translator
        self._log = log
        self._clock = clock
        self._models: dict[str, Any] = {}
        self.supported = True

    def _model(self, name: str):
        if name not in self._models:
            self.unload()
            self._models[name] = self._factory(name)
        return self._models[name]

    def unload(self) -> None:
        for model in self._models.values():
            getattr(model, "unload", lambda: None)()
        self._models.clear()

    @property
    def loaded(self) -> bool:
        return any(getattr(model, "loaded", True) for model in self._models.values())

    @property
    def load_seconds(self) -> float:
        return max((getattr(model, "load_seconds", 0.0) for model in self._models.values()), default=0.0)

    def run(self, budget_s: float = TRANSLATE_BUDGET_S) -> int:
        """Translate claims for up to ``budget_s``; returns how many annotations the server kept.

        A pause stops it between claims. One just claimed is dropped: the server
        keeps every annotation queued until its translation arrives.
        """
        from core.search.annotation_translation import translate_items

        if not self.supported:
            return 0
        kept = 0
        until = self._clock() + budget_s
        while self._clock() < until and not self._paused():
            status, body = self.client.request("POST", f"/api/ai-jobs/translations/claim?limit={TRANSLATE_BATCH}")
            if status == 404:
                self.supported = False
                return kept
            items = body.get("items") if status == 200 else None
            if not items:
                # Nothing queued: give the GPU memory back to the photo models.
                self.unload()
                return kept
            if self._paused():
                return kept
            work = [(item["id"], item["fingerprint"], item.get("sentence", ""), item.get("tags", ""))
                    for item in items]
            done = translate_items(work, self._model(body["translator"]).translate, body["language"])
            status, answer = self.client.request("POST", "/api/ai-jobs/translations", json_body={
                "library": body["library"], "language": body["language"], "translator": body["translator"],
                "items": [{"id": media_id, "fingerprint": translated_from, "sentence": sentence, "tags": tags}
                          for media_id, translated_from, sentence, tags in done],
            })
            if status != 200:
                self._log(f"tradução recusada pelo servidor: {answer.get('detail', status)}")
                return kept
            kept += int(answer.get("stored", 0))
        return kept


class ModelHold:
    """When the worker lets its models go and gives the GPU back: from what the server says.

    Each answer to a claim says how many items wait for AI (``pending``) and how
    many uploads are on their way (``incoming``). With nothing waiting and
    nothing coming, or the worker paused, the models go at once: no wait chosen
    in advance. With work in sight that is not handed to this worker yet (an
    upload under way, items another computer holds), they stay, but only as
    long as loading them again takes, as measured here: past that, keeping
    them costs more than a reload would, and an upload abandoned half way
    cannot hold the GPU for good. An older server does not say ``incoming``;
    then the same measured wait applies whenever nothing is pending.
    """

    def __init__(self, release: Callable[[], Any], loaded: Callable[[], bool],
                 reload_seconds: Callable[[], float], clock: Callable[[], float] = time.monotonic) -> None:
        self._release = release
        self._loaded = loaded
        self._reload_seconds = reload_seconds
        self._clock = clock
        self._last = clock()

    def worked(self) -> None:
        self._last = self._clock()

    def decide(self, *, pending: int, incoming: int | None, paused: bool) -> bool:
        """Let the models go if the server's outlook says so; whether it did."""
        if not self._loaded():
            return False
        nothing_coming = pending == 0 and incoming == 0
        waited = self._clock() - self._last
        if not (paused or nothing_coming or waited >= self._reload_seconds()):
            return False
        self._release()
        return True


def worker_version() -> str:
    """The worker runs from a copy of Iris: its version is that copy's (pyproject.toml)."""
    from core.library.instance_backup import iris_version

    return iris_version() or "0"


def _client() -> Client:
    config = WorkerConfig.load()
    if not (config.server and config.device_id and config.refresh_token):
        raise SyncError("Entre primeiro: iris_ai_worker.py login URL")
    return Client(config, kind="ai-worker", version=worker_version())


TRUST_NOTICE = (
    "Este computador vai receber as fotos, os vídeos e os áudios originais da conta que entrar; com\n"
    "uma conta de administrador, os de todas as contas que permitem a IA. Entre só num computador\n"
    "em que você confia: quem o controla pode copiar e guardar esses arquivos."
)


def cmd_login(args) -> None:
    print(TRUST_NOTICE, flush=True)
    username = args.username or input("Usuário: ")
    password = getpass.getpass("Senha: ")
    name = args.device_name or f"{socket.gethostname()} (IA)"
    config = iris_sync.login(args.server, username, password, name, WorkerConfig,
                             confirm=iris_sync.confirm_identity, platform="ai-worker")
    print(f"Conectado a {config.server} como “{name}”.")


def _doing(live: dict) -> str:
    counts = f"{live.get('done', 0)} feitos, {live.get('failed', 0)} com falha, {live.get('queue', 0)} na fila"
    state = live.get("state")
    if state == "working":
        return f"processando · {counts}"
    if state == "paused" and live.get("paused_here"):
        return "retomando"
    if state == "paused":
        return PAUSED.get(str(live.get("paused")), "Processamento pausado no servidor.")
    if state == "error":
        return "sem conseguir falar com o servidor; tenta de novo sozinho"
    return "começando" if state == "starting" else "esperando fotos novas"


def cmd_status(args) -> None:
    local = iris_sync.LocalControl(WorkerConfig.APP).status()
    if args.json:
        # Read every few seconds by a window: it never waits for the server.
        # What the server says of the queue comes from the running program.
        config = WorkerConfig.load()
        print(json.dumps({
            **local, "server": config.server,
            "signed_in": bool(config.server and config.device_id and config.refresh_token),
        }))
        return
    iris_sync.print_local_status(local, _doing(local["live"]))
    sys.stdout.flush()  # the server may take long to answer
    try:
        with _client() as client:
            status, body = client.request("GET", "/api/ai-jobs/status" + ("?captions=1" if CAPTIONS else ""))
        if status != 200:
            raise SyncError(body.get("detail") or f"HTTP {status}")
    except SyncError as exc:
        print(f"Servidor: {exc}")
        return
    # A worker that serves several accounts has no single model.
    if body.get("model_name"):
        print(f"Modelo: {body['model_name']}")
    print(f"Sem IA nenhuma: {body.get('without_ai', body['pending'])}")
    print(f"Na fila (total): {body['pending']}")
    if body.get("migration"):
        m = body["migration"]
        print(f"Mudança para {m['target']}: {m['done']} de {m['total']} itens com vetores novos")


# Set from the command line; otherwise the server's choice applies.
_FLORENCE_FORCED_OFF = False
_CAPTIONS_FORCED_OFF = False


def _apply_server_options(options: dict) -> None:
    global FLORENCE_OCR, CAPTIONS
    if not _FLORENCE_FORCED_OFF and "florence_ocr" in options:
        FLORENCE_OCR = bool(options["florence_ocr"])
    if not _CAPTIONS_FORCED_OFF and "captions" in options:
        CAPTIONS = bool(options["captions"])


def _apply_options(args) -> None:
    global FLORENCE_OCR, CAPTIONS, VERBOSE, _FLORENCE_FORCED_OFF, _CAPTIONS_FORCED_OFF
    _FLORENCE_FORCED_OFF = getattr(args, "no_florence_ocr", False)
    FLORENCE_OCR = not _FLORENCE_FORCED_OFF
    _CAPTIONS_FORCED_OFF = getattr(args, "no_captions", False)
    CAPTIONS = not _CAPTIONS_FORCED_OFF
    VERBOSE = getattr(args, "verbose", False)
    if not VERBOSE:
        os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
        os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
        os.environ.setdefault("TQDM_DISABLE", "1")


def cmd_once(args) -> None:
    _apply_options(args)
    only = {"novas": "new", "processadas": "processed"}.get(args.only, "")
    if iris_sync.LocalControl(WorkerConfig.APP).paused():
        print("O processamento contínuo segue em pausa; só esta execução, pedida agora, é feita.")
    with _client() as client:
        totals = work_once(client, batch=args.batch, limit=args.limit, only=only)
    print(f"Pronto: {totals['done']} processados, {totals['failed']} com falha.")


class CheckIn:
    """Tells the Iris page, every few seconds, what this worker is doing (see iris_sync.Control).

    It shares the computer's card with iris-sync there. The page's own pause
    and hours are decided on the server, so nothing comes back to apply here;
    a pause made on this computer is only told.
    """

    EVERY = 15
    MAX_BACKOFF = 300

    def __init__(self, client: Client):
        # The work loop's client: a second one would rotate the refresh token
        # on its own, and the server revokes a device that reuses one.
        self.client = client
        self.status = iris_sync.Status()
        self.status.update(state="starting", done=0, failed=0, queue=0, version=worker_version(), error="",
                           **iris_sync.NOT_PAUSED)
        self.stopping = threading.Event()
        self._wake = threading.Event()

    def update(self, **fields) -> None:
        self.status.update(**fields)
        if fields.get("state") in ("idle", "paused"):
            self.wake()

    def wake(self) -> None:
        self._wake.set()

    def loop(self) -> None:
        failures = 0
        try:
            while not self.stopping.is_set():
                report = {"os": "windows" if iris_sync.WINDOWS else sys.platform,
                          "machine": iris_sync.machine_id(), "utc_offset": iris_sync.utc_offset_minutes(),
                          "status": self.status.snapshot()}
                wait = self.EVERY
                try:
                    code, _body = self.client.request("POST", "/api/sync/desktop/check-in", json_body=report)
                    if code == 404:
                        return  # an older server
                    if code == 200:
                        failures = 0
                    else:
                        failures += 1
                        wait = min(self.MAX_BACKOFF, self.EVERY * (2 ** (failures - 1)))
                except iris_sync.TooOld:
                    failures += 1
                    wait = 3600
                except SyncError:
                    failures += 1
                    wait = min(self.MAX_BACKOFF, self.EVERY * (2 ** (failures - 1)))
                self._wake.wait(wait)
                self._wake.clear()
        finally:
            if hasattr(self.client, "close_thread_connection"):
                self.client.close_thread_connection()


def cmd_run(args) -> None:
    _apply_options(args)
    client = _client()
    stopping = False
    checkin = CheckIn(client)
    threading.Thread(target=checkin.loop, name="iris-ai-checkin", daemon=True).start()

    def stop(*_):
        nonlocal stopping
        stopping = True
        checkin.stopping.set()
        checkin.wake()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    failures = 0
    signals = _Signals(client)
    local = iris_sync.LocalControl(WorkerConfig.APP)
    local.start(checkin.status.snapshot)
    translations = Translations(client, paused=local.paused)
    translating = False
    just_worked = False

    def release() -> None:
        translations.unload()
        _pipeline.unload()  # also hands the freed GPU memory back
        why = "Em pausa" if local.paused() else "Sem trabalho à vista"
        print(f"{why}: modelos descarregados, a placa de vídeo está livre.", flush=True)

    # What a reload costs: the photo models' last load and the translator's, as measured.
    reload_cost = {"seconds": 0.0}

    def reload_seconds() -> float:
        reload_cost["seconds"] = max(reload_cost["seconds"], _pipeline.load_seconds + translations.load_seconds)
        return reload_cost["seconds"]

    models = ModelHold(release, lambda: _pipeline.loaded or translations.loaded, reload_seconds)

    def decide() -> None:
        # Translation work counts as pending while its queue is not empty.
        pending = _outlook["pending"] + (1 if translating else 0)
        models.decide(pending=pending, incoming=_outlook["incoming"], paused=_paused)

    def rest() -> None:
        """Paused on this computer: free the GPU, and say so to the page and to `status`."""
        if _pipeline.loaded or translations.loaded:
            release()
        told, fields = checkin.status.snapshot(), iris_sync.paused_fields(local.pause_state()[1])
        if any(told.get(key) != value for key, value in fields.items()):
            checkin.update(**fields)

    def stay_paused() -> None:
        """No claim, no held poll, no model until resumed; only the check-ins go on."""
        print(f"Em pausa {iris_sync.until_text(local.pause_state()[1])}.", flush=True)
        rest()
        signals.bye()  # the server stops counting on this computer now
        while not stopping and local.paused():
            rest()  # the pause may have been given another end
            time.sleep(iris_sync.LOCAL_POLL)
        if not stopping:
            print("Retomado.", flush=True)

    try:
        while not stopping:
            if local.paused():
                stay_paused()
                continue
            if checkin.status.snapshot()["paused_here"]:
                checkin.update(state="idle", **iris_sync.NOT_PAUSED)
            try:
                # A dispatching server answers a held claim as soon as work arrives
                # (ADR 0003): ask again at once. An older one is asked every interval.
                # Right after finishing work (or while translating), do not hold the
                # next claim open so translations and idle unloading run before the
                # worker blocks waiting for new uploads.
                hold = (
                    float(_dispatch.get("long_poll", 0))
                    if _dispatch and not translating and not just_worked
                    else 0.0
                )
                asked = time.monotonic()
                totals = work_once(client, batch=args.batch, progress=checkin.update, wait=hold, signals=signals,
                                   paused=local.paused, on_pause=rest)
                if totals["done"] or totals["failed"]:
                    print(f"{totals['done']} processados, {totals['failed']} com falha", flush=True)
                failures = 0
                checkin.update(error="")
                translating = False
                if local.paused():
                    just_worked = False
                    continue
                if totals["done"] or totals["failed"]:
                    # The photos just done may have queued annotations to translate:
                    # re-check immediately without holding before translating or unloading.
                    models.worked()
                    just_worked = True
                    continue
                just_worked = False
                translated = translations.run() if not _paused else 0
                translating = translated > 0
                if translated:
                    models.worked()
                    print(f"{translated} anotações traduzidas", flush=True)
                    continue
                decide()
                if _dispatch and _dispatch.get("long_poll") and not _paused:
                    # Safety rail: a held claim that came back at once with nothing
                    # must not turn into a busy loop of claims.
                    if hold > 0 and time.monotonic() - asked < 1:
                        time.sleep(1)
                    continue
            except SyncError as exc:
                failures += 1
                print(str(exc), file=sys.stderr, flush=True)
                if isinstance(exc, iris_sync.TooOld):
                    # Nothing works until this copy of Iris is updated: say it once an hour, not every 15 s.
                    print("Atualize esta cópia do Iris (git pull) e reinicie o worker.", file=sys.stderr, flush=True)
                    failures = max(failures, 99)
                checkin.update(state="error", error=str(exc))
            # work_once returns once the queue is empty: wait the interval for more.
            # Paused by the server: it is resumed there, and only another claim tells.
            idle = min(args.interval, CheckIn.EVERY) if _paused else args.interval
            wait = retry_delay(failures, args.interval) if failures else idle
            deadline = time.monotonic() + wait
            while not stopping and time.monotonic() < deadline and not local.paused():
                decide()
                time.sleep(iris_sync.LOCAL_POLL)
    finally:
        local.stop()
        signals.bye()
        signals.close()
        checkin.stopping.set()
        checkin.wake()
        client.close()


def retry_delay(failures: int, interval: float) -> float:
    """15 s after the first network error, doubling up to ``interval``."""
    return min(interval, RETRY_FIRST_SECONDS * 2 ** (failures - 1))


SERVICE = """[Unit]
Description=Iris: processa por IA a biblioteca do servidor
After=network-online.target
Wants=network-online.target

[Service]
Environment=PYTHONUNBUFFERED=1
ExecStart={python} {script} run --interval {interval}
Restart=on-failure
RestartSec=120
Nice=10

[Install]
WantedBy=default.target
"""


def cmd_install_service(args) -> None:
    import os
    import subprocess

    unit_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit = unit_dir / "iris-ai-worker.service"
    unit.write_text(SERVICE.format(python=sys.executable, script=Path(__file__).resolve(),
                                   interval=args.interval), encoding="utf-8")
    print(f"Serviço escrito em {unit} (usa {sys.executable})")
    if args.enable:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", "iris-ai-worker.service"], check=True)
        print("Ativo. Acompanhe com: journalctl --user -u iris-ai-worker -f")
    else:
        print("Para ativar: systemctl --user daemon-reload && systemctl --user enable --now iris-ai-worker")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="iris-ai-worker", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("login", help="entrar numa conta do servidor")
    p.add_argument("server")
    p.add_argument("--username")
    p.add_argument("--device-name")
    p.set_defaults(func=cmd_login)
    p = commands.add_parser("status", help="o que está fazendo e quantos itens esperam IA")
    p.add_argument("--json", action="store_true",
                   help="um objeto JSON, só com o que este computador sabe (não consulta o servidor)")
    p.set_defaults(func=cmd_status)
    iris_sync.add_local_commands(commands, WorkerConfig.APP,
                                 "Termina o lote que está na placa de vídeo, devolve o resto e libera a placa.")
    p = commands.add_parser("once", help="processar até a fila esvaziar (ou --limit itens), mesmo em pausa")
    p.add_argument("--batch", type=int, default=BATCH)
    p.add_argument("--limit", type=int, help="parar depois de tantos itens (para um teste)")
    p.add_argument("--only", choices=["novas", "processadas", "todas"], default="todas",
                   help="durante uma troca de modelo: novas = só fotos sem IA; "
                        "processadas = só as que já têm (dá para comparar lado a lado)")
    p.add_argument("--no-florence-ocr", action="store_true", help="só RapidOCR (mais rápido)")
    p.add_argument("--no-captions", action="store_true",
                   help="não descrever as imagens (mais rápido; a busca perde a legenda)")
    p.add_argument("--verbose", action="store_true", help="mostrar o log completo do indexador")
    p.set_defaults(func=cmd_once)
    p = commands.add_parser("run", help="processar continuamente (como serviço)")
    p.add_argument("--batch", type=int, default=BATCH)
    p.add_argument("--no-florence-ocr", action="store_true", help="só RapidOCR (mais rápido)")
    p.add_argument("--no-captions", action="store_true",
                   help="não descrever as imagens (mais rápido; a busca perde a legenda)")
    p.add_argument("--verbose", action="store_true", help="mostrar o log completo do indexador")
    p.add_argument("--interval", type=int, default=600, help="segundos entre verificações")
    p.set_defaults(func=cmd_run)
    p = commands.add_parser("install-service", help="criar o serviço systemd --user")
    p.add_argument("--interval", type=int, default=600)
    p.add_argument("--enable", action="store_true")
    p.set_defaults(func=cmd_install_service)
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except SyncError as exc:
        print(f"iris-ai-worker: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
