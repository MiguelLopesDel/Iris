"""The automatic AI mode end to end (ADR 0003): first to finish writes, the
server's own processing steps aside for a computer, the worker's side of the
protocol, and compatibility in both directions.

Models never run: fakes stand in for the pipeline, the dispatcher's decisions
are pinned in tests/test_ai_dispatch.py.
"""
from __future__ import annotations

import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

from core.ai import ai_jobs
from core.ai.ai_fallback import Library, ServerFallback
from core.catalog.indexer_db import init_db
from tests.test_ai_jobs import MODEL, PASSWORD, _result, server  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "desktop"))

import iris_ai_worker  # noqa: E402
import iris_sync  # noqa: E402


@pytest.fixture
def library(tmp_path: Path) -> sqlite3.Connection:
    conn = init_db(tmp_path / "library.db")
    for i in range(3):
        conn.execute(
            "INSERT INTO media (arquivo, caminho, file_mtime, content_hash) VALUES (?, ?, ?, ?)",
            (f"IMG_{i:04}.jpg", f"/media/IMG_{i:04}.jpg", 1.7e9 + i, f"{i:064x}"),
        )
    conn.commit()
    return conn


def _store(conn, media_id, device):
    return lambda: ai_jobs.store_result(conn, media_id, device, MODEL, _result())


# -- first to finish writes -------------------------------------------------------------


def test_the_holder_writes_and_a_late_result_is_already_done(library):
    job = ai_jobs.claim(library, "pc", 1)[0]
    assert ai_jobs.finish_first(library, job.media_id, "pc", _store(library, job.media_id, "pc")) == "stored"
    late = ai_jobs.finish_first(library, job.media_id, "iris-server", _store(library, job.media_id, "iris-server"))
    assert late == "redundant"


def test_the_server_drops_its_result_when_the_worker_finished_first(library):
    job = ai_jobs.claim(library, "pc", 1)[0]
    # The worker went quiet; the server took the item back and worked on it too...
    ai_jobs.release_lease(library, job.media_id, "pc")
    ai_jobs.take_lease(library, job.media_id, "iris-server")
    # ...but the worker came back and answered first.
    assert ai_jobs.finish_first(library, job.media_id, "pc", _store(library, job.media_id, "pc"),
                                taken_from_it=True) == "stored"
    assert ai_jobs.finish_first(library, job.media_id, "iris-server",
                                _store(library, job.media_id, "iris-server")) == "redundant"


def test_a_device_never_given_the_item_is_still_refused(library):
    job = ai_jobs.claim(library, "pc", 1)[0]
    with pytest.raises(ai_jobs.AiJobError) as refused:
        ai_jobs.finish_first(library, job.media_id, "stranger", _store(library, job.media_id, "stranger"))
    assert refused.value.status == 409


def test_releasing_a_lease_counts_no_attempt(library):
    job = ai_jobs.claim(library, "pc", 1)[0]
    assert ai_jobs.release_lease(library, job.media_id, "pc") is True
    attempts = library.execute("SELECT attempts FROM ai_jobs WHERE meme_id = ?", (job.media_id,)).fetchone()[0]
    assert attempts == 0
    assert job.media_id in {j.media_id for j in ai_jobs.claim(library, "other", 3)}


def test_heartbeats_keep_a_slow_workers_lease(library):
    now = 10_000.0
    job = ai_jobs.claim(library, "pc", 1, now=now)[0]
    later = now + ai_jobs.LEASE_SECONDS * 0.75
    ai_jobs.renew_leases(library, [job.media_id], "pc", now=later)
    assert ai_jobs.leased_to(library, [job.media_id], "pc", now=now + ai_jobs.LEASE_SECONDS * 1.5)


def test_the_still_mine_question(library):
    first, second = ai_jobs.claim(library, "pc", 2)
    ai_jobs.release_lease(library, second.media_id, "pc")
    assert ai_jobs.leased_to(library, [first.media_id, second.media_id], "pc") == {first.media_id}


# -- the server's own processing ------------------------------------------------------------


class Fakes:
    """What server.py injects into ServerFallback, recorded."""

    def __init__(self, jobs: int, *, worker: bool = False):
        self.queue = [{"id": f"1.{n}", "media_id": n} for n in range(jobs)]
        self.worker = worker
        self.events: list[str] = []
        self.threads_now = 16
        self.loaded = False
        self.now = 0.0
        self.store_answer = "stored"

    def kwargs(self, **override) -> dict:
        def claim(_library):
            if not self.queue:
                return None
            job = self.queue.pop(0)
            self.events.append(f"claim:{job['id']}")
            return job

        def run(job, _path, _workdir):
            self.loaded = True
            self.events.append(f"run:{job['id']}@{self.threads_now}")
            return {"ok": True}

        def set_threads(count):
            previous, self.threads_now = self.threads_now, count
            return previous

        values = dict(
            libraries=lambda: [Library(1, "alice")], claim=claim,
            original=lambda _l, job: Path(f"/media/IMG_{job['media_id']:04}.jpg"), run=run,
            store=lambda _l, job, _r: self.events.append(f"store:{job['id']}") or self.store_answer,
            fail=lambda _l, job, error: self.events.append(f"fail:{job['id']}"),
            release=lambda _l, job: self.events.append(f"release:{job['id']}"),
            settle=lambda _l: self.events.append("settle"),
            available=lambda _user: self.worker, wait=lambda _t: None, wake=lambda: None,
            next_deadline=lambda: None, sweep=lambda: [], polite=lambda: None, calm=lambda _s: None,
            threads=lambda: 4, set_threads=set_threads, idle_unload=lambda: 60.0,
            unload=lambda: self.events.append("unload") or setattr(self, "loaded", False),
            loaded=lambda: self.loaded, clock=lambda: self.now,
        )
        values.update(override)
        return values


def test_with_no_worker_the_server_processes_with_its_thread_cap():
    fakes = Fakes(2)
    fallback = ServerFallback(**fakes.kwargs())
    while fallback.step():
        pass
    assert fakes.events == ["claim:1.0", "run:1.0@4", "store:1.0", "claim:1.1", "run:1.1@4", "store:1.1",
                            "settle"]
    assert fakes.threads_now == 16  # given back after each item
    assert fallback.totals.stored == 2


def test_a_connected_worker_gets_the_work_not_the_server():
    fakes = Fakes(2, worker=True)
    assert ServerFallback(**fakes.kwargs()).step() is False
    assert fakes.events == [] and len(fakes.queue) == 2


def test_a_worker_that_appears_during_the_claim_gets_the_item():
    fakes = Fakes(1)
    answers = iter([False, True])
    ServerFallback(**fakes.kwargs(available=lambda _u: next(answers))).step()
    assert fakes.events[:2] == ["claim:1.0", "release:1.0"]
    assert not any(e.startswith("run:") for e in fakes.events)


def test_a_result_the_worker_beat_is_counted_as_redundant():
    fakes = Fakes(1)
    fakes.store_answer = "redundant"
    fallback = ServerFallback(**fakes.kwargs())
    fallback.step()
    assert (fallback.totals.stored, fallback.totals.redundant) == (0, 1)


def test_a_missing_original_is_a_failure_not_a_crash():
    fakes = Fakes(1)
    fallback = ServerFallback(**fakes.kwargs(original=lambda _l, _j: None))
    fallback.step()
    assert "fail:1.0" in fakes.events and fallback.totals.failed == 1


def test_the_models_are_unloaded_after_the_idle_setting():
    fakes = Fakes(1)
    waits: list[float] = []
    fallback = ServerFallback(**fakes.kwargs(wait=waits.append))
    fallback.step()
    fakes.now += 40
    fallback._idle()
    # Wakes when the idle setting runs out, not a fixed time later.
    assert "unload" not in fakes.events and waits[-1] == pytest.approx(20)
    fakes.now += 20
    fallback._idle()
    assert fakes.events[-1] == "unload"


def test_the_fallback_thread_starts_and_stops():
    fakes = Fakes(0)
    stop_wait = threading.Event()
    fallback = ServerFallback(**fakes.kwargs(wait=lambda t: stop_wait.wait(min(t, 0.05)), wake=stop_wait.set))
    fallback.start()
    fallback.stop(timeout=5)
    assert not fallback._thread.is_alive()


# -- the worker's side -------------------------------------------------------------------


class DispatchingServer:
    """A server that speaks ADR 0003, or an older one (``dispatch=False``)."""

    def __init__(self, items: int, *, dispatch: bool, taken: set[str] = frozenset(),
                 done_elsewhere: set[str] = frozenset()):
        self.pending = [f"1.{n}" for n in range(items)]
        self.dispatch = dispatch
        self.taken, self.done_elsewhere = set(taken), set(done_elsewhere)
        self.calls: list[str] = []
        self.processed_reports: list[dict] = []
        self.lock = threading.Lock()

    def request(self, method, path, json_body=None):
        with self.lock:
            self.calls.append(path.split("?")[0])
            if path.startswith("/api/ai-jobs/claim"):
                size = int(path.split("limit=")[1].split("&")[0])
                free, self.pending = self.pending[:size], self.pending[size:]
                body = {"jobs": [{"id": i, "filename": f"{i}.jpg", "size": 1, "sha256": "", "model_name": "m"}
                                 for i in free], "pending": len(self.pending), "options": {}, "claim_ahead": True}
                if self.dispatch:
                    body["dispatch"] = {"ack": True, "heartbeat": 5.0, "long_poll": 25.0}
                return 200, body
            if path == "/api/ai-jobs/heartbeat":
                if json_body.get("processed"):
                    self.processed_reports.append(json_body["processed"])
                return 200, {"mine": [i for i in json_body["ids"] if i not in self.taken], "interval": 5.0}
            if path.endswith("/result"):
                if path.split("/")[3] in self.done_elsewhere:
                    return 200, {"ok": True, "already_done": True}
            return 200, {"ok": True}

    def download(self, _path, target):
        target.write_bytes(b"x")


def _models(processed: list[str]):
    def process(files, _model, _workdir):
        processed.extend(f.stem for f in files)
        return {f.name: {"model_name": "m"} for f in files}
    return process


def test_the_worker_acks_reports_its_pace_and_skips_what_was_taken_back():
    fake = DispatchingServer(3, dispatch=True, taken={"1.1"}, done_elsewhere={"1.2"})
    processed: list[str] = []

    totals = iris_ai_worker.work_once(fake, batch=3, process=_models(processed), log=lambda _m: None)

    assert fake.calls.count("/api/ai-jobs/ack") == 3
    assert "1.1" not in processed  # asked "still mine?" before the models ran
    assert totals == {"done": 1, "failed": 0, "skipped": 2}
    assert fake.processed_reports and fake.processed_reports[0]["seconds"] >= 0


def test_a_new_worker_with_an_older_server_works_as_before():
    fake = DispatchingServer(3, dispatch=False)
    processed: list[str] = []

    totals = iris_ai_worker.work_once(fake, batch=3, process=_models(processed), log=lambda _m: None)

    assert totals == {"done": 3, "failed": 0}
    assert not {"/api/ai-jobs/ack", "/api/ai-jobs/heartbeat", "/api/ai-jobs/bye"} & set(fake.calls)


# -- over HTTP ---------------------------------------------------------------------------


def _worker(base: str, name: str, tmp_path: Path, monkeypatch) -> iris_sync.Client:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / name))
    return iris_sync.Client(iris_sync.login(base, "ana", PASSWORD, name, iris_ai_worker.WorkerConfig))


def test_an_older_worker_gets_the_same_claim_plus_a_key_it_ignores(server, tmp_path, monkeypatch):  # noqa: F811
    base, _data = server
    client = _worker(base, "old", tmp_path, monkeypatch)
    status, body = client.request("POST", "/api/ai-jobs/claim?limit=2")
    assert status == 200 and len(body["jobs"]) == 2 and body["claim_ahead"] is True
    assert body["dispatch"]["ack"] is True
    # Its items keep the 15-minute lease: no ack, no heartbeat, nothing is taken back.
    status, result = client.request("POST", f"/api/ai-jobs/{body['jobs'][0]['id']}/result",
                                    json_body=_result())
    assert (status, result) == (200, {"ok": True})


def test_a_held_claim_is_answered_when_work_arrives(server, tmp_path, monkeypatch):  # noqa: F811
    base, _data = server
    first = _worker(base, "first", tmp_path, monkeypatch)
    second = _worker(base, "second", tmp_path, monkeypatch)
    status, body = first.request("POST", "/api/ai-jobs/claim?limit=10&dispatch=1")
    ids = [job["id"] for job in body["jobs"]]
    assert status == 200 and len(ids) == 5

    answer: dict = {}

    def hold() -> None:
        started = time.monotonic()
        answer["status"], answer["body"] = second.request("POST", "/api/ai-jobs/claim?limit=10&dispatch=1&wait=20")
        answer["seconds"] = time.monotonic() - started

    waiting = threading.Thread(target=hold)
    waiting.start()
    time.sleep(1.0)
    assert waiting.is_alive()  # held open: nothing to hand out
    # The first computer stops and gives its items back: the held claim gets them at once.
    assert first.request("POST", "/api/ai-jobs/bye", json_body={"ids": ids})[0] == 200
    waiting.join(timeout=15)
    assert answer["status"] == 200 and len(answer["body"]["jobs"]) == 5
    assert answer["seconds"] < 10


def test_ack_heartbeat_and_a_late_result(server, tmp_path, monkeypatch):  # noqa: F811
    base, _data = server
    pc = _worker(base, "pc", tmp_path, monkeypatch)
    other = _worker(base, "other", tmp_path, monkeypatch)
    _status, body = pc.request("POST", "/api/ai-jobs/claim?limit=1&dispatch=1")
    job_id = body["jobs"][0]["id"]
    assert pc.request("POST", "/api/ai-jobs/ack", json_body={"ids": [job_id], "rtt": 0.01})[0] == 200
    status, beat = pc.request("POST", "/api/ai-jobs/heartbeat", json_body={"ids": [job_id], "rtt": 0.01})
    assert status == 200 and beat["mine"] == [job_id] and beat["interval"] > 0
    # Another computer may not answer for it...
    assert other.request("POST", f"/api/ai-jobs/{job_id}/result", json_body=_result())[0] == 409
    # ...the holder does, and a second answer from it is "already done", not an error.
    assert pc.request("POST", f"/api/ai-jobs/{job_id}/result", json_body=_result()) == (200, {"ok": True})
    status, again = pc.request("POST", f"/api/ai-jobs/{job_id}/result", json_body=_result())
    assert (status, again.get("already_done")) == (200, True)


def test_the_admin_page_says_who_processes_now(server, tmp_path, monkeypatch):  # noqa: F811
    base, _data = server
    pc = _worker(base, "pc", tmp_path, monkeypatch)
    pc.request("POST", "/api/ai-jobs/claim?limit=0&dispatch=1")
    status, state = pc.request("GET", "/api/admin/ai")
    assert status == 200
    assert set(state["processing"]) >= {"connected", "accepting", "server_working"}
    assert state["processing"]["server_working"] is False  # IRIS_LOAD_MODEL=0: no server fallback


@pytest.mark.parametrize("mode", ["server", "auto"])
def test_the_servers_own_processing_writes_through_the_same_validation(tmp_path, mode):
    """server.py's composition, with a fake pipeline: claim, run, store, settle."""
    script = '''
import hashlib, sqlite3
from pathlib import Path
from types import SimpleNamespace
from PIL import Image
from core.accounts.auth import hash_password
from core.catalog.indexer_db import init_db
from core.accounts.users_db import create_user
from core.instance import instance_settings
alice = create_user(Path("data/users.db"), Path("data"), username="alice", is_admin=True,
                    password_hash=hash_password("synthetic password 1"))
init_db(alice.db_path).close()
alice.media_root.mkdir(parents=True, exist_ok=True)
path = alice.media_root / "IMG_0001.jpg"
Image.new("RGB", (16, 16), (10, 80, 160)).save(path)
with sqlite3.connect(alice.db_path) as conn:
    conn.execute("INSERT INTO media (arquivo, caminho, file_mtime, content_hash) VALUES (?, ?, ?, ?)",
                 (path.name, str(path), 1.7e9, hashlib.sha256(path.read_bytes()).hexdigest()))
instance_settings.save(Path("data/users.db"), {"ai_processing": MODE}, alice.id)

import server
from tests.test_ai_jobs import _result

class FakePipeline:
    loaded = False
    florence_ocr = captions = True
    def configure(self, *, florence_ocr, captions):
        self.florence_ocr, self.captions = florence_ocr, captions
    def set_threads(self, count):
        return count
    def process_batch(self, files, model_name, workdir, *, faces=True):
        assert files[0].parent == workdir and files[0].resolve() == path.resolve()
        self.loaded = True
        return {files[0].name: _result()}
    def unload(self):
        self.loaded = False

server.ai_pipeline.PipelineProcess = FakePipeline
server.PressureGate = lambda: SimpleNamespace(wait_until_calm=lambda _stop: None)  # this machine may be busy
fallback = server._build_ai_fallback(server.app)
assert fallback.step() is True
fallback.step()
with sqlite3.connect(alice.db_path) as conn:
    assert conn.execute("SELECT texto_extraido FROM media").fetchone()[0] == "CARTEIRA DE IDENTIDADE"
    assert conn.execute("SELECT COUNT(*) FROM media_vectors WHERE embedding IS NOT NULL").fetchone()[0] == 1
assert (fallback.totals.stored, fallback.totals.failed) == (1, 0)
# A connected computer takes over: the server leaves the queue to it.
server.app.state.ai_dispatch.seen("pc", dispatch=True, serves=[alice.id], paused="")
server.app.state.ai_dispatch.poll_started("pc")
assert server.app.state.ai_dispatch.available(alice.id)
print("ok")
'''
    import os
    import subprocess
    script = f"MODE = {mode!r}\n" + script
    env = dict(os.environ, PYTHONPATH=str(ROOT), IRIS_SERVER_MODE="private", IRIS_LOAD_MODEL="1",
               IRIS_THUMBNAIL_WARMUP="0", IRIS_BACKEND_PRELOAD="0", IRIS_MODEL=MODEL,
               IRIS_SESSION_HTTPS_ONLY="false")
    done = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    assert done.stdout.strip().endswith("ok")
