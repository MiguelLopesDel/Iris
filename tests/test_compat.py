"""The server, the app, iris-sync and the AI worker agree on versions (core/instance/compat.py).

Released together, run apart: these pin that what ships together is compatible,
and that a client too old is told so in words instead of failing oddly.
"""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

from fastapi.testclient import TestClient

from core.instance import compat

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "desktop"))

import iris_sync  # noqa: E402


def _pyproject_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)["project"]["version"]


def _kotlin_const(name: str) -> int:
    source = (ROOT / "android/app/src/main/java/com/iris/app/data/remote/ServerCompat.kt").read_text()
    return int(re.search(rf"const val {name} = (\d+)", source).group(1))


def test_what_ships_together_speaks_the_same_protocol():
    # iris-sync is handed out by the server and updates itself from it: same version.
    assert iris_sync.VERSION == _pyproject_version(), "suba VERSION em desktop/iris_sync.py junto com o pyproject.toml"
    assert iris_sync.PROTOCOL == compat.PROTOCOL
    assert _kotlin_const("PROTOCOL") == compat.PROTOCOL
    # Each client of this release is served by this server, and serves with it.
    for protocol in (iris_sync.PROTOCOL, _kotlin_const("PROTOCOL")):
        assert compat.MIN_PROTOCOL <= protocol <= compat.PROTOCOL
    assert _kotlin_const("MIN_SERVER_PROTOCOL") <= compat.PROTOCOL
    assert compat.MIN_PROTOCOL <= compat.PROTOCOL


def test_each_side_keeps_serving_the_previous_protocols():
    """No release can refuse a program that is only COMPAT_WINDOW protocols behind."""
    window = compat.COMPAT_WINDOW
    assert window >= 1
    assert compat.MIN_PROTOCOL <= max(1, compat.PROTOCOL - window)
    app = _kotlin_const("PROTOCOL")
    assert _kotlin_const("MIN_SERVER_PROTOCOL") <= max(1, app - window)


def test_the_client_header_is_read_strictly():
    assert compat.parse_client("iris-sync/0.15.0; protocol=2") == compat.Client("iris-sync", "0.15.0", 2)
    assert compat.parse_client("android/0.14.1") == compat.Client("android", "0.14.1", 1)
    assert compat.parse_client("okhttp/4.12") is None
    assert compat.parse_client("android/1; protocol=2; drop table") is None
    assert compat.parse_client(None) is None


def test_a_client_too_old_is_told_what_to_update(monkeypatch):
    import server

    monkeypatch.setattr(compat, "MIN_PROTOCOL", 3)
    with TestClient(server.app) as http:
        old = {compat.CLIENT_HEADER: "android/0.10.0; protocol=2"}
        refused = http.get("/api/records/timeline", headers=old)
        assert refused.status_code == 426
        assert refused.json()["code"] == "client_too_old" and "app Iris" in refused.json()["detail"]
        # It can still learn that, and find its update.
        for path in ("/healthz", "/api/version"):
            assert http.get(path, headers=old).status_code == 200
        assert http.get("/healthz").json()["min_protocol"] == 3
        # A client that does not say what it is predates all this: served as before.
        assert http.get("/healthz").headers[compat.SERVER_HEADER].endswith("protocol=2; min-protocol=3")


def test_every_answer_says_which_server_it_is():
    import server

    with TestClient(server.app) as http:
        answer = http.get("/api/version")
    assert answer.json()["protocol"] == compat.PROTOCOL
    assert answer.json()["iris_sync"]["version"] == iris_sync.VERSION
    assert iris_sync.server_protocol(answer.headers[compat.SERVER_HEADER]) == compat.PROTOCOL
    assert iris_sync.server_protocol(None) == 1
