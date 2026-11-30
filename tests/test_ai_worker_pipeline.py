"""The worker claims and sends while its models run, without taking an item twice."""
from __future__ import annotations

import sys
import threading
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "desktop"))

import iris_ai_worker  # noqa: E402
import iris_sync  # noqa: E402

from core import ai_jobs  # noqa: E402
from core.indexer_db import init_db  # noqa: E402


class FakeServer:
    """Leases as core/ai_jobs.claim does: an item leased to this worker is offered
    to it again, unless the claim says ``ahead`` and the server understands it."""

    def __init__(self, items: int, *, understands_ahead: bool):
        self.pending = [f"1.{n}" for n in range(items)]
        self.leased: set[str] = set()
        self.done: list[str] = []
        self.events: list[str] = []
        self.understands_ahead = understands_ahead
        self.claimed_ahead = threading.Event()
        self.lock = threading.Lock()

    def request(self, method, path, json_body=None):
        with self.lock:
            if path.startswith("/api/ai-jobs/claim"):
                ahead = self.understands_ahead and "ahead=1" in path
                size = int(path.split("limit=")[1].split("&")[0])
                free = [i for i in self.pending if not (ahead and i in self.leased)][:size]
                self.leased.update(free)
                self.events.append(f"claim{'-ahead' if 'ahead=1' in path else ''}:{','.join(free)}")
                if ahead:
                    self.claimed_ahead.set()
                jobs = [{"id": i, "filename": f"{i}.jpg", "size": 1, "sha256": "", "model_name": "m"}
                        for i in free]
                body = {"jobs": jobs, "pending": len(self.pending), "options": {}}
                if self.understands_ahead:
                    body["claim_ahead"] = True
                return 200, body
            if path.endswith("/result"):
                item = path.split("/")[3]
                self.events.append(f"result:{item}")
                self.pending.remove(item)
                self.leased.discard(item)
                self.done.append(item)
            return 200, {"ok": True}

    def download(self, _path, target):
        target.write_bytes(b"x")


def _pipeline(server: FakeServer, processed: list[str]):
    def process(files, _model, _workdir):
        # The next batch is claimed while this one runs: wait for it (bounded,
        # so an older server, which never sees one, just goes on).
        server.claimed_ahead.wait(timeout=0.5 if server.understands_ahead else 0)
        processed.extend(f.stem for f in files)
        return {f.name: {"model_name": "m"} for f in files}
    return process


def test_the_next_batch_is_claimed_while_the_models_run_and_nothing_is_done_twice():
    server = FakeServer(5, understands_ahead=True)
    processed: list[str] = []

    totals = iris_ai_worker.work_once(server, batch=2, process=_pipeline(server, processed), log=lambda _m: None)

    assert totals == {"done": 5, "failed": 0}
    assert sorted(processed) == sorted(server.done) == [f"1.{n}" for n in range(5)]
    first_result = next(i for i, e in enumerate(server.events) if e.startswith("result:"))
    assert any(e.startswith("claim-ahead:1.") for e in server.events[:first_result])


def test_an_older_server_gets_one_batch_at_a_time():
    """It would offer a batch claimed ahead the very items still in flight."""
    server = FakeServer(5, understands_ahead=False)
    processed: list[str] = []

    totals = iris_ai_worker.work_once(server, batch=2, process=_pipeline(server, processed), log=lambda _m: None)

    assert totals == {"done": 5, "failed": 0}
    assert sorted(processed) == [f"1.{n}" for n in range(5)]  # each once
    assert not any("ahead" in e for e in server.events)
    # Every claim after the first comes once the batch before it was sent.
    claims = [i for i, e in enumerate(server.events) if e.startswith("claim")]
    for before, after in zip(claims, claims[1:], strict=False):
        assert any(e.startswith("result:") for e in server.events[before:after])


def test_a_claim_ahead_skips_what_this_device_already_holds(tmp_path):
    conn = init_db(tmp_path / "library.db")
    for i in range(3):
        conn.execute("INSERT INTO memes (arquivo, caminho, file_mtime) VALUES (?, ?, ?)",
                     (f"IMG_{i:04}.jpg", f"/media/IMG_{i:04}.jpg", 1.7e9 + i))
    conn.commit()
    ai_jobs.claim(conn, "pc-1", 2, now=1000)

    assert [j.filename for j in ai_jobs.claim(conn, "pc-1", 5, now=1001, ahead=True)] == ["IMG_0000.jpg"]
    # Without it, a restarted worker still gets back what it held.
    assert len(ai_jobs.claim(conn, "pc-1", 5, now=1002)) == 3


def test_a_gpu_computer_whose_faces_would_run_on_the_cpu_is_told():
    assert "onnxruntime-gpu" in iris_ai_worker.faces_on_cpu_warning("cuda", ["CPUExecutionProvider"])
    assert iris_ai_worker.faces_on_cpu_warning("cuda", ["CUDAExecutionProvider", "CPUExecutionProvider"]) == ""
    assert iris_ai_worker.faces_on_cpu_warning("cpu", ["CPUExecutionProvider"]) == ""


def test_threads_that_find_the_token_expired_together_refresh_it_once(monkeypatch):
    """The refresh token rotates: a second trade with the old one would sign the computer out."""
    config = iris_sync.Config(server="https://iris.example", device_id="pc-1", refresh_token="r0")
    monkeypatch.setattr(config, "save", lambda: None)
    client = iris_sync.Client(config, sleep=lambda _s: None)
    client.access_token = "old"
    refreshes: list[str] = []
    both_rejected = threading.Barrier(2)

    def refresh():
        refreshes.append(config.refresh_token)
        config.refresh_token = f"r{len(refreshes)}"
        client.access_token = f"new{len(refreshes)}"

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, *_):
            return b"{}"

    def fake_open(_method, _path, _body, headers):
        if headers["Authorization"] == "Bearer old":
            both_rejected.wait(timeout=5)
            raise urllib.error.HTTPError("u", 401, "expired", {}, None)
        return Response()

    monkeypatch.setattr(client, "refresh", refresh)
    monkeypatch.setattr(client, "_open", fake_open)
    threads = [threading.Thread(target=client.request, args=("GET", "/x")) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert refreshes == ["r0"]


def test_a_flush_does_not_hold_up_the_models(monkeypatch):
    """The server regroups faces and rebuilds indices on a flush; the GPU need not wait."""
    server = FakeServer(4, understands_ahead=True)
    flushing, models_ran_meanwhile = threading.Event(), threading.Event()
    answered_after_models: list[bool] = []
    answer = server.request

    def request(method, path, json_body=None):
        if path == "/api/ai-jobs/flush" and not flushing.is_set():
            server.events.append("flush")
            flushing.set()
            # Answer only once the next batch reached the models (bounded, so a
            # blocking flush fails the test instead of hanging it).
            answered_after_models.append(models_ran_meanwhile.wait(timeout=5))
            return 200, {"ok": True}
        return answer(method, path, json_body)

    batches: list[int] = []

    def process(files, _model, _workdir):
        batches.append(len(files))
        # The second batch runs once the flush after the first one started.
        if len(batches) == 2 and flushing.wait(timeout=5):
            models_ran_meanwhile.set()
        return {f.name: {"model_name": "m"} for f in files}

    monkeypatch.setattr(server, "request", request)
    monkeypatch.setattr(iris_ai_worker, "FLUSH_EVERY", 0)

    totals = iris_ai_worker.work_once(server, batch=2, process=process, log=lambda _m: None)

    assert totals == {"done": 4, "failed": 0}
    assert answered_after_models == [True], "the models waited for the flush"
    # The flush covers the results sent before it.
    assert server.events.index("flush") > server.events.index("result:1.0")


def _keepalive_server(close_after_first: bool = False):
    """A local HTTP/1.1 server that counts the connections it accepts."""
    import json as _json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    connections: list[int] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            connections.append(1)

        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path == "/missing":
                body = _json.dumps({"detail": "gone"}).encode()
                self.send_response(404)
            else:
                body = _json.dumps({"ok": True}).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if close_after_first:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, connections


def test_requests_share_one_connection_instead_of_resolving_the_server_each_time(monkeypatch):
    """A new connection per request meant a DNS lookup per request: thousands an
    hour made the network's resolver refuse this computer every name."""
    server, connections = _keepalive_server()
    try:
        config = iris_sync.Config(server=f"http://127.0.0.1:{server.server_port}", device_id="pc-1")
        client = iris_sync.Client(config)
        client.access_token = "t"
        for _ in range(20):
            assert client.request("GET", "/api/x") == (200, {"ok": True})
        status, body = client.request("GET", "/missing")  # an error answer keeps it too
        assert (status, body) == (404, {"detail": "gone"})
        assert client.request("GET", "/api/x")[0] == 200
        assert len(connections) == 1
    finally:
        server.shutdown()


def test_a_connection_the_server_closed_is_replaced_without_failing_the_request():
    server, connections = _keepalive_server(close_after_first=True)
    try:
        config = iris_sync.Config(server=f"http://127.0.0.1:{server.server_port}", device_id="pc-1")
        client = iris_sync.Client(config, sleep=lambda _s: None)
        client.access_token = "t"
        for _ in range(3):
            assert client.request("GET", "/api/x") == (200, {"ok": True})
        assert len(connections) == 3
    finally:
        server.shutdown()


def test_a_network_error_is_retried_in_seconds_not_after_the_idle_interval():
    delays = [iris_ai_worker.retry_delay(n, 600) for n in range(1, 8)]
    assert delays == [15, 30, 60, 120, 240, 480, 600]
