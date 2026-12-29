"""The worker claims and sends while its models run, without taking an item twice."""
from __future__ import annotations

import sys
import threading
import time
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "desktop"))

import iris_ai_worker  # noqa: E402
import iris_sync  # noqa: E402

from core.ai import ai_jobs  # noqa: E402
from core.catalog.indexer_db import init_db  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Never the config, state or live status of a worker really installed here."""
    (tmp_path / "runtime").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    # What the last server said is module state: each test starts with none.
    monkeypatch.setattr(iris_ai_worker, "_dispatch", None)
    monkeypatch.setattr(iris_ai_worker, "_paused", False)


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
        conn.execute("INSERT INTO media (arquivo, caminho, file_mtime) VALUES (?, ?, ?)",
                     (f"IMG_{i:04}.jpg", f"/media/IMG_{i:04}.jpg", 1.7e9 + i))
    conn.commit()
    ai_jobs.claim(conn, "pc-1", 2, now=1000)

    assert [j.filename for j in ai_jobs.claim(conn, "pc-1", 5, now=1001, ahead=True)] == ["IMG_0000.jpg"]
    # Without it, a restarted worker still gets back what it held.
    assert len(ai_jobs.claim(conn, "pc-1", 5, now=1002)) == 3


def test_a_gpu_computer_whose_faces_would_run_on_the_cpu_is_told():
    assert "onnxruntime-gpu" in iris_ai_worker.onnx_on_cpu_warning("cuda", ["CPUExecutionProvider"])
    assert iris_ai_worker.onnx_on_cpu_warning("cuda", ["CUDAExecutionProvider", "CPUExecutionProvider"]) == ""
    assert iris_ai_worker.onnx_on_cpu_warning("cpu", ["CPUExecutionProvider"]) == ""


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


def test_stale_tls_drop_reconnects_for_normal_calls_but_not_rotating_refresh(monkeypatch):
    import ssl

    config = iris_sync.Config(server="https://iris.example", device_id="pc-1", refresh_token="r1")
    client = iris_sync.Client(config, sleep=lambda _s: None)
    client.access_token = "t"
    attempts = 0

    class FakeResponse:
        status = 200
        will_close = False
        headers = {}

        def getheader(self, _name):
            return None

        def read(self, *_args):
            return b"" if self._done else self._take()

        def __init__(self):
            self._done = False

        def _take(self):
            self._done = True
            return b'{"ok": true}'

    class FakeConn:
        def __init__(self, fail_once: bool):
            self.fail_once = fail_once
            self.closed = False

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            nonlocal attempts
            attempts += 1
            if self.fail_once:
                raise ssl.SSLEOFError("EOF occurred in violation of protocol")
            return FakeResponse()

        def close(self):
            self.closed = True

    first = FakeConn(fail_once=True)
    second = FakeConn(fail_once=False)
    conns = [(first, True), (second, False)]

    def fake_connection():
        conn, reused = conns.pop(0)
        client._local.conn = conn
        return conn, reused

    monkeypatch.setattr(client, "_connection", fake_connection)
    assert client.request("GET", "/api/x") == (200, {"ok": True})
    assert attempts == 2 and first.closed

    # A rotating refresh must NOT silently resend on a stale drop.
    refresh_attempts = 0
    broken = FakeConn(fail_once=True)

    def broken_connection():
        nonlocal refresh_attempts
        refresh_attempts += 1
        client._local.conn = broken
        return broken, True

    monkeypatch.setattr(client, "_connection", broken_connection)
    client._local.conn = broken
    client._local.last_used = iris_sync.time.monotonic()
    try:
        client.refresh()
        raise AssertionError("expected SyncError")
    except iris_sync.SyncError:
        pass
    assert refresh_attempts == 1


def test_download_and_request_still_refresh_on_401_after_transient_500(tmp_path, monkeypatch):
    config = iris_sync.Config(server="https://iris.example", device_id="pc-1", refresh_token="r0")
    client = iris_sync.Client(config, sleep=lambda _s: None)
    client.access_token = "old"
    refreshes = 0

    def fake_refresh():
        nonlocal refreshes
        refreshes += 1
        client.access_token = f"fresh-{refreshes}"

    class BodyResp:
        status = 200

        def __init__(self, payload: bytes):
            self._payload = payload
            self._sent = False

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, *_):
            if self._sent:
                return b""
            self._sent = True
            return self._payload

    sequence = [
        urllib.error.HTTPError("u", 503, "busy", {}, None),
        urllib.error.HTTPError("u", 401, "expired", {}, None),
        BodyResp(b"media-bytes"),
    ]

    def fake_open(_method, _path, _body, _headers, **_kwargs):
        nxt = sequence.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    monkeypatch.setattr(client, "refresh", fake_refresh)
    monkeypatch.setattr(client, "_open", fake_open)
    out = tmp_path / "item.jpg"
    client.download("/api/ai-jobs/1/file", out)
    assert out.read_bytes() == b"media-bytes"
    assert refreshes == 1


def test_ai_worker_checkin_loop_backs_off_on_errors(monkeypatch):
    class FakeClient:
        def __init__(self):
            self.closed_thread = False
            self.responses = [
                iris_sync.SyncError("offline"),
                iris_sync.SyncError("offline"),
                iris_sync.TooOld("upgrade"),
                (200, {}),
            ]

        def request(self, _method, _path, **_kwargs):
            nxt = self.responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        def close_thread_connection(self):
            self.closed_thread = True

    client = FakeClient()
    checkin = iris_ai_worker.CheckIn(client)
    waits: list[float] = []

    def fake_wait(timeout=None):
        waits.append(timeout)
        if not client.responses:
            checkin.stopping.set()
        return False

    monkeypatch.setattr(checkin._wake, "wait", fake_wait)
    checkin.loop()

    assert waits == [15, 30, 3600, 15]
    assert client.closed_thread is True


def test_serve_configures_keep_alive_above_polling_intervals():
    import scripts.serve as serve

    assert serve.TIMEOUT_KEEP_ALIVE >= 60
    assert 0 < serve.TIMEOUT_GRACEFUL_SHUTDOWN < 10


class _MigratingServer:
    """Hands out one batch of a model change: whole-pipeline and vectors jobs."""

    def __init__(self, steps: dict[str, list[str]]):
        self.steps = steps
        self.claims: list[str] = []
        self.results: dict[str, dict] = {}

    def request(self, method, path, json_body=None):
        if path.startswith("/api/ai-jobs/claim"):
            self.claims.append(path)
            jobs = [{"id": i, "filename": f"{i}.jpg", "sha256": "", "model_name": "next", "steps": steps,
                     **({"text": {"visual": f"caption {i}", "ocr": "", "tags": ""}} if steps == ["vectors"] else {})}
                    for i, steps in self.steps.items()]
            self.steps = {}
            return 200, {"jobs": jobs, "pending": 0, "options": {}}
        if path.endswith("/result"):
            self.results[path.split("/")[3]] = json_body
        return 200, {"ok": True}

    def download(self, _path, target):
        target.write_bytes(b"x")


def test_vectors_jobs_run_the_encoder_alone_and_say_so():
    server = _MigratingServer({"1.1": ["all"], "1.2": ["vectors"], "1.3": ["vectors"]})
    calls: list[tuple] = []

    def process(files, model, _workdir):
        calls.append(("all", model, [f.stem for f in files]))
        return {f.name: {"model_name": model} for f in files}

    def vectors(files, model, texts, *, alone=False):
        calls.append(("vectors", model, {f.stem: texts[f.name]["visual"] for f in files}, alone))
        return {f.name: {"steps": ["vectors"], "model_name": model} for f in files}

    totals = iris_ai_worker.work_once(server, process=process, process_vectors_only=vectors, log=lambda _m: None)

    assert totals == {"done": 3, "failed": 0}
    assert "steps=faces,vectors" in server.claims[0]
    # The whole pipeline runs first (its encoder can be lent); with it in the batch,
    # its models are kept.
    assert calls == [("all", "next", ["1.1"]),
                     ("vectors", "next", {"1.2": "caption 1.2", "1.3": "caption 1.3"}, False)]
    assert server.results["1.2"]["steps"] == ["vectors"] and "captioned" not in server.results["1.2"]
    assert "captioned" in server.results["1.1"]


def test_a_batch_of_vectors_only_frees_the_other_models():
    server = _MigratingServer({"1.1": ["vectors"]})
    seen: list[bool] = []

    def vectors(files, model, texts, *, alone=False):
        seen.append(alone)
        return {f.name: {"steps": ["vectors"], "model_name": model} for f in files}

    iris_ai_worker.work_once(server, process=lambda *_a: {}, process_vectors_only=vectors, log=lambda _m: None)

    assert seen == [True]


def test_signing_in_says_what_the_computer_will_receive_before_asking_the_password(monkeypatch, capsys):
    said_before = []

    def password(_prompt):
        said_before.append(capsys.readouterr().out)
        return "synthetic password 1"

    monkeypatch.setattr(iris_ai_worker.getpass, "getpass", password)
    monkeypatch.setattr(
        iris_ai_worker.iris_sync, "login",
        lambda server, *_a, **_k: iris_ai_worker.WorkerConfig(server=server),
    )
    assert iris_ai_worker.main(["login", "https://iris.example", "--username", "alice"]) == 0

    assert iris_ai_worker.TRUST_NOTICE in said_before[0]
    assert "todas as contas" in said_before[0] and "confia" in said_before[0]


def test_the_page_warns_before_the_steps_that_add_a_computer():
    page = (Path(__file__).resolve().parents[1] / "templates" / "index.html").read_text(encoding="utf-8")
    adding = page.index('data-i18n="page.add_a_processing_computer"')
    steps = page.index('id="ai-worker-login"')
    assert adding < page.index('data-i18n="page.worker_trust_warning"') < steps


# -- paused on this computer (iris_sync.LocalControl) -------------------------------------


class DispatchingServer(FakeServer):
    """A server that dispatches (ADR 0003): claims held open, heartbeats, goodbyes."""

    def __init__(self, items: int):
        super().__init__(items, understands_ahead=True)
        self.said_bye: list[list[str]] = []
        self.check_ins: list[dict] = []
        self.calls: list[str] = []
        self.holding, self.work_arrives = threading.Event(), threading.Event()

    def request(self, method, path, json_body=None):
        self.calls.append(path)
        if path == "/api/ai-jobs/bye":
            with self.lock:
                self.said_bye.append(json_body["ids"])
                self.leased.difference_update(json_body["ids"])
            return 200, {"ok": True}
        if path == "/api/ai-jobs/heartbeat":
            return 200, {"mine": json_body["ids"], "interval": 5.0}
        if path == "/api/sync/desktop/check-in":
            self.check_ins.append(json_body["status"])
            return 200, {}
        if path.startswith("/api/ai-jobs/translations"):
            return 404, {}
        if "&wait=" in path and not self.pending:
            self.holding.set()
            assert self.work_arrives.wait(10)
        status, body = super().request(method, path, json_body)
        if path.startswith("/api/ai-jobs/claim"):
            body["dispatch"] = {"ack": True, "heartbeat": 5.0, "long_poll": 25.0}
            body["incoming"] = 1
        return status, body

    def claims(self) -> int:
        return sum(event.startswith("claim") for event in self.events)

    def close(self) -> None:
        pass


def _wait(condition, seconds: float = 10.0):
    deadline = time.monotonic() + seconds
    while not (found := condition()):
        assert time.monotonic() < deadline, "did not happen in time"
        time.sleep(0.01)
    return found


def test_a_pause_finishes_the_batch_on_the_gpu_and_gives_back_the_one_claimed_ahead():
    server = DispatchingServer(6)
    paused = threading.Event()
    processed: list[str] = []
    order: list[str] = []

    def process(files, _model, _workdir):
        server.claimed_ahead.wait(timeout=5)
        _wait(lambda: server.calls.count("/api/ai-jobs/ack") == 4)  # the next batch is here, whole
        paused.set()
        processed.extend(f.stem for f in files)
        return {f.name: {"model_name": "m"} for f in files}

    totals = iris_ai_worker.work_once(server, batch=2, process=process, log=lambda _m: None,
                                      paused=paused.is_set, on_pause=lambda: order.append("gpu freed"))

    assert totals == {"done": 2, "failed": 0}
    assert processed == server.done == ["1.0", "1.1"]  # its results arrived
    assert server.claims() == 2  # the one it ran and the one already under way: none after
    assert [sorted(ids) for ids in server.said_bye] == [["1.2", "1.3"]]
    assert server.leased == set()  # another computer can take them now
    assert order == ["gpu freed"]


def test_a_claim_held_open_when_the_pause_comes_gives_its_work_back(monkeypatch):
    monkeypatch.setattr(iris_sync, "LOCAL_POLL", 0.02)
    server = DispatchingServer(0)
    paused, freed = threading.Event(), threading.Event()
    downloads: list[str] = []
    monkeypatch.setattr(server, "download", lambda path, _target: downloads.append(path))

    def someone_pauses_then_a_photo_arrives():
        server.holding.wait(5)
        paused.set()
        assert freed.wait(5), "the GPU waited for the held claim"
        server.pending.append("1.9")
        server.work_arrives.set()

    person = threading.Thread(target=someone_pauses_then_a_photo_arrives)
    person.start()
    totals = iris_ai_worker.work_once(server, wait=25, log=lambda _m: None, paused=paused.is_set,
                                      process=lambda *_a: pytest.fail("processed while paused"), on_pause=freed.set)
    person.join()

    assert totals == {"done": 0, "failed": 0}
    assert downloads == [] and server.said_bye == [["1.9"]] and server.leased == set()


def test_a_pause_with_an_older_server_loses_nothing():
    """It knows no goodbye: the items stay leased, and are offered again on resuming."""
    server = FakeServer(5, understands_ahead=True)
    paused = threading.Event()
    processed: list[str] = []
    run = _pipeline(server, processed)

    def process(*args):
        result = run(*args)
        paused.set()
        return result

    iris_ai_worker.work_once(server, batch=2, process=process, log=lambda _m: None, paused=paused.is_set)
    assert len(server.done) == 2

    iris_ai_worker.work_once(server, batch=2, process=run, log=lambda _m: None)
    assert sorted(processed) == sorted(server.done) == [f"1.{n}" for n in range(5)]


def test_a_paused_worker_does_not_translate():
    class Server:
        def request(self, _method, path, json_body=None):
            assert path.startswith("/api/ai-jobs/translations/claim")
            paused.set()  # comes while the claim is being answered
            return 200, {"items": [{"id": 1, "fingerprint": "f", "sentence": "a cat"}], "translator": "t",
                         "library": 1, "language": "pt"}

    paused = threading.Event()
    translations = iris_ai_worker.Translations(
        Server(), translator=lambda _n: pytest.fail("loaded a model"), paused=paused.is_set)
    assert translations.run() == 0
    assert translations.run() == 0  # and does not even ask


def test_the_worker_service_rests_while_paused_and_works_again_when_resumed(monkeypatch):
    """The real `run`, with the models and the server faked."""
    class Models:
        loaded, load_seconds, unloads = False, 0.0, 0

        def unload(self):
            self.loaded, self.unloads = False, self.unloads + 1

    server, models = DispatchingServer(0), Models()
    processed: list[str] = []

    def run_models(files, _model, _workdir, **_kw):
        models.loaded = True
        processed.extend(f.stem for f in files)
        return {f.name: {"model_name": "m"} for f in files}

    monkeypatch.setattr(iris_sync, "LOCAL_POLL", 0.02)
    monkeypatch.setattr(iris_sync, "LIVE_GAP", 0.0)
    monkeypatch.setattr(iris_ai_worker, "_client", lambda: server)
    monkeypatch.setattr(iris_ai_worker, "_pipeline", models)
    monkeypatch.setattr(iris_ai_worker.ModelHold, "decide", lambda *_a, **_k: False)  # only a pause frees them here
    work = iris_ai_worker.work_once
    monkeypatch.setattr(iris_ai_worker, "work_once", lambda *a, **kw: work(*a, process=run_models, **kw))
    handlers: dict = {}
    monkeypatch.setattr(iris_ai_worker.signal, "signal", handlers.__setitem__)
    local = iris_sync.LocalControl("iris-ai-worker")
    local.pause()
    server.pending.append("1.0")

    service = threading.Thread(target=iris_ai_worker.main, args=(["run", "--interval", "600"],), daemon=True)
    service.start()
    try:
        # Paused before it started: on, checking in, and asking for nothing.
        _wait(lambda: any(status.get("paused_here") for status in server.check_ins))
        told = server.check_ins[-1]
        assert (told["state"], told["paused"], told["paused_until"]) == ("paused", "computer", 0)
        time.sleep(0.1)
        assert server.claims() == 0 and processed == []
        assert local.status()["state"] == "paused"

        local.resume()
        _wait(lambda: server.done == ["1.0"])
        assert server.holding.wait(5)  # idle again, its next claim held open, the models still loaded
        assert models.loaded and models.unloads == 0

        local.pause(3600)
        _wait(lambda: not models.loaded)  # though the claim is still held
        _wait(lambda: server.check_ins[-1]["paused_until"] > time.time())
        server.pending.append("1.1")
        server.work_arrives.set()
        _wait(lambda: ["1.1"] in server.said_bye)
        claims = server.claims()
        time.sleep(0.1)
        assert server.claims() == claims and processed == ["1.0"]

        local.resume()
        _wait(lambda: server.done == ["1.0", "1.1"])
    finally:
        server.work_arrives.set()
        handlers[iris_ai_worker.signal.SIGTERM]()
        service.join(timeout=10)
    assert not service.is_alive()
    assert local.status()["running"] is False


def test_a_worker_paused_on_the_server_works_again_soon_after_it_is_resumed(monkeypatch):
    """It slept the whole idle interval (10 minutes) before asking again."""
    class PausedServer(DispatchingServer):
        paused = True

        def request(self, method, path, json_body=None):
            if self.paused and path.startswith("/api/ai-jobs/claim"):
                self.events.append("claim paused")
                return 200, {"jobs": [], "pending": 1, "paused": "device", "dispatch": {"ack": True, "long_poll": 25.0}}
            return super().request(method, path, json_body)

    class Models:
        loaded, load_seconds = False, 0.0

        def unload(self):
            pass

    server = PausedServer(1)
    monkeypatch.setattr(iris_sync, "LOCAL_POLL", 0.02)
    monkeypatch.setattr(iris_ai_worker.CheckIn, "EVERY", 0.05)
    monkeypatch.setattr(iris_ai_worker, "_client", lambda: server)
    monkeypatch.setattr(iris_ai_worker, "_pipeline", Models())
    work = iris_ai_worker.work_once

    def run_models(files, _model, _workdir, **_kw):
        return {f.name: {"model_name": "m"} for f in files}

    monkeypatch.setattr(iris_ai_worker, "work_once", lambda *a, **kw: work(*a, process=run_models, **kw))
    handlers: dict = {}
    monkeypatch.setattr(iris_ai_worker.signal, "signal", handlers.__setitem__)

    service = threading.Thread(target=iris_ai_worker.main, args=(["run", "--interval", "600"],), daemon=True)
    service.start()
    try:
        _wait(lambda: server.claims() >= 1)
        assert server.done == []
        server.paused = False
        _wait(lambda: len(server.done) == 1, 5)
    finally:
        server.work_arrives.set()
        handlers[iris_ai_worker.signal.SIGTERM]()
        service.join(timeout=10)
    assert not service.is_alive()


def test_pipeline_loaded_reports_faces_detector_and_unloads_it(monkeypatch):
    from core.ai.ai_pipeline import Pipeline
    from core.features import faces

    pipeline = Pipeline()
    assert not pipeline.loaded

    # A test fake injected via set_detector is left alone and not treated as a GPU model.
    monkeypatch.setattr(faces, "_detector", object())
    assert not pipeline.loaded

    real_detector = faces.InsightFaceDetector.__new__(faces.InsightFaceDetector)
    monkeypatch.setattr(faces, "_detector", real_detector)
    assert pipeline.loaded

    pipeline.unload()
    assert faces._detector is None
    assert not pipeline.loaded


def test_the_worker_service_unloads_models_before_long_polling_an_empty_queue(monkeypatch):
    class Models:
        loaded, load_seconds, unloads = False, 30.0, 0

        def unload(self):
            self.loaded, self.unloads = False, self.unloads + 1

    class QuietDispatchingServer(DispatchingServer):
        def request(self, method, path, json_body=None):
            status, body = super().request(method, path, json_body)
            if path.startswith("/api/ai-jobs/claim"):
                body["incoming"] = 0
            return status, body

    server, models = QuietDispatchingServer(0), Models()

    def run_models(files, _model, _workdir, **_kw):
        models.loaded = True
        return {f.name: {"model_name": "m"} for f in files}

    monkeypatch.setattr(iris_sync, "LOCAL_POLL", 0.02)
    monkeypatch.setattr(iris_sync, "LIVE_GAP", 0.0)
    monkeypatch.setattr(iris_ai_worker, "_client", lambda: server)
    monkeypatch.setattr(iris_ai_worker, "_pipeline", models)
    work = iris_ai_worker.work_once
    monkeypatch.setattr(iris_ai_worker, "work_once", lambda *a, **kw: work(*a, process=run_models, **kw))
    handlers: dict = {}
    monkeypatch.setattr(iris_ai_worker.signal, "signal", handlers.__setitem__)
    server.pending.append("1.0")

    service = threading.Thread(target=iris_ai_worker.main, args=(["run", "--interval", "600"],), daemon=True)
    service.start()
    try:
        _wait(lambda: server.done == ["1.0"])
        assert server.holding.wait(5)
        # Models were released before entering the long-poll wait, even with a 30s reload cost.
        assert not models.loaded and models.unloads == 1
    finally:
        server.work_arrives.set()
        handlers[iris_ai_worker.signal.SIGTERM]()
        service.join(timeout=10)
    assert not service.is_alive()
