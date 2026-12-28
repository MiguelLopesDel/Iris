"""iris-sync's first connection to a server with its own certificate authority."""
from __future__ import annotations

import http.server
import json
import ssl
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from core.accounts import server_identity, tls

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "desktop"))

import iris_sync  # noqa: E402


@contextmanager
def _server(data_dir: Path, *, claims: str = ""):
    """HTTPS with this installation's own certificate; ``claims`` is the code it says it has."""
    files = tls.ensure_self_signed(data_dir, ["127.0.0.1"])
    authority = tls.read_local_authority(data_dir).pem
    code = claims or server_identity.server_identity(data_dir).short_code
    received: list[bytes] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path == "/api/tls/ca.crt":
                self._answer(authority)
            else:
                self._answer(json.dumps({"identity_code": code}).encode())

        def do_POST(self):  # noqa: N802
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self._answer(b'{"device_id": "d", "refresh_token": "r", "access_token": "a"}')

        def log_message(self, *_args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(files.certfile, files.keyfile)
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"https://127.0.0.1:{httpd.server_port}", received
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture(autouse=True)
def _own_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def test_a_server_is_recognised_by_the_key_it_holds(tmp_path: Path) -> None:
    code = server_identity.server_identity(tmp_path / "iris").short_code
    with _server(tmp_path / "iris") as (base, received):
        config = iris_sync.setup(base, "one-time", code, "Notebook")
    assert received and Path(config.ca_file).is_file()


def test_a_machine_repeating_the_servers_code_gets_nothing(tmp_path: Path) -> None:
    """The code is public (/healthz): another machine can answer it with an authority of its own."""
    real = server_identity.server_identity(tmp_path / "iris").short_code
    asked: list[str] = []

    def confirm(code: str) -> bool:
        asked.append(code)
        return code == real

    with _server(tmp_path / "impostor", claims=real) as (base, received):
        with pytest.raises(iris_sync.SyncError, match="não confirmada"):
            iris_sync.login(base, "ana", "secret", "Notebook", confirm=confirm)
        with pytest.raises(iris_sync.SyncError, match="não confirmada"):
            iris_sync.setup(base, "one-time", real, "Notebook")
    assert received == []
    assert asked == [server_identity.server_identity(tmp_path / "impostor").short_code]


@pytest.mark.parametrize("damage", [b"", b"\x30", b"\x30\x03\x02\x01\x01", b"\x30\x84\xff\xff\xff\xff"])
def test_what_is_not_a_certificate_has_no_key(damage: bytes) -> None:
    with pytest.raises(ValueError):
        iris_sync.certificate_key(damage)
