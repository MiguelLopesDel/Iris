#!/usr/bin/env python3
"""iris-ai-worker: compute on this computer the AI a GPU-less server skips.

Signs in as a device of one account and processes that library's items that
have no AI data yet (see core/ai_jobs.py): it claims a batch, downloads the
originals, runs the indexer pipeline the server would run -- same model, CLIP
embedding, OCR, taxonomy and faces -- on a scratch database, and posts the
results back. The server rebuilds its search indices once per batch.

Needs this repository and its Python environment with the models' runtime
(PyTorch, preferably with CUDA); run it with that environment's python:

  python desktop/iris_ai_worker.py login https://iris.example
  python desktop/iris_ai_worker.py status       # how many items wait
  python desktop/iris_ai_worker.py once         # work until the queue is empty
  python desktop/iris_ai_worker.py run          # keep checking for new uploads
  python desktop/iris_ai_worker.py install-service [--enable]
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import getpass
import hashlib
import io
import os
import signal
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import iris_sync  # noqa: E402
from iris_sync import Client, SyncError  # noqa: E402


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
# After a network error the worker tries again soon, doubling the wait up to the
# idle interval: a resolver hiccup used to cost a whole interval of idle GPU.
RETRY_FIRST_SECONDS = 15
# The indexer and the model libraries print a lot; a run shows one line per batch.
VERBOSE = False


@contextlib.contextmanager
def _quiet():
    if VERBOSE:
        yield
        return
    import warnings

    with warnings.catch_warnings(), contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        warnings.simplefilter("ignore")
        yield


def _b64(blob: bytes | None) -> str:
    return base64.b64encode(blob).decode() if blob else ""


# Florence-2 also reads the text of images that have some (merged with EasyOCR).
FLORENCE_OCR = True
# Florence-2 describes each image: the caption search reads. Loaded for OCR
# anyway, so a caption costs one more pass of a model already in memory.
CAPTIONS = True


# Models stay loaded between batches: loading them took longer than the batch.
_models: dict[tuple, object] = {}
_faces_checked = False


def faces_on_cpu_warning(device: str, providers: list[str]) -> str:
    """The warning for a GPU computer whose face detector would run on the CPU, or ""."""
    if device != "cuda" or "CUDAExecutionProvider" in providers:
        return ""
    return ("Aviso: a GPU está em uso, mas a detecção de rostos vai rodar no processador, "
            "porque o onnxruntime deste ambiente não tem CUDA. Instale o onnxruntime-gpu "
            "neste ambiente (pip install onnxruntime-gpu) para ela usar a GPU.")


def _check_faces_device(device: str) -> None:
    global _faces_checked
    if _faces_checked:
        return
    _faces_checked = True
    try:
        import onnxruntime
        providers = list(onnxruntime.get_available_providers())
    except Exception:  # no face runtime at all: the indexer says so itself
        return
    if warning := faces_on_cpu_warning(device, providers):
        print(warning, file=sys.stderr, flush=True)


def process_batch(files: list[Path], model_name: str, workdir: Path, *, faces: bool = True) -> dict[str, dict]:
    """Run the indexer on ``files`` into a scratch DB; results by file name.

    Each result carries what the server stores: the AI columns, both
    embeddings and the faces. A file the pipeline skipped is absent.
    """
    from core.indexer import (
        DEFAULT_CAPTION_MODEL,
        IndexerConfig,
        load_models,
        process_images,
        resolve_device,
    )
    from core.indexer_db import init_db

    db_path = workdir / "work.db"
    init_db(db_path).close()
    config = IndexerConfig(
        media_dir=files[0].parent,
        db_path=db_path,
        model_name=model_name,
        batch_size=8,
        device=resolve_device("auto"),
        recursive=False,
        limit=None,
        rebuild_faiss_only=False,
        caption_model=DEFAULT_CAPTION_MODEL if CAPTIONS else "none",
        whisper_model="none",
        sample_manifest=None,
        library_name="media",
        library_root=workdir,
        copy_to_library=False,
        extract_faces=faces,
        florence_ocr=FLORENCE_OCR,
    )
    key = (model_name, config.device, FLORENCE_OCR, CAPTIONS)
    if faces:
        _check_faces_device(config.device)
    with _quiet():
        if key not in _models:
            _models.clear()  # a different model: free the GPU before loading it
            _models[key] = load_models(config)
        process_images(config, explicit_files=files, dedup_enabled=False, models=_models[key])
    return read_results(db_path)


def read_results(db_path: Path) -> dict[str, dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        has_faces = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'faces'"
        ).fetchone()
        # Whether face detection ran on each item, as the indexer recorded it.
        face_steps: dict[int, tuple[str, str]] = {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ai_steps'").fetchone():
            face_steps = {
                row["meme_id"]: (row["status"], row["error"])
                for row in conn.execute("SELECT meme_id, status, error FROM ai_steps WHERE step = 'faces'")
            }
        results: dict[str, dict] = {}
        for row in conn.execute(
            "SELECT m.*, v.embedding, v.desc_embedding FROM memes m"
            " LEFT JOIN media_vectors v ON v.media_id = m.id"
        ):
            if not row["embedding"]:
                continue
            result = {
                "model_name": row["model_name"],
                "embedding_dim": len(row["embedding"]) // 4,
                "embedding": _b64(row["embedding"]),
                "desc_embedding": _b64(row["desc_embedding"]),
                **{name: row[name] or "" for name in TEXT_COLUMNS},
                **{name: int(row[name] or 0) for name in INT_COLUMNS},
                "faces": [],
            }
            if has_faces:
                result["faces"] = [
                    {"bbox": face["bbox"], "det_score": face["det_score"],
                     "frame_time": face["frame_time"], "embedding": _b64(face["embedding"]),
                     "thumbnail": _b64(face["thumbnail"])}
                    for face in conn.execute(
                        "SELECT bbox, det_score, frame_time, embedding, thumbnail FROM faces WHERE meme_id = ?",
                        (row["id"],),
                    )
                ]
            status, error = face_steps.get(row["id"], ("", ""))
            if status:
                result["faces_done"] = status == "done"
                if error:
                    result["faces_error"] = error
            results[row["arquivo"]] = result
        secondary = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'secondary_vectors'"
        ).fetchone()
        if secondary:
            names = {r["id"]: r["arquivo"] for r in conn.execute("SELECT id, arquivo FROM memes")}
            for row in conn.execute("SELECT meme_id, model_name, embedding, desc_embedding FROM secondary_vectors"):
                name = names.get(row["meme_id"])
                if name in results:
                    # The current model's vectors, so an item without AI can be
                    # searched before the library finishes moving.
                    results[name]["current_vectors"] = {
                        "model_name": row["model_name"],
                        "embedding": _b64(row["embedding"]),
                        "desc_embedding": _b64(row["desc_embedding"]),
                    }
        return results
    finally:
        conn.close()


def process_faces(files: list[Path], workdir: Path) -> dict[str, dict]:
    """Face detection alone, for items that have everything else (a ``faces`` job).

    The images are read as the indexer reads them for faces: the picture,
    reduced to its working size, or six frames of a video.
    """
    from core import faces as faces_mod
    from core.indexer import _sample_video_frames, load_media_preview, resolve_device

    db_path = workdir / "faces.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE memes (id INTEGER PRIMARY KEY, arquivo TEXT)")
    faces_mod.create_face_tables(conn)
    device = resolve_device("auto")
    _check_faces_device(device)
    results: dict[str, dict] = {}
    try:
        for index, path in enumerate(files, start=1):
            conn.execute("INSERT INTO memes (id, arquivo) VALUES (?, ?)", (index, path.name))
            try:
                if path.suffix.lower() in {".mp4", ".webm", ".mkv", ".mov", ".ogg"}:
                    sampled = _sample_video_frames(path, 6)
                    images, times = [img for img, _t in sampled], [t for _img, t in sampled]
                else:
                    image, _audio = load_media_preview(path, _NO_MODELS, None)
                    images, times = [image], [None]
                with _quiet():
                    faces_mod.extract_faces_for_record(conn, index, images, frame_times=times, device=device)
            except Exception as exc:  # reported per item, like the indexer
                results[path.name] = {"steps": ["faces"], "faces": [], "faces_done": False,
                                      "faces_error": f"{type(exc).__name__}: {exc}"[:300]}
                continue
            results[path.name] = {
                "steps": ["faces"], "faces_done": True,
                "faces": [
                    {"bbox": face[0], "det_score": face[1], "frame_time": face[2],
                     "embedding": _b64(face[3]), "thumbnail": _b64(face[4])}
                    for face in conn.execute(
                        "SELECT bbox, det_score, frame_time, embedding, thumbnail FROM faces WHERE meme_id = ?",
                        (index,),
                    )
                ],
            }
    finally:
        conn.close()
    return results


class _NoModels:
    """load_media_preview reads pictures and frames without any model."""

    whisper_model = None


_NO_MODELS = _NoModels()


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
              progress: Callable[..., None] | None = None,
              ) -> dict[str, int]:
    """Claim and process batches until the queue is empty or ``limit`` items were handled.

    ``only`` narrows a trial during a model change: "new" takes items with no
    AI at all, "processed" items that already have it (comparable side by side).

    ``progress(state=..., done=..., failed=..., queue=..., paused=...)`` follows
    it, for the Iris page ("working", then "idle" or "paused").

    The models run here, on the calling thread; talking to the server does not
    wait for them. While a batch is processed, the next one is claimed and
    downloaded, and the previous one's results are sent: on a home server those
    round trips took as long as a fifth of each batch, with the GPU idle.
    """
    totals = {"done": 0, "failed": 0}
    lock = threading.Lock()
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
        log(f"Falha no item {job['id']}: {error}")

    def fetch(size: int, ahead: bool = False) -> _Batch:
        started = time.monotonic()
        # Asking for captions also brings items that have AI but no caption.
        query = (f"limit={size}" + (f"&only={only}" if only else "") + ("&captions=1" if CAPTIONS else "")
                 + "&steps=faces" + ("&ahead=1" if ahead else ""))
        status, body = client.request("POST", f"/api/ai-jobs/claim?{query}")
        if status != 200:
            raise SyncError(body.get("detail") or f"HTTP {status}")
        claimed = _Batch(body=body, jobs=body.get("jobs", []), queue=int(body.get("pending", 0)))
        if not claimed.jobs:
            return claimed
        claimed.scratch = tempfile.TemporaryDirectory(prefix="iris-ai-")
        claimed.media.mkdir()
        for job in claimed.jobs:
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
        claimed.seconds = time.monotonic() - started
        return claimed

    def run_models(current: _Batch) -> tuple[dict[str, dict], list[str]]:
        files, media, workdir = current.files, current.media, Path(current.scratch.name)
        results: dict[str, dict] = {}
        faces_only = [name for name, job in files.items() if job.get("steps") == ["faces"]]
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
            if name in faces_only:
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
        return results, faces_only

    def send(current: _Batch, results: dict[str, dict], faces_only: list[str], captioned: bool,
             ai_seconds: float) -> None:
        started = time.monotonic()
        for name, job in current.files.items():
            result = results.get(name)
            if result is None:
                fail(job, "o pipeline não conseguiu processar este arquivo")
                continue
            result["sha256"] = job.get("sha256", "")
            # Tells the server captioning ran: an item still without one is
            # not offered again for it.
            if name not in faces_only:
                result["captioned"] = captioned
            status, body = client.request("POST", f"/api/ai-jobs/{job['id']}/result", json_body=result)
            if status == 200:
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
                sending.result()
                sending = None

        def flush_in_background() -> None:
            nonlocal flushing
            if flushing is not None:
                flushing.result()  # the previous one, minutes ago: surfaces its error
            flushing = sender.submit(client.request, "POST", "/api/ai-jobs/flush")

        claimed = 0
        upcoming: Future | None = None
        # The first claim also takes back what an earlier run left leased here.
        current = fetch(batch if limit is None else min(batch, limit))
        # An older server would hand a batch claimed ahead the very items still
        # in flight: with one, each batch is sent before the next is claimed.
        ahead = bool(current.body.get("claim_ahead"))
        try:
            while current.jobs:
                claimed += len(current.jobs)
                room = None if limit is None else limit - claimed
                more = room is None or room > 0
                size = batch if room is None else min(batch, room)
                upcoming = fetcher.submit(fetch, size, True) if more and ahead else None
                # Options apply to the batch they came with, never to one already running.
                _apply_server_options(current.body.get("options") or {})
                started = time.monotonic()
                results, faces_only = run_models(current)
                ai_seconds = time.monotonic() - started
                current.cleanup()
                settle()
                sending = sender.submit(send, current, results, faces_only, CAPTIONS, ai_seconds)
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
                current = pending_upcoming.result()
                if not current.jobs and sending is not None:
                    # Claimed while the last batch was in flight: what it gave
                    # back (a failure to retry) is only free once it is sent.
                    settle()
                    current = fetch(size, True)
            _apply_server_options(current.body.get("options") or {})
            if not current.jobs and current.body.get("paused"):
                log(PAUSED.get(current.body["paused"], "Processamento pausado no servidor."))
            if progress is not None:
                progress(state="paused" if current.body.get("paused") else "idle",
                         done=totals["done"], failed=totals["failed"],
                         queue=int(current.body.get("pending", 0)), paused=current.body.get("paused") or "")
            settle()
            if flushing is not None:
                flushing.result()
        finally:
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


def worker_version() -> str:
    """The worker runs from a copy of Iris: its version is that copy's (pyproject.toml)."""
    from core.instance_backup import iris_version

    return iris_version() or "0"


def _client() -> Client:
    config = WorkerConfig.load()
    if not (config.server and config.device_id and config.refresh_token):
        raise SyncError("Entre primeiro: iris_ai_worker.py login URL")
    return Client(config, kind="ai-worker", version=worker_version())


def cmd_login(args) -> None:
    username = args.username or input("Usuário: ")
    password = getpass.getpass("Senha: ")
    name = args.device_name or f"{socket.gethostname()} (IA)"
    config = iris_sync.login(args.server, username, password, name, WorkerConfig,
                             confirm=iris_sync.confirm_identity, platform="ai-worker")
    print(f"Conectado a {config.server} como “{name}”.")


def cmd_status(args) -> None:
    with _client() as client:
        status, body = client.request("GET", "/api/ai-jobs/status" + ("?captions=1" if CAPTIONS else ""))
    if status != 200:
        raise SyncError(body.get("detail") or f"HTTP {status}")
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
    with _client() as client:
        totals = work_once(client, batch=args.batch, limit=args.limit, only=only)
    print(f"Pronto: {totals['done']} processados, {totals['failed']} com falha.")


class CheckIn:
    """Tells the Iris page, every few seconds, what this worker is doing (see iris_sync.Control).

    It shares the computer's card with iris-sync there; pausing and the hours
    are decided on the server, so nothing comes back to apply here.
    """

    EVERY = 15
    MAX_BACKOFF = 300

    def __init__(self, client: Client):
        # The work loop's client: a second one would rotate the refresh token
        # on its own, and the server revokes a device that reuses one.
        self.client = client
        self.status = iris_sync.Status()
        self.status.update(state="starting", done=0, failed=0, queue=0, paused="", version=worker_version())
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
    try:
        while not stopping:
            try:
                totals = work_once(client, batch=args.batch, progress=checkin.update)
                if totals["done"] or totals["failed"]:
                    print(f"{totals['done']} processados, {totals['failed']} com falha", flush=True)
                failures = 0
            except SyncError as exc:
                failures += 1
                print(str(exc), file=sys.stderr, flush=True)
                if isinstance(exc, iris_sync.TooOld):
                    # Nothing works until this copy of Iris is updated: say it once an hour, not every 15 s.
                    print("Atualize esta cópia do Iris (git pull) e reinicie o worker.", file=sys.stderr, flush=True)
                    failures = max(failures, 99)
                checkin.update(state="error", error=str(exc))
            # work_once returns once the queue is empty: wait the interval for more.
            wait = retry_delay(failures, args.interval) if failures else args.interval
            deadline = time.monotonic() + wait
            while not stopping and time.monotonic() < deadline:
                time.sleep(1)
    finally:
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
    commands.add_parser("status", help="quantos itens esperam IA").set_defaults(func=cmd_status)
    p = commands.add_parser("once", help="processar até a fila esvaziar (ou --limit itens)")
    p.add_argument("--batch", type=int, default=BATCH)
    p.add_argument("--limit", type=int, help="parar depois de tantos itens (para um teste)")
    p.add_argument("--only", choices=["novas", "processadas", "todas"], default="todas",
                   help="durante uma troca de modelo: novas = só fotos sem IA; "
                        "processadas = só as que já têm (dá para comparar lado a lado)")
    p.add_argument("--no-florence-ocr", action="store_true", help="só EasyOCR (mais rápido)")
    p.add_argument("--no-captions", action="store_true",
                   help="não descrever as imagens (mais rápido; a busca perde a legenda)")
    p.add_argument("--verbose", action="store_true", help="mostrar o log completo do indexador")
    p.set_defaults(func=cmd_once)
    p = commands.add_parser("run", help="processar continuamente (como serviço)")
    p.add_argument("--batch", type=int, default=BATCH)
    p.add_argument("--no-florence-ocr", action="store_true", help="só EasyOCR (mais rápido)")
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
