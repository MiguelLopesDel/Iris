"""iris-sync and iris-ai-worker controlled from the computer itself, with no server at all."""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "desktop"))

import iris_ai_worker  # noqa: E402
import iris_sync  # noqa: E402
from iris_sync import LocalControl  # noqa: E402

APPS = {"iris-sync": iris_sync, "iris-ai-worker": iris_ai_worker}


@pytest.fixture(autouse=True)
def computer(tmp_path: Path, monkeypatch) -> Path:
    (tmp_path / "runtime").mkdir()
    for name in ("CONFIG_HOME", "STATE_HOME", "DATA_HOME"):
        monkeypatch.setenv(f"XDG_{name}", str(tmp_path / name.lower()))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def unreachable() -> str:
    """The address of a server that is off."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def _running(app: str, **data) -> None:
    """The live status as a running program leaves it."""
    iris_sync._write_private(LocalControl(app).live_path, {"pid": os.getpid(), "time": time.time(), **data})


@pytest.mark.parametrize(("text", "seconds"), [("30m", 1800), ("1h", 3600), ("2h30m", 9000), (" 1H ", 3600)])
def test_a_duration_is_read_as_people_write_it(text, seconds):
    assert iris_sync.duration(text) == seconds


@pytest.mark.parametrize("text", ["", "30", "0m", "-5m", "1d", "30m1h", "abc"])
def test_a_duration_that_makes_no_sense_is_refused(text):
    with pytest.raises(argparse.ArgumentTypeError):
        iris_sync.duration(text)


def test_a_pause_outlives_the_program_and_ends_by_itself():
    now = [1_000_000.0]
    LocalControl("iris-sync", clock=lambda: now[0]).pause(1800)

    after_reboot = LocalControl("iris-sync", clock=lambda: now[0])
    assert after_reboot.pause_state() == (True, 1_001_800.0)
    assert not LocalControl("iris-ai-worker", clock=lambda: now[0]).paused()  # each program has its own
    now[0] += 1799
    assert after_reboot.paused()
    now[0] += 1
    assert not after_reboot.paused()


def test_a_pause_without_an_end_lasts_until_resumed():
    now = [1_000_000.0]
    local = LocalControl("iris-sync", clock=lambda: now[0])
    local.pause()
    now[0] += 365 * 86400
    assert local.pause_state() == (True, None)
    local.resume()
    assert not local.paused()


@pytest.mark.parametrize("content", [
    b"", b"{", b"[]", b"null", b"\xff\xfe", b'{"paused": "yes"}', b'{"paused": true, "until": "tomorrow"}',
    b'{"paused": true, "until": 1e300}', b'{"paused": true, "until": NaN}', b'{"paused": true, "until": true}',
])
def test_a_damaged_file_means_not_paused_and_can_be_replaced(content):
    local = LocalControl("iris-sync")
    local.wishes_path.parent.mkdir(parents=True)
    local.wishes_path.write_bytes(content)

    assert not local.paused() and local.status()["paused"] is False
    local.pause()
    assert LocalControl("iris-sync").paused()


def test_a_file_that_cannot_be_read_for_a_moment_does_not_end_the_pause(monkeypatch):
    """Windows refuses to open a file while it is being replaced."""
    local = LocalControl("iris-sync")
    local.pause()
    assert local.paused()

    def busy(*_a, **_k):
        raise PermissionError("in use")

    monkeypatch.setattr(Path, "read_text", busy)
    assert local.paused()


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b'{"pid": "x", "time": "y"}', b'{"pid": 1e400, "time": 1}'])
def test_a_damaged_live_status_reads_as_not_running(content):
    local = LocalControl("iris-sync")
    local.live_path.parent.mkdir(parents=True)
    local.live_path.write_bytes(content)
    status = local.status()
    assert (status["running"], status["state"], status["live"]) == (False, "stopped", {})


def test_the_running_program_is_seen_and_leaves_nothing_behind(computer, monkeypatch):
    monkeypatch.setattr(iris_sync, "LOCAL_POLL", 0.01)
    monkeypatch.setattr(iris_sync, "LIVE_GAP", 0.0)
    status = iris_sync.Status()
    program, reader = LocalControl("iris-sync"), LocalControl("iris-sync")
    program.start(status.snapshot)
    try:
        status.update(state="syncing", done=3, total=10)
        deadline = time.monotonic() + 5
        while reader.status()["live"].get("done") != 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        seen = reader.status()
        assert (seen["running"], seen["pid"], seen["state"]) == (True, os.getpid(), "syncing")
        # In memory, not on the disk; and for this user only.
        assert program.live_path.is_relative_to(computer / "runtime")
        assert program.live_path.stat().st_mode & 0o777 == 0o600
    finally:
        program.stop()
    assert not reader.status()["running"] and not program.live_path.exists()


def test_without_a_runtime_directory_the_live_status_goes_to_the_state_directory(computer, monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert LocalControl("iris-sync").live_path == computer / "state_home" / "iris-sync" / "status.json"


def test_a_status_left_by_a_crash_is_not_taken_for_a_running_program(monkeypatch):
    local = LocalControl("iris-sync")
    _running("iris-sync", state="syncing", error="boom")
    assert local.status()["running"]

    # Old: the only sign there is on Windows.
    _running("iris-sync", state="syncing", error="boom", time=time.time() - iris_sync.LIVE_FRESH - 5)
    status = local.status()
    assert (status["running"], status["state"], status["pid"], status["live"]) == (False, "stopped", None, {})
    assert status["error"] == "boom"  # what it was complaining about is still told

    # Recent, but the process is gone.
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    _running("iris-sync", state="syncing", pid=ended.pid)
    assert not local.status()["running"]


def test_windows_never_signals_the_process_to_know_if_it_runs(monkeypatch):
    monkeypatch.setattr(iris_sync, "WINDOWS", True)
    monkeypatch.setattr(os, "kill", lambda *_a: pytest.fail("os.kill(pid, 0) interrupts a Windows process"))
    assert iris_sync._process_alive(os.getpid())


@pytest.mark.parametrize("app", APPS)
def test_pause_and_resume_from_the_command_line(app, capsys):
    main = APPS[app].main
    assert main(["pause", "--for", "2h30m"]) == 0
    paused, until = LocalControl(app).pause_state()
    assert paused and abs(until - time.time() - 9000) < 60
    said = capsys.readouterr().out
    assert "em pausa até" in said and "Não está rodando" in said  # kept for when it starts
    assert LocalControl(app).wishes_path.stat().st_mode & 0o777 == 0o600

    _running(app, state="idle")
    assert main(["pause"]) == 0
    assert LocalControl(app).pause_state() == (True, None)
    said = capsys.readouterr().out
    assert "até você retomar" in said and "Não está rodando" not in said

    assert main(["resume"]) == 0
    assert not LocalControl(app).paused()
    assert "retomado" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["pause", "--for", "soon"])


@pytest.mark.parametrize("app", APPS)
def test_status_works_before_signing_in(app, capsys):
    assert APPS[app].main(["status"]) == 0
    assert "não está rodando" in capsys.readouterr().out
    assert APPS[app].main(["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert (status["program"], status["running"], status["signed_in"]) == (app, False, False)


@pytest.mark.parametrize("app", APPS)
def test_status_tells_the_local_state_with_the_server_off(app, unreachable, capsys):
    config = {"iris-sync": iris_sync.Config, "iris-ai-worker": iris_ai_worker.WorkerConfig}[app]()
    config.server, config.device_id, config.refresh_token = unreachable, "pc-1", "secret-token"
    config.save()
    LocalControl(app).pause(3600)
    _running(app, state="paused", paused="computer", paused_here=True, done=7, error="Servidor inacessível")

    assert APPS[app].main(["status"]) == 0
    said = capsys.readouterr().out
    lines = said.splitlines()
    assert f"rodando (processo {os.getpid()})" in lines[0]
    assert "Em pausa até" in lines[1] and "Último erro: Servidor inacessível" in lines[2]
    if app == "iris-ai-worker":
        assert "Servidor: Servidor inacessível" in lines[3]  # its part failed, and says so

    assert APPS[app].main(["status", "--json"]) == 0
    raw = capsys.readouterr().out
    status = json.loads(raw)
    assert (status["running"], status["paused"], status["state"], status["live"]["done"]) == (True, True, "paused", 7)
    assert status["paused_until"] > time.time() and status["signed_in"] is True
    assert "secret-token" not in raw + said


def test_the_worker_json_never_asks_the_server(monkeypatch, capsys):
    """A window reads it every few seconds."""
    monkeypatch.setattr(iris_ai_worker, "_client", lambda: pytest.fail("asked the server"))
    assert iris_ai_worker.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["program"] == "iris-ai-worker"


def test_sync_json_carries_folders_last_pass_and_failures(tmp_path, capsys):
    config = iris_sync.Config(folders=[str(tmp_path), str(tmp_path / "gone")])
    config.save()
    state = iris_sync.State()
    state.record("/photos/IMG_0001.jpg", 1, 1, "", "failed", "boom", "network")
    state.record_pass("1 enviados")

    iris_sync.main(["status", "--json"])

    status = json.loads(capsys.readouterr().out)
    assert status["folders"] == [{"path": str(tmp_path), "missing": False},
                                 {"path": str(tmp_path / "gone"), "missing": True}]
    assert status["last_pass"]["summary"] == "1 enviados" and status["last_pass"]["at"]
    assert status["failures"] == [{"path": "/photos/IMG_0001.jpg", "error": "boom", "code": "network"}]


def test_sync_now_says_what_will_happen_and_does_not_cancel_a_pause(capsys):
    local = LocalControl("iris-sync")
    iris_sync.main(["sync-now"])
    assert "não está rodando" in capsys.readouterr().out
    asked = local.sync_requested()
    assert asked

    _running("iris-sync", state="idle")
    iris_sync.main(["sync-now"])
    assert "agora" in capsys.readouterr().out
    assert local.sync_requested() != asked

    local.pause()
    iris_sync.main(["sync-now"])
    assert "em pausa até você retomar" in capsys.readouterr().out
    assert local.paused()
