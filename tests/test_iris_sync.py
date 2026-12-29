"""iris-sync, the desktop folder sync, against a real server.

It signs in as a device and sends what the library lacks over the phone's
resumable protocol; these tests pin what a user relies on: new photos arrive,
nothing is sent twice, a changed file is looked at again, and a revoked
session stops with a clear message instead of retrying forever.
"""
from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "desktop"))

import iris_sync  # noqa: E402

PASSWORD = "synthetic password 1"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch):
    """Never the config, state or live status of an iris-sync really installed here."""
    (tmp_path / ".runtime").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / ".runtime"))


@pytest.fixture
def server(tmp_path: Path):
    home = tmp_path / "server"
    home.mkdir()
    env = dict(
        os.environ, PYTHONPATH=str(ROOT), IRIS_SERVER_MODE="private",
        IRIS_SESSION_HTTPS_ONLY="false", IRIS_LOAD_MODEL="0", IRIS_THUMBNAIL_WARMUP="0",
        IRIS_BACKEND_PRELOAD="0",
    )
    subprocess.run(
        [sys.executable, "-c", (
            "from pathlib import Path\n"
            "from core.accounts.auth import hash_password\n"
            "from core.catalog.indexer_db import init_db\n"
            "from core.accounts.users_db import create_user\n"
            f"ana = create_user(Path('data/users.db'), Path('data'), username='ana', is_admin=True,"
            f" password_hash=hash_password({PASSWORD!r}))\n"
            "init_db(ana.db_path).close()\n"
        )],
        cwd=home, env=env, check=True, timeout=60,
    )
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server:app", "--app-dir", str(ROOT),
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=home, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(200):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("server did not start")
        yield base, home / "data"
    finally:
        process.terminate()
        process.wait(timeout=20)


@pytest.fixture
def desktop(tmp_path: Path, monkeypatch):
    """This computer: its config and state live in the test's directory."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path))  # folder suggestions look here, not at the real home
    photos = tmp_path / "Imagens"
    (photos / "Viagem").mkdir(parents=True)
    return photos


def _photo(path: Path, color: tuple[int, int, int], age_seconds: int = 3600) -> Path:
    Image.new("RGB", (16, 16), color).save(path)
    old = time.time() - age_seconds
    os.utime(path, (old, old))
    return path


def _library_count(data: Path) -> int:
    db = next((data / "users").glob("*/*.db"))
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]


def _wait_for_library(data: Path, expected: int) -> None:
    for _ in range(100):
        if _library_count(data) == expected:
            return
        time.sleep(0.1)
    assert _library_count(data) == expected


def test_a_folder_reaches_the_library_once(server, desktop):
    base, data = server
    _photo(desktop / "IMG_0001.jpg", (200, 40, 40))
    _photo(desktop / "Viagem" / "IMG_0002.jpg", (40, 200, 40))
    _photo(desktop / "Viagem" / "IMG_0003.png", (40, 40, 200))
    (desktop / "notas.txt").write_text("not media")

    config = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    config.folders = [str(desktop)]
    config.save()
    state = iris_sync.State()

    first = iris_sync.sync_once(iris_sync.Client(config), config, state, log=lambda _m: None)
    assert (first.sent, first.already, first.failed) == (3, 0, 0)
    _wait_for_library(data, 3)

    # Unchanged files are not even hashed again: nothing to check, nothing sent.
    second = iris_sync.sync_once(iris_sync.Client(config), config, state, log=lambda _m: None)
    assert (second.sent, second.already, second.failed) == (0, 0, 0)

    # A new photo goes; a copy of one already there is found by content.
    _photo(desktop / "Viagem" / "IMG_0004.jpg", (90, 90, 90))
    (desktop / "copia.jpg").write_bytes((desktop / "IMG_0001.jpg").read_bytes())
    os.utime(desktop / "copia.jpg", (time.time() - 3600,) * 2)
    third = iris_sync.sync_once(iris_sync.Client(config), config, state, log=lambda _m: None)
    assert (third.sent, third.already, third.failed) == (1, 1, 0)
    _wait_for_library(data, 4)


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux file names are plain bytes")
def test_a_name_that_is_not_utf8_does_not_stop_the_others(server, desktop, capsys):
    base, data = server
    _photo(desktop / "IMG_0001.jpg", (200, 40, 40))
    # "férias" as an old Windows disk or zip wrote it.
    old = os.fsencode(desktop) + b"/f\xe9rias"
    os.mkdir(old)
    os.rename(_photo(desktop / "x.jpg", (40, 200, 40)), old + b"/praia_\xe7.jpg")
    config = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    config.folders = [str(desktop)]
    state = iris_sync.State()
    seen = []

    first = iris_sync.sync_once(iris_sync.Client(config), config, state,
                                progress=lambda _done, _total, current: seen.append(current.encode()))
    assert (first.sent, first.failed) == (2, 0)
    _wait_for_library(data, 2)
    second = iris_sync.sync_once(iris_sync.Client(config), config, state)
    assert (second.sent, second.already, second.failed) == (0, 0, 0)
    with sqlite3.connect(next((data / "users").glob("*/*.db"))) as conn:
        names = {row[0] for row in conn.execute("SELECT arquivo FROM media")}
    assert "praia_ç.jpg" in names, names


def test_a_photo_dated_in_the_future_is_sent(server, desktop):
    base, _data = server
    _photo(desktop / "IMG_0001.jpg", (200, 40, 40), age_seconds=-10 * 365 * 86400)
    config = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    config.folders = [str(desktop)]

    summary = iris_sync.sync_once(iris_sync.Client(config), config, iris_sync.State(), log=lambda _m: None)

    assert (summary.sent, summary.waiting) == (1, 0)


def test_adding_a_folder_while_the_service_runs_is_kept_when_it_renews_its_session(server, desktop):
    base, _data = server
    service = iris_sync.Client(iris_sync.login(base, "ana", PASSWORD, "Computador de teste"))
    before = iris_sync.Config.load().refresh_token

    iris_sync.cmd_add(SimpleNamespace(folder=str(desktop)))
    service.refresh()

    saved = iris_sync.Config.load()
    assert saved.folders == [str(desktop.resolve())]
    assert saved.refresh_token != before

    iris_sync.cmd_remove(SimpleNamespace(folder=str(desktop)))
    service.refresh()
    assert iris_sync.Config.load().folders == []


def test_a_file_still_being_written_waits_for_the_next_pass(server, desktop):
    base, _data = server
    _photo(desktop / "importando.jpg", (10, 10, 10), age_seconds=0)
    config = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    config.folders = [str(desktop)]
    state = iris_sync.State()

    summary = iris_sync.sync_once(iris_sync.Client(config), config, state, log=lambda _m: None)

    assert (summary.sent, summary.waiting) == (0, 1)


def test_a_session_ended_on_the_server_stops_with_a_clear_message(server, desktop):
    base, _data = server
    _photo(desktop / "IMG_0001.jpg", (200, 40, 40))
    config = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    config.folders = [str(desktop)]
    config.refresh_token = "revoked"  # as after "Sair" in Sistema → Dispositivos
    config.save()

    with pytest.raises(iris_sync.SyncError, match="iris-sync login"):
        iris_sync.sync_once(iris_sync.Client(config), config, iris_sync.State(), log=lambda _m: None)


def test_signing_out_here_ends_the_session_on_the_server(server, desktop, capsys):
    base, _data = server
    kept = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    copy = (kept.device_id, kept.refresh_token)

    iris_sync.cmd_logout(None)

    assert "no servidor" in capsys.readouterr().out
    assert iris_sync.Config.load().refresh_token == ""
    # A copy of the token (an old backup of the computer, say) opens nothing.
    kept.device_id, kept.refresh_token = copy
    with pytest.raises(iris_sync.SyncError, match="iris-sync login"):
        iris_sync.Client(kept)._trade_refresh_token()


def test_signing_out_works_with_the_server_out_of_reach(server, desktop, capsys):
    base, _data = server
    config = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    config.server = f"http://127.0.0.1:{_free_port()}"
    config.save()

    iris_sync.cmd_logout(None)

    assert "Sistema → Dispositivos" in capsys.readouterr().out
    assert iris_sync.Config.load().refresh_token == ""


def test_the_refresh_token_is_kept_only_readable_by_this_user(server, desktop):
    base, _data = server
    iris_sync.login(base, "ana", PASSWORD, "Computador de teste")

    mode = (iris_sync.config_dir() / "config.json").stat().st_mode & 0o777

    assert mode == 0o600


def _browser(base: str):
    """A signed-in web page of the same account (session cookie)."""
    import http.cookiejar
    import json
    import urllib.error
    import urllib.parse

    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    login = urllib.parse.urlencode({"username": "ana", "password": PASSWORD}).encode()
    opener.open(base + "/api/auth/login", data=login, timeout=10)

    def call(method: str, path: str, body=None, raw: bool = False):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(base + path, data=data, method=method,
                                         headers={"Content-Type": "application/json"} if data else {})
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, (response.read().decode() if raw else json.load(response))
        except urllib.error.HTTPError as exc:
            return exc.code, {}

    return call


def test_folders_are_chosen_and_watched_from_the_web(server, desktop):
    import threading

    base, _data = server
    _photo(desktop / "Viagem" / "IMG_0001.jpg", (10, 20, 30))
    (desktop / "Viagem" / "som.mp3").write_bytes(b"ID3")  # audio counts as media too
    config = iris_sync.login(base, "ana", PASSWORD, "Notebook da sala")
    config.folders = [str(desktop)]  # chosen here first, with `iris-sync add`
    config.save()
    status, wake = iris_sync.Status(), threading.Event()
    control = iris_sync.Control(config, status, wake, log=lambda _m: None)
    web = _browser(base)

    # The computer checks in: the web sees it online, with the folder it already had.
    status.update(state="syncing", done=3, total=10, current="IMG_0001.jpg")
    assert control.check_in() is False
    code, body = web("GET", "/api/sync/desktop/agents")
    [agent] = body["agents"]
    assert (agent["name"], agent["online"], agent["folders"]) == ("Notebook da sala", True, [str(desktop)])
    assert agent["status"]["done"] == 3 and agent["roots"]

    # Browsing: the web asks for a folder, the computer answers on its next check-ins.
    code, asked = web("POST", f"/api/sync/desktop/agents/{agent['device_id']}/browse", {"path": str(desktop)})
    assert code == 200
    assert web("GET", f"/api/sync/desktop/agents/{agent['device_id']}/browse/{asked['request_id']}")[1] == {"state": "pending"}
    assert control.check_in() is True   # listed; sends it at once
    control.check_in()
    code, listing = web("GET", f"/api/sync/desktop/agents/{agent['device_id']}/browse/{asked['request_id']}")
    assert listing["state"] == "done" and listing["path"] == str(desktop)
    assert listing["entries"] == [{"name": "Viagem", "path": str(desktop / "Viagem"), "media": 2}]

    # Choosing folders on the web reaches the computer and wakes its sync.
    chosen = [str(desktop / "Viagem")]
    assert web("PUT", f"/api/sync/desktop/agents/{agent['device_id']}/folders", {"folders": chosen})[0] == 200
    control.check_in()
    assert iris_sync.Config.load().folders == chosen and wake.is_set()

    # Only the computer itself checks in; other accounts' or unknown computers are not found.
    assert web("POST", "/api/sync/desktop/check-in", {})[0] == 403
    assert web("PUT", "/api/sync/desktop/agents/nope/folders", {"folders": []})[0] == 404
    assert web("PUT", f"/api/sync/desktop/agents/{agent['device_id']}/folders", {"folders": "x"})[0] == 400


def test_the_listing_skips_hidden_and_system_folders(tmp_path):
    (tmp_path / ".cache").mkdir()
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "Fotos").mkdir()
    _photo(tmp_path / "Fotos" / "a.jpg", (1, 2, 3))
    listing = iris_sync.list_folder(str(tmp_path))
    assert [e["name"] for e in listing["entries"]] == ["Fotos"]
    assert listing["parent"] == str(tmp_path.parent)
    assert iris_sync.list_folder(str(tmp_path / "nada"))["error"]
    home = iris_sync.list_folder("")["entries"][0]
    assert (home["path"], home["name"], home["home"]) == (str(Path.home()), "Sua pasta pessoal", True)


def _installer(web, os_name: str, base: str) -> str:
    status, text = web("POST", "/api/sync/desktop/installer", {"os": os_name, "server": base}, raw=True)
    assert status == 200
    return text


def test_an_installer_signs_the_computer_in_once_without_a_password(server, desktop):
    import base64
    import re

    base, _data = server
    web = _browser(base)
    linux = _installer(web, "linux", base)
    windows = _installer(web, "windows", base)

    # iris-sync travels inside, whole: nothing else to download on the computer.
    payload = linux.split(f"\n{'__IRIS_SYNC_BASE64__'}\n", 1)[1]
    assert base64.b64decode("".join(payload.split())) == (ROOT / "desktop" / "iris_sync.py").read_bytes()
    marker = windows.rindex("__IRIS_SYNC_BASE64__")
    assert base64.b64decode("".join(windows[marker + 20:].split())) == (ROOT / "desktop" / "iris_sync.py").read_bytes()
    assert "\r\n" in windows and "winget install" in windows

    code = re.search(r"IRIS_CODE='([^']+)'", linux).group(1)
    config = iris_sync.setup(base, code, "", "Notebook da cozinha")
    assert config.device_id and config.refresh_token
    status, body = web("GET", "/api/sync/desktop/agents")
    assert [a["name"] for a in body["agents"]] == ["Notebook da cozinha"]

    # The code works once; a made-up one never.
    with pytest.raises(iris_sync.SyncError, match="vencido"):
        iris_sync.setup(base, code, "", "Outro")
    with pytest.raises(iris_sync.SyncError):
        iris_sync.setup(base, "made-up", "", "Outro")
    # Nor one whose browser session was signed out before it was used.
    left = re.search(r"IRIS_CODE='([^']+)'", _installer(web, "linux", base)).group(1)
    current = next(d for d in web("GET", "/api/sync/devices")[1]["devices"] if d["current"])
    assert _browser(base)("DELETE", f"/api/sync/devices/{current['id']}")[0] == 200
    with pytest.raises(iris_sync.SyncError, match="vencido"):
        iris_sync.setup(base, left, "", "Outro")
    web = _browser(base)
    # Nothing but a plain address goes into the script.
    assert web("POST", "/api/sync/desktop/installer", {"os": "linux", "server": "http://x'; rm -rf ~"})[0] == 400
    assert web("POST", "/api/sync/desktop/installer", {"os": "mac", "server": base})[0] == 400


def test_the_folder_can_be_chosen_in_the_computers_own_window(server, desktop, monkeypatch):
    import threading

    base, _data = server
    chosen = desktop / "Viagem"
    shown = threading.Event()

    def window():
        shown.set()
        return {"path": str(chosen), "entries": [], "error": ""}

    monkeypatch.setattr(iris_sync, "native_picker_available", lambda: True)
    monkeypatch.setattr(iris_sync, "pick_folder_natively", window)
    config = iris_sync.login(base, "ana", PASSWORD, "PC da sala")
    control = iris_sync.Control(config, iris_sync.Status(), threading.Event(), log=lambda _m: None)
    web = _browser(base)
    control.check_in()
    [agent] = web("GET", "/api/sync/desktop/agents")[1]["agents"]
    assert agent["status"]["native_picker"] is True

    # The web asks for the window; the computer opens it while it keeps checking in.
    asked = web("POST", f"/api/sync/desktop/agents/{agent['device_id']}/browse", {"path": "::pick::"})[1]
    assert control.check_in() is False
    assert shown.wait(5)
    for _ in range(50):
        if control._answer is not None:
            break
        time.sleep(0.05)
    control.check_in()  # the same request again does not open a second window
    result = web("GET", f"/api/sync/desktop/agents/{agent['device_id']}/browse/{asked['request_id']}")[1]
    assert (result["state"], result["path"], result["error"]) == ("done", str(chosen), "")


def test_one_card_per_computer_with_its_sync_and_its_ai_worker(server, desktop):
    base, _data = server

    class WorkerConfig(iris_sync.Config):
        APP = "iris-ai-worker-test"

    sync = iris_sync.login(base, "ana", PASSWORD, "PC do escritório")
    worker = iris_sync.login(base, "ana", PASSWORD, "PC do escritório (IA)",
                             config_class=WorkerConfig, platform="ai-worker")
    web = _browser(base)
    machine = iris_sync.machine_id()
    for config, status in ((sync, {"state": "idle"}), (worker, {"state": "working", "done": 7, "queue": 30})):
        code, _ = iris_sync.Client(config).request("POST", "/api/sync/desktop/check-in", json_body={
            "machine": machine, "utc_offset": -180, "os": "linux", "status": status,
        })
        assert code == 200

    [computer] = web("GET", "/api/sync/desktop/computers")[1]["computers"]
    assert computer["name"] == "PC do escritório" and computer["online"]
    assert computer["sync"]["device_id"] == sync.device_id
    ai = computer["ai"]
    assert (ai["device_id"], ai["status"]["done"], ai["paused"], ai["hours"]) == (worker.device_id, 7, False, "")

    # Pause and hours are set from the web, on the worker only.
    assert web("PUT", f"/api/sync/desktop/ai/{worker.device_id}", {"paused": True, "hours": "night"})[0] == 200
    [computer] = web("GET", "/api/sync/desktop/computers")[1]["computers"]
    assert (computer["ai"]["paused"], computer["ai"]["hours"]) == (True, "night")
    assert web("PUT", f"/api/sync/desktop/ai/{worker.device_id}", {"hours": "sometimes"})[0] == 400
    assert web("PUT", f"/api/sync/desktop/ai/{sync.device_id}", {"paused": True})[0] == 404


def test_only_at_night_follows_the_computers_clock(tmp_path):
    import datetime as dt

    from core.sync import desktop_agents

    db = tmp_path / "users.db"
    desktop_agents.set_ai_hours(db, 1, "worker-1", "night")
    with desktop_agents._connect(db) as conn:
        conn.execute("UPDATE desktop_agents SET utc_offset = -180 WHERE device_id = 'worker-1'")
    at = lambda hour: dt.datetime(2026, 11, 30, hour, 0, tzinfo=dt.UTC)  # noqa: E731
    # 23h UTC is 20h on a computer at UTC-3: evening, not night yet.
    assert desktop_agents.outside_hours(db, "worker-1", at(23)) is True
    assert desktop_agents.outside_hours(db, "worker-1", at(2)) is False    # 23h there
    assert desktop_agents.outside_hours(db, "worker-1", at(9)) is False    # 6h there
    assert desktop_agents.outside_hours(db, "worker-1", at(11)) is True    # 8h there
    assert desktop_agents.outside_hours(db, "someone-else", at(12)) is False


def test_an_older_iris_sync_updates_itself_from_the_server(server, desktop, tmp_path, monkeypatch):
    base, _data = server
    config = iris_sync.login(base, "ana", PASSWORD, "PC antigo")
    installed = tmp_path / "installed" / "iris_sync.py"
    installed.parent.mkdir()
    installed.write_text('VERSION = "0.0.1"\nprint("old")\n', encoding="utf-8")
    client = iris_sync.Client(config)

    # The same version as the server's: nothing to do.
    assert iris_sync.self_update(client, script=installed, log=lambda _m: None) is False
    # An older one gets the server's copy, whole, in place.
    monkeypatch.setattr(iris_sync, "VERSION", "0.0.1")
    assert iris_sync.self_update(client, script=installed, log=lambda _m: None) is True
    assert installed.read_bytes() == (ROOT / "desktop" / "iris_sync.py").read_bytes()
    assert not installed.with_name("iris_sync.py.new").exists()


def test_each_folder_reports_what_is_in_iris_waiting_and_failed(server, desktop, tmp_path):
    base, _data = server
    _photo(desktop / "IMG_0001.jpg", (200, 40, 40))
    _photo(desktop / "Viagem" / "IMG_0002.jpg", (40, 200, 40))
    _photo(desktop / "importando.jpg", (1, 2, 3), age_seconds=0)  # still being written
    other = tmp_path / "Videos"
    other.mkdir()
    locked = other / "VID_0001.mp4"
    locked.write_bytes(b"\x00" * 64)
    os.utime(locked, (time.time() - 3600,) * 2)
    locked.chmod(0)
    gone = str(tmp_path / "Removida")
    config = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    config.folders = [str(desktop), str(other), gone]
    state = iris_sync.State()
    reports = []

    try:
        iris_sync.sync_once(iris_sync.Client(config), config, state, log=lambda _m: None,
                            report_status=reports.append)
    finally:
        locked.chmod(0o644)

    final = {f["path"]: f for f in reports[-1]["folders"]}
    assert final[str(desktop)] == {"path": str(desktop), "files": 3, "in_iris": 2, "pending": 1,
                                   "failed": 0, "missing": False}
    if os.geteuid() != 0:  # root reads anything
        assert (final[str(other)]["failed"], final[str(other)]["pending"]) == (1, 0)
        [failure] = iris_sync.failure_report(config.folders, state)
        assert (failure["folder"], failure["code"]) == (str(other), "permission")
    assert final[gone]["missing"] is True
    # While a file was being sent, the web knew which folder it came from.
    assert any(r["current_folder"] == str(desktop) for r in reports)
    assert reports[-1]["current_folder"] == ""


def test_photo_folders_not_chosen_are_suggested_with_their_size(tmp_path):
    pictures = tmp_path / "Pictures"
    (pictures / "Screenshots").mkdir(parents=True)
    _photo(pictures / "IMG_0001.jpg", (1, 1, 1))
    _photo(pictures / "Screenshots" / "shot.png", (2, 2, 2))
    (tmp_path / "Downloads").mkdir()
    (tmp_path / "Downloads" / "notes.txt").write_text("not media")
    (tmp_path / "Videos").mkdir()
    _photo(tmp_path / "Videos" / "clip.jpg", (3, 3, 3))

    found = iris_sync.suggest_folders([], home=tmp_path)
    # Pictures holds its Screenshots: offered once; a folder without media is not offered.
    assert [(f["kind"], f["media"], f["more"]) for f in found] == [("pictures", 2, False), ("videos", 1, False)]

    # A chosen folder inside Pictures: Pictures is no longer offered, its other part is.
    chosen = [str(pictures / "Camera")]
    (pictures / "Camera").mkdir()
    kinds = [f["kind"] for f in iris_sync.suggest_folders(chosen, home=tmp_path)]
    assert kinds == ["screenshots", "videos"]


def test_the_web_sees_folder_covers_and_a_bounded_status(server, desktop):
    base, _data = server
    _photo(desktop / "IMG_0001.jpg", (200, 40, 40))
    _photo(desktop / "Viagem" / "IMG_0002.jpg", (40, 200, 40))
    config = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    config.folders = [str(desktop)]
    config.save()
    iris_sync.sync_once(iris_sync.Client(config), config, iris_sync.State(), log=lambda _m: None)
    web = _browser(base)

    code, _ = iris_sync.Client(config).request("POST", "/api/sync/desktop/check-in", json_body={
        "folders": [str(desktop)],
        "status": {
            "state": "idle", "last_summary": "x" * 5000, "nested": {"dropped": True},
            "folders": [{"path": str(desktop), "files": 2, "in_iris": 2, "pending": -4, "failed": "many"}],
            "failures": [{"path": f"/f/{i}.jpg", "error": "e", "code": "network", "extra": 1} for i in range(500)],
            "suggestions": [{"path": "/s", "kind": "pictures", "media": 3}] * 100,
        },
    })
    assert code == 200

    [computer] = web("GET", "/api/sync/desktop/computers")[1]["computers"]
    status = computer["sync"]["status"]
    assert len(status["last_summary"]) == 300 and "nested" not in status
    assert status["folders"] == [{"path": str(desktop), "missing": False, "files": 2, "in_iris": 2,
                                  "pending": 0, "failed": 0}]
    assert len(status["failures"]) == 50 and "extra" not in status["failures"][0]
    assert len(status["suggestions"]) == 12
    # The folder shows the pictures last sent from it (subfolders too), newest first.
    covers = computer["sync"]["covers"][str(desktop)]
    assert len(covers) == 2 and all(url.startswith("/thumbs/") for url in covers)


def test_a_state_from_an_older_iris_sync_keeps_its_files(desktop):
    path = iris_sync.state_dir() / "state.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE files (path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER,"
                     " sha256 TEXT, outcome TEXT, error TEXT, updated_at TEXT)")
        conn.execute("INSERT INTO files VALUES ('/a.jpg', 1, 2, 'x', 'failed', 'boom', '2026-01-01')")

    state = iris_sync.State()

    assert state.failures() == [("/a.jpg", "boom", "")]


def test_send_stops_instead_of_looping_when_file_shrinks_or_conflicts_repeat(tmp_path):
    photo = tmp_path / "shrunk.jpg"
    photo.write_bytes(b"abcd")
    # Candidate thinks the file is larger than what is on disk now.
    candidate = iris_sync.Candidate(
        path=photo, root=tmp_path, size=10, mtime_ns=1, folder=str(tmp_path),
    )
    calls: list[tuple[str, str]] = []

    class FakeClient:
        def sleep(self, _seconds):
            pass

        def request(self, method, path, **_kwargs):
            calls.append((method, path))
            return 200, {"offset": 4}

    with pytest.raises(RuntimeError, match="truncado"):
        iris_sync.send(FakeClient(), candidate, "up-1", 0, 4)
    assert len(calls) == 1

    # Repeated 409 conflicts must stop after MAX_CONFLICT_RETRIES instead of spinning forever.
    conflict_calls = 0
    sleeps: list[float] = []

    class ConflictClient:
        def sleep(self, seconds):
            sleeps.append(seconds)

        def request(self, method, path, **_kwargs):
            nonlocal conflict_calls
            if method == "PUT":
                conflict_calls += 1
                return 409, {"detail": "offset mismatch"}
            return 200, {"state": "uploading", "offset": 0}

    full = iris_sync.Candidate(
        path=photo, root=tmp_path, size=4, mtime_ns=1, folder=str(tmp_path),
    )
    with pytest.raises(RuntimeError, match="Conflito repetido"):
        iris_sync.send(ConflictClient(), full, "up-2", 0, 4)
    assert conflict_calls == iris_sync.MAX_CONFLICT_RETRIES + 1
    assert len(sleeps) == iris_sync.MAX_CONFLICT_RETRIES


def test_control_loop_backs_off_on_errors_and_too_old(desktop, monkeypatch):
    import threading

    config = iris_sync.Config(server="http://127.0.0.1:9", device_id="pc-1", refresh_token="r1")
    config.save()
    control = iris_sync.Control(config, iris_sync.Status(), threading.Event(), log=lambda _m: None)

    outcomes = [
        iris_sync.SyncError("offline"),
        iris_sync.SyncError("offline"),
        iris_sync.TooOld("upgrade"),
        False,
    ]
    waits: list[float] = []

    def fake_check_in():
        item = outcomes.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def fake_wait(timeout=None):
        waits.append(timeout)
        if not outcomes:
            control.stopping.set()
        return control.stopping.is_set()

    monkeypatch.setattr(control, "check_in", fake_check_in)
    monkeypatch.setattr(control.stopping, "wait", fake_wait)

    control.loop()

    assert waits == [3, 6, 3600, 3]


def test_control_check_in_preserves_refresh_token_rotated_mid_request(desktop, monkeypatch):
    import threading

    config = iris_sync.Config(server="http://127.0.0.1:9", device_id="pc-1", refresh_token="token-v1", folders=[])
    config.save()
    client = iris_sync.Client(config)
    control = iris_sync.Control(config, iris_sync.Status(), threading.Event(), log=lambda _m: None, client=client)

    def fake_request(_method, _path, **_kwargs):
        # Simulate another thread (or this call) rotating and persisting the refresh token.
        config.refresh_token = "token-v2"
        config.save()
        return 200, {"folders": [str(desktop)]}

    monkeypatch.setattr(client, "request", fake_request)

    control.check_in()

    saved = iris_sync.Config.load()
    assert saved.folders == [str(desktop)]
    assert saved.refresh_token == "token-v2"
    assert client.config.folders == [str(desktop)]


# -- controlled from the computer itself (LocalControl) ------------------------------------


def _wait(condition, seconds: float = 15.0):
    deadline = time.monotonic() + seconds
    while not (found := condition()):
        assert time.monotonic() < deadline, "did not happen in time"
        time.sleep(0.02)
    return found


def test_a_pause_stops_a_pass_inside_a_file_and_the_next_one_goes_on_from_there(server, desktop, monkeypatch):
    base, data = server
    _photo(desktop / "IMG_0001.jpg", (200, 40, 40))
    large = desktop / "IMG_0002.png"
    Image.frombytes("RGB", (200, 200), os.urandom(120_000)).save(large)
    os.utime(large, (time.time() - 3600,) * 2)
    _photo(desktop / "Viagem" / "IMG_0003.jpg", (40, 40, 200))
    config = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    config.folders = [str(desktop)]
    state = iris_sync.State()
    chunk = 16_000
    monkeypatch.setattr(iris_sync, "send", lambda client, candidate, upload_id, offset, _size, check, send=iris_sync.send:
                        send(client, candidate, upload_id, offset, chunk, check))
    client = iris_sync.Client(config)
    local = iris_sync.LocalControl("iris-sync")
    offsets: list[int] = []
    ask = client.request

    def request(method, path, **kwargs):
        answer = ask(method, path, **kwargs)
        if method == "PUT" and len(kwargs["data"]) == chunk:  # a piece of the large one
            offsets.append(int(path.split("offset=")[1]))
            if len(offsets) == 3:
                local.pause()
        return answer

    monkeypatch.setattr(client, "request", request)

    with pytest.raises(iris_sync.Paused):
        iris_sync.sync_once(client, config, state, log=lambda _m: None, paused=local.paused)

    assert offsets == [0, chunk, 2 * chunk]  # not one more chunk
    assert state.failures() == [] and state.last_pass() is None
    assert state.db.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1  # the one sent before it

    local.resume()
    summary = iris_sync.sync_once(client, config, state, log=lambda _m: None, paused=local.paused)

    assert offsets[3] == 3 * chunk and offsets == sorted(set(offsets))  # nothing sent twice
    assert (summary.sent, summary.already, summary.failed) == (2, 0, 0)
    assert state.last_pass()[1] == summary.text()
    _wait_for_library(data, 3)


def test_the_service_obeys_pause_resume_and_sync_now(server, desktop, monkeypatch, capsys):
    """The real `run`, told what to do only through the local files."""
    import threading

    base, data = server
    web = _browser(base)
    _photo(desktop / "IMG_0001.jpg", (200, 40, 40))
    config = iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    config.folders = [str(desktop)]
    config.save()
    monkeypatch.setattr(iris_sync, "LOCAL_POLL", 0.05)
    monkeypatch.setattr(iris_sync, "LIVE_GAP", 0.0)
    monkeypatch.setattr(iris_sync, "CHECK_IN_SECONDS", 0.2)
    handlers: dict = {}
    monkeypatch.setattr(iris_sync.signal, "signal", handlers.__setitem__)
    local = iris_sync.LocalControl("iris-sync")
    local.pause()  # before it starts: a pause made earlier still holds

    def seen_on_the_web() -> dict:
        [computer] = web("GET", "/api/sync/desktop/computers")[1]["computers"]
        return computer

    service = threading.Thread(target=iris_sync.main, args=(["run", "--interval", "3600"],), daemon=True)
    service.start()
    try:
        _wait(lambda: local.status()["state"] == "paused")
        shown = _wait(lambda: (c := seen_on_the_web())["online"] and c["sync"]["status"].get("paused_here") and c)
        assert (shown["sync"]["status"]["state"], shown["sync"]["status"]["paused_until"]) == ("paused", 0)
        assert _library_count(data) == 0

        local.pause(3600)  # given an end: the page learns it
        _wait(lambda: seen_on_the_web()["sync"]["status"]["paused_until"] > time.time())

        local.resume()
        _wait_for_library(data, 1)
        _wait(lambda: local.status()["state"] == "idle" and local.status()["live"].get("last_pass_at"))

        # An hour until the next pass, unless asked.
        _photo(desktop / "IMG_0002.jpg", (40, 200, 40))
        iris_sync.main(["sync-now"])
        _wait_for_library(data, 2)

        # Asked while paused: it waits, and is done on resuming.
        _wait(lambda: local.status()["state"] == "idle")
        local.pause()
        _wait(lambda: local.status()["state"] == "paused")
        _photo(desktop / "IMG_0003.jpg", (40, 40, 200))
        iris_sync.main(["sync-now"])
        time.sleep(0.3)
        assert _library_count(data) == 2 and local.paused()
        local.resume()
        _wait_for_library(data, 3)
        assert iris_sync.State().failures() == []
    finally:
        handlers[iris_sync.signal.SIGTERM]()
        service.join(timeout=20)
    assert not service.is_alive()
    assert local.status()["running"] is False


def test_a_command_run_beside_the_service_does_not_sign_the_computer_out(server, desktop, monkeypatch):
    """`status` and `once` trade the same rotating token: the service must go on with the
    new one, since the server signs out a device that presents a replaced one later."""
    base, _data = server
    service = iris_sync.Client(iris_sync.login(base, "ana", PASSWORD, "Computador de teste"))
    service.refresh()
    iris_sync.Client(iris_sync.Config.load()).refresh()  # another process, meanwhile
    traded = iris_sync.Config.load().refresh_token
    presented: list[bytes] = []
    send = service._open
    monkeypatch.setattr(service, "_open", lambda *args, **kw: presented.append(args[2]) or send(*args, **kw))

    service.refresh()

    assert traded.encode() in presented[0]


def test_a_service_that_started_offline_uses_the_token_another_command_traded(server, desktop):
    base, _data = server
    iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    service = iris_sync.Client(iris_sync.Config.load())  # no request got through yet
    iris_sync.Client(iris_sync.Config.load()).refresh()
    traded = iris_sync.Config.load().refresh_token
    presented: list[bytes] = []
    send = service._open
    service._open = lambda *args, **kw: presented.append(args[2]) or send(*args, **kw)

    service.refresh()

    assert traded.encode() in presented[0]


def test_two_processes_refreshing_at_once_leave_a_token_the_server_accepts(server, desktop):
    """The one that answers last must not save its token over a newer one."""
    base, _data = server
    iris_sync.login(base, "ana", PASSWORD, "Computador de teste")
    slow, quick = (iris_sync.Client(iris_sync.Config.load()) for _ in range(2))
    other = threading.Thread(target=quick.refresh)
    send = slow._open

    def answered_late(*args, **kw):
        response = send(*args, **kw)  # traded on the server, not saved here yet
        other.start()
        other.join(timeout=2)  # time enough to trade and save, were it not made to wait
        return response

    slow._open = answered_late
    slow.refresh()
    other.join(timeout=20)

    assert not other.is_alive()
    iris_sync.Client(iris_sync.Config.load()).refresh()
    quick.refresh()
