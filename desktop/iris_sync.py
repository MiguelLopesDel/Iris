#!/usr/bin/env python3
"""iris-sync: keep folders of this computer backed up to an Iris server.

The desktop counterpart of the phone's backup. It signs in as a device, looks
through the chosen folders, and sends the photos and videos the server does
not have yet over the same resumable protocol the phone uses
(/api/sync/uploads/*): hash, reserve in batches, send in chunks, complete.
The server answers files it already holds at reservation, so nothing is sent
twice; a local record of what was sent spares re-hashing unchanged files.

Standard library only, so it runs without installing
anything (Python 3.11+), on Linux, macOS and Windows. While it runs, the
folders can also be chosen and watched from the Iris web page (Sistema →
Computadores): it checks in with the server every few seconds. Commands:

  iris-sync login https://iris.example     sign in (asks user and password)
  iris-sync add ~/Imagens                  choose a folder to keep in sync
  iris-sync remove ~/Imagens               stop syncing a folder
  iris-sync status [--json]                what it is doing, folders, last results
  iris-sync once                           one pass over the folders
  iris-sync run [--interval 300]           pass after pass, as a service does
  iris-sync pause [--for 1h30m]            stop sending, for a while or until resumed
  iris-sync resume                         go on sending
  iris-sync sync-now                       have the running `run` look at the folders now
  iris-sync install-service [--enable]     start `run` with the session
                                           (systemd --user; a logon task on Windows)
  iris-sync logout                         forget this device's session
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import getpass
import hashlib
import http.client
import io
import json
import os
import re
import signal
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".avif", ".bmp",
    ".tif", ".tiff", ".dng", ".svg", ".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".3gp",
    # Iris indexes audio too (speech, music search).
    ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".oga", ".opus", ".wma",
}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".3gp"}
RESERVE_BATCH = 16
# A file changed this recently may still be being written (a camera import,
# a download): it waits for the next pass.
SETTLE_SECONDS = 60
MAX_ATTEMPTS = 5
# Server states meaning the library has the file, now or from an earlier run.
ALREADY_THERE = {"duplicate", "ready", "pending_processing", "processing"}


# This program's version, the same as the Iris it ships with (tests check
# pyproject.toml), and the API protocol it speaks (core/instance/compat.py).
VERSION = "0.28.0"
PROTOCOL = 2
CLIENT_HEADER = "X-Iris-Client"
SERVER_HEADER = "X-Iris-Server"

WINDOWS = os.name == "nt"
# How often a running iris-sync checks in with the server (the web's folder
# choices, browsing and "sync now" reach it this fast).
CHECK_IN_SECONDS = 3
CHECK_IN_MAX_BACKOFF = 300
MAX_CONFLICT_RETRIES = 5

_CONFIG_LOCK = threading.RLock()
_STALE_CONNECTION_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.CannotSendRequest,
    http.client.BadStatusLine,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    ssl.SSLEOFError,
    ssl.SSLZeroReturnError,
)


def machine_id() -> str:
    """The same for every Iris program on this computer, so the web shows them as one.

    Derived from the system's own id (hashed: the raw one never leaves), else
    from one kept in the user's config.
    """
    raw = ""
    if WINDOWS:
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
                raw = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        except OSError:
            raw = ""
    else:
        for candidate in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            try:
                raw = Path(candidate).read_text(encoding="utf-8").strip()
                break
            except OSError:
                continue
    if not raw:
        kept = config_dir("iris") / "machine-id"
        try:
            raw = kept.read_text(encoding="utf-8").strip()
        except OSError:
            import secrets

            raw = secrets.token_hex(16)
            kept.parent.mkdir(parents=True, exist_ok=True)
            kept.write_text(raw, encoding="utf-8")
    return hashlib.sha256(f"iris:{raw}".encode()).hexdigest()[:32]


def utc_offset_minutes() -> int:
    """This computer's clock against UTC, for "only at night" on the server."""
    offset = dt.datetime.now().astimezone().utcoffset()
    return int(offset.total_seconds() // 60) if offset else 0


def config_dir(app: str = "iris-sync") -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or (
        os.environ.get("APPDATA") if WINDOWS else None
    ) or str(Path.home() / ".config")
    return Path(base) / app


def state_dir(app: str = "iris-sync") -> Path:
    base = os.environ.get("XDG_STATE_HOME") or (
        os.environ.get("LOCALAPPDATA") if WINDOWS else None
    ) or str(Path.home() / ".local" / "state")
    return Path(base) / app


def _write_private(path: Path, data: dict) -> None:
    """Write JSON atomically and readable by this user only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        for attempt in range(10):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                # Windows refuses while another program has the file open to read it.
                if not WINDOWS or attempt == 9:
                    raise
                time.sleep(0.05)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def _one_process(path: Path, timeout: float = 130.0):
    """Hold ``path`` so that only one process at a time runs the block.

    The system lets it go if the process dies. Past ``timeout`` (longer than a
    request to the server may take), or where files cannot be locked, the block
    runs anyway.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        yield
        return
    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(fd) and time.monotonic() < deadline:
            time.sleep(0.05)
        yield
    finally:
        os.close(fd)  # also unlocks it


def _try_lock(fd: int) -> bool:
    try:
        if WINDOWS:
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


# ── Configuration (server, device session, folders) ─────────────────────────


@dataclass
class Config:
    # The AI worker (iris_ai_worker.py) keeps its own device session apart.
    APP = "iris-sync"

    server: str = ""
    device_id: str = ""
    refresh_token: str = ""
    folders: list[str] = field(default_factory=list)
    # The server's own certificate authority, when it is not a public one
    # (an Iris local authority, say): trusted after its identity code was confirmed.
    ca_file: str = ""

    @classmethod
    def load(cls) -> Config:
        path = config_dir(cls.APP) / "config.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        return cls(
            server=data.get("server", ""),
            device_id=data.get("device_id", ""),
            refresh_token=data.get("refresh_token", ""),
            folders=list(data.get("folders", [])),
            ca_file=data.get("ca_file", ""),
        )

    def save(self) -> None:
        """Write atomically and readable by this user only: it holds a token."""
        with _CONFIG_LOCK:
            _write_private(config_dir(self.APP) / "config.json", self.__dict__)

    @classmethod
    @contextlib.contextmanager
    def changing(cls):
        """The saved configuration, to change and save with no other change in between.

        The service and the commands (`add`, `remove`) are separate processes
        writing the same file: each reads it again, changes its own part and
        saves, or it would put back what it had read before the other's change.
        """
        with _CONFIG_LOCK, _one_process(config_dir(cls.APP) / "config.lock", timeout=10):
            config = cls.load()
            yield config
            config.save()


# ── HTTP client with device tokens ──────────────────────────────────────────


class SyncError(Exception):
    """A failure that stops the pass (server unreachable, session revoked)."""


class TooOld(SyncError):
    """The server no longer serves this version (HTTP 426): it says what to update."""


def server_protocol(header: str | None) -> int:
    """The protocol in an ``X-Iris-Server`` header; 1 for a server from before it existed."""
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == "protocol" and value.isdigit():
            return int(value)
    return 1


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


class _Response:
    """A response on a kept-alive connection; leaving it frees the connection."""

    def __init__(self, response: http.client.HTTPResponse, release):
        self._response = response
        self._release = release
        self.status = response.status

    def read(self, *args) -> bytes:
        try:
            return self._response.read(*args)
        except http.client.HTTPException as exc:  # a body cut short, say: a network error
            raise ConnectionError(str(exc)) from exc

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *_):
        try:
            # The rest of the body must be read before the connection serves another request.
            reusable = exc_type is None and not self._response.read() and not self._response.will_close
        except (OSError, http.client.HTTPException):
            reusable = False
        self._release(reusable)
        return False


class Client:
    def __init__(self, config: Config, *, sleep=time.sleep, kind: str = "", version: str = ""):
        self.config = config
        # Said on every request, so the server can refuse a version it no
        # longer serves with a plain message instead of failing oddly.
        kind = kind or ("ai-worker" if config.APP == "iris-ai-worker" else "iris-sync")
        self.client_header = f"{kind}/{version or VERSION}; protocol={PROTOCOL}"
        # The server's protocol, from its last answer (X-Iris-Server).
        self.server_protocol = 0
        self.access_token = ""
        self.sleep = sleep
        # The AI worker talks to the server from several threads; the refresh
        # token rotates, so only one of them may trade it at a time.
        self._refresh_lock = threading.Lock()
        # What the config file held when this client last read or wrote it.
        self._saved_token = config.refresh_token
        # One kept-alive connection per thread. A new connection for every
        # request meant a DNS lookup (A and AAAA) and a TLS handshake each time:
        # the AI worker's thousands an hour made the network's resolver rate-limit
        # this computer, and then every name failed to resolve for half a minute.
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: set[http.client.HTTPConnection] = set()
        self._tls: ssl.SSLContext | None = None

    def _connection(self) -> tuple[http.client.HTTPConnection, bool]:
        """This thread's connection and whether it served a request before."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn, True
        url = urllib.parse.urlsplit(self.config.server)
        if url.scheme == "https":
            if self._tls is None:
                self._tls = tls_context(self.config.ca_file)
            conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=120, context=self._tls)
        else:
            conn = http.client.HTTPConnection(url.hostname, url.port, timeout=120)
        self._local.conn = conn
        self._local.last_used = 0.0
        with self._conns_lock:
            self._conns.add(conn)
        return conn, False

    def _drop_connection(self) -> None:
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        self._local.last_used = 0.0
        if conn is not None:
            with self._conns_lock:
                self._conns.discard(conn)
            conn.close()

    def close_thread_connection(self) -> None:
        """Close the kept-alive socket owned by the current thread, if any."""
        self._drop_connection()

    def close(self) -> None:
        """Close every kept-alive socket opened by this client across all threads."""
        self._drop_connection()
        with self._conns_lock:
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_) -> bool:
        self.close()
        return False

    @staticmethod
    def _retry_after(headers, default: float) -> float:
        raw = headers.get("Retry-After") if headers else None
        if raw:
            try:
                return max(1.0, min(60.0, float(raw)))
            except ValueError:
                pass
        return default

    def _open(self, method: str, path: str, body: bytes | None, headers: dict[str, str],
              *, retry_stale: bool = True):
        """Send one request; a status of 400 or more raises urllib's HTTPError, as urlopen did."""
        target = urllib.parse.urlsplit(self.config.server).path.rstrip("/") + path
        while True:
            conn, reused = self._connection()
            try:
                conn.request(method, target, body=body, headers={**headers, CLIENT_HEADER: self.client_header})
                response = conn.getresponse()
                self._local.last_used = time.monotonic()
                self.server_protocol = server_protocol(response.getheader(SERVER_HEADER))
                break
            except (OSError, http.client.HTTPException) as exc:
                self._drop_connection()
                # The server closes a connection left idle; the request never reached
                # it, so it goes again on a new one (unless the request is non-idempotent).
                if reused and retry_stale and isinstance(exc, _STALE_CONNECTION_ERRORS):
                    continue
                if isinstance(exc, OSError):
                    raise
                raise ConnectionError(str(exc)) from exc

        def release(reusable: bool) -> None:
            if not reusable:
                self._drop_connection()

        if response.status >= 400:
            try:
                content = response.read()
                reusable = not response.will_close
            except (OSError, http.client.HTTPException):
                content, reusable = b"", False
            release(reusable)
            if response.status == 426:
                try:
                    detail = json.loads(content).get("detail", "")
                except ValueError:
                    detail = ""
                raise TooOld(detail or "Esta versão do Iris Sync é antiga demais para o servidor: atualize-a.")
            raise urllib.error.HTTPError(
                self.config.server.rstrip("/") + path, response.status, response.reason,
                response.headers, io.BytesIO(content),
            )
        return _Response(response, release)

    def _renew(self, stale: str) -> None:
        """Refresh unless another thread already replaced the ``stale`` access token."""
        with self._refresh_lock:
            if self.access_token and self.access_token != stale:
                return
            self.refresh()

    def refresh(self) -> None:
        """Trade the refresh token for a new access token; it rotates, so save it.

        `status` or `once` may run beside the service with the same session. The
        token is read, traded and saved by one process at a time: presenting one
        that another process already traded would sign this computer out.
        """
        with _one_process(config_dir(self.config.APP) / "refresh.lock"):
            saved = type(self.config).load()
            if saved.device_id == self.config.device_id and saved.refresh_token not in ("", self._saved_token):
                self.config.refresh_token = saved.refresh_token
            self._trade_refresh_token()

    def _trade_refresh_token(self) -> None:
        # A rotating refresh token must not be re-sent silently if a server drops
        # a connection mid-flight: drop any idle socket before sending and disable
        # automatic stale-socket retries for this call.
        if getattr(self._local, "conn", None) is not None and (
            time.monotonic() - getattr(self._local, "last_used", 0.0) > 2.0
        ):
            self._drop_connection()
        body = urllib.parse.urlencode(
            {"refresh_token": self.config.refresh_token, "device_id": self.config.device_id}
        ).encode()
        try:
            with self._open("POST", "/api/auth/devices/refresh", body,
                            {"Content-Type": "application/x-www-form-urlencoded"},
                            retry_stale=False) as response:
                tokens = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise SyncError(
                    "A sessão deste computador foi encerrada no servidor. Entre de novo com "
                    "`iris-sync login`."
                ) from exc
            raise SyncError(f"O servidor recusou renovar a sessão: HTTP {exc.code}") from exc
        except OSError as exc:
            raise SyncError(f"Servidor inacessível: {exc}") from exc
        with type(self.config).changing() as saved:
            self.config.refresh_token = tokens["refresh_token"]
            if saved.device_id == self.config.device_id:
                saved.refresh_token = self.config.refresh_token
            elif not saved.server:  # never saved
                saved.__dict__.update(self.config.__dict__)
            # Otherwise this computer signed out or in again meanwhile: that stands.
            self._saved_token = self.config.refresh_token
        self.access_token = tokens["access_token"]

    def end_session(self) -> None:
        """Tell the server this computer signed out, so that its session ends there too."""
        body = urllib.parse.urlencode(
            {"refresh_token": self.config.refresh_token, "device_id": self.config.device_id}
        ).encode()
        with self._open("POST", "/api/auth/devices/logout", body,
                        {"Content-Type": "application/x-www-form-urlencoded"},
                        retry_stale=False) as response:
            response.read()

    def request(self, method: str, path: str, *, json_body=None, data: bytes | None = None,
                content_type: str = "") -> tuple[int, dict]:
        """One API call: refreshes an expired token once, retries a busy server."""
        if json_body is not None:
            data, content_type = json.dumps(json_body).encode(), "application/json"
        refreshed = False
        stale = ""
        attempt = 1
        while True:
            if not self.access_token or self.access_token == stale:
                self._renew(stale)
                refreshed = True
            token = self.access_token
            headers = {"Authorization": f"Bearer {token}"}
            if content_type:
                headers["Content-Type"] = content_type
            try:
                with self._open(method, path, data, headers) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and not refreshed:
                    stale = token
                    continue
                if exc.code == 429 and attempt < MAX_ATTEMPTS:
                    self.sleep(self._retry_after(exc.headers, min(60, 2 ** attempt)))
                    attempt += 1
                    continue
                if exc.code >= 500 and exc.code != 507 and attempt < MAX_ATTEMPTS:
                    self.sleep(min(60, 2 ** attempt))
                    attempt += 1
                    continue
                try:
                    detail = json.load(exc).get("detail", "")
                except (ValueError, AttributeError):
                    detail = ""
                return exc.code, {"detail": detail or f"HTTP {exc.code}"}
            except OSError as exc:
                if attempt < MAX_ATTEMPTS:
                    self.sleep(min(60, 2 ** attempt))
                    attempt += 1
                    continue
                raise SyncError(f"Servidor inacessível: {exc}") from exc

    def download(self, path: str, target: Path) -> None:
        """Save a file the API serves (bytes, not JSON) to ``target``."""
        refreshed = False
        stale = ""
        attempt = 1
        while True:
            if not self.access_token or self.access_token == stale:
                self._renew(stale)
                refreshed = True
            token = self.access_token
            try:
                with self._open("GET", path, None, {"Authorization": f"Bearer {token}"}) as response:
                    with target.open("wb") as handle:
                        while block := response.read(1 << 20):
                            handle.write(block)
                return
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and not refreshed:
                    stale = token
                    continue
                if exc.code == 429 and attempt < MAX_ATTEMPTS:
                    self.sleep(self._retry_after(exc.headers, min(60, 2 ** attempt)))
                    attempt += 1
                    continue
                if exc.code >= 500 and attempt < MAX_ATTEMPTS:
                    self.sleep(min(60, 2 ** attempt))
                    attempt += 1
                    continue
                raise RuntimeError(f"Download recusado: HTTP {exc.code}") from exc
            except OSError as exc:
                if attempt < MAX_ATTEMPTS:
                    self.sleep(min(60, 2 ** attempt))
                    attempt += 1
                    continue
                raise SyncError(f"Servidor inacessível: {exc}") from exc


def tls_context(ca_file: str = "") -> ssl.SSLContext:
    return ssl.create_default_context(cafile=ca_file or None)


def _der_fields(data: bytes) -> list[tuple[int, bytes, bytes]]:
    """The elements of a DER sequence's contents: (tag, whole element, its contents)."""
    fields = []
    at = 0
    while at < len(data):
        size, start = data[at + 1], at + 2
        if size & 0x80:
            octets = size & 0x7F
            size, start = int.from_bytes(data[start:start + octets], "big"), start + octets
        end = start + size
        if end > len(data):
            raise ValueError("truncated DER")
        fields.append((data[at], data[at:end], data[start:end]))
        at = end
    return fields


def certificate_key(der: bytes) -> bytes:
    """The public key of a certificate (SubjectPublicKeyInfo), read without anything installed."""
    try:
        signed = _der_fields(_der_fields(_der_fields(der)[0][2])[0][2])
        # version [0] (absent in v1), serial, algorithm, issuer, validity, subject, key
        return signed[6 if signed[0][0] == 0xA0 else 5][1]
    except IndexError as exc:
        raise ValueError("not a certificate") from exc


def identity_code(key: bytes) -> str:
    """The code Iris shows for its key (core/accounts/server_identity.short_code)."""
    head = hashlib.sha256(key).hexdigest()[:12].upper()
    return "-".join(head[i:i + 4] for i in range(0, 12, 4))


def _offered_authority(base: str) -> tuple[str, bytes]:
    """The identity code of the key this server proved to hold, and the authority it offers.

    Nothing is verified against an authority yet, so what the server says of
    itself proves nothing: anyone on the way can repeat the real one's code.
    The key is another matter -- the TLS handshake proves the server holds it,
    and Iris's own certificate is for its identity key. The authority is read
    over that same connection, so it comes from the holder of the key.
    """
    address = urllib.parse.urlsplit(base)
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    connection = http.client.HTTPSConnection(address.hostname or "", address.port, timeout=30, context=context)
    try:
        connection.connect()
        code = identity_code(certificate_key(connection.sock.getpeercert(binary_form=True) or b""))
        connection.request("GET", address.path + "/api/tls/ca.crt")
        response = connection.getresponse()
        pem = response.read()
        if response.status != 200:
            raise ValueError(f"HTTP {response.status}")
        return code, pem
    finally:
        connection.close()


def trust_server(server: str, store_dir: Path, confirm) -> str:
    """Make sure the server's certificate is trusted; returns a CA file or "".

    A server with a certificate from a public authority needs nothing. One with
    its own authority (an Iris local CA) offers it at /api/tls/ca.crt; it is
    trusted only after the person confirms that the identity code of the key
    the server holds is the one Iris shows on its pages, as a phone does when
    pairing. No password is sent before that.
    """
    base = server.rstrip("/")
    try:
        with urllib.request.urlopen(base + "/healthz", timeout=30, context=tls_context()):
            pass
        return ""
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise SyncError(f"Servidor inacessível: {exc.reason}") from exc
    try:
        identity, pem = _offered_authority(base)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise SyncError(f"O servidor não ofereceu um certificado de autoridade: {exc}") from exc
    if not confirm(identity):
        raise SyncError("Identidade do servidor não confirmada; nada foi enviado.")
    store_dir.mkdir(parents=True, exist_ok=True)
    ca_file = store_dir / "server-ca.pem"
    ca_file.write_bytes(pem)
    try:
        with urllib.request.urlopen(base + "/healthz", timeout=30, context=tls_context(str(ca_file))):
            pass
    except urllib.error.URLError as exc:
        ca_file.unlink(missing_ok=True)
        raise SyncError(f"Mesmo com a autoridade do servidor, o certificado não confere: {exc.reason}") from exc
    return str(ca_file)


def login(server: str, username: str, password: str, device_name: str,
          config_class: type[Config] = Config, confirm=lambda _code: False,
          platform: str = "desktop") -> Config:
    return _sign_in(server, "/api/auth/devices/login", {
        "username": username, "password": password,
        "device_name": device_name, "platform": platform,
    }, config_class, confirm)


def setup(server: str, code: str, identity: str, device_name: str) -> Config:
    """Sign in with the one-time code an installer carries (no password typed here).

    The server is recognised by its identity code, also from the installer, so
    a server with its own certificate authority is trusted without a question.
    """
    return _sign_in(server, "/api/auth/devices/claim-desktop", {
        "code": code, "device_name": device_name,
    }, Config, lambda shown: bool(identity) and shown == identity)


def _sign_in(server: str, route: str, fields: dict, config_class: type[Config], confirm) -> Config:
    ca_file = trust_server(server, config_dir(config_class.APP), confirm) if server.startswith("https") else ""
    body = urllib.parse.urlencode(fields).encode()
    kind = "ai-worker" if config_class.APP == "iris-ai-worker" else "iris-sync"
    request = urllib.request.Request(
        server.rstrip("/") + route, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 CLIENT_HEADER: f"{kind}/{VERSION}; protocol={PROTOCOL}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30, context=tls_context(ca_file)) as response:
            tokens = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            detail = json.load(exc).get("detail", "")
        except ValueError:
            detail = ""
        if exc.code == 426:
            raise TooOld(detail or "Esta versão é antiga demais para o servidor: atualize-a.") from exc
        raise SyncError(detail or f"Login recusado: HTTP {exc.code}") from exc
    except OSError as exc:
        raise SyncError(f"Servidor inacessível: {exc}") from exc
    config = config_class.load()
    config.server = server.rstrip("/")
    config.device_id = tokens["device_id"]
    config.refresh_token = tokens["refresh_token"]
    config.ca_file = ca_file
    config.save()
    return config


# ── Controlled from this computer: pause, "sync now" and a live status ──────

# How often a running program looks at what the person asked here.
LOCAL_POLL = 1.0
# The live status is rewritten when it changes (at most this often; on a real
# disk, less) and at least every LIVE_EVERY; older than LIVE_FRESH, the program
# that wrote it is gone.
LIVE_GAP, LIVE_GAP_ON_DISK = 1.0, 5.0
LIVE_EVERY = 10.0
LIVE_FRESH = 30.0
# A pause "until" past this (the year 2920) is a damaged file, not a wish.
_FAR_FUTURE = 3e10

PROGRAMS = {"iris-sync": "Iris Sync", "iris-ai-worker": "IA neste computador"}


class Paused(Exception):
    """The person paused in the middle of a pass: it stops here, and nothing failed."""


def _process_alive(pid) -> bool:
    """Whether the process exists. On Windows only the status's age tells: os.kill(pid, 0)
    there is not a question, it interrupts the process."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if WINDOWS:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        pass  # someone else's process: it exists
    return True


def _is_number(value) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


class LocalControl:
    """What the person asks of a program on this computer, and what it is doing.

    Two small files, so the commands and the window need neither the server nor
    the program running. ``control.json`` (state directory, survives a reboot)
    holds the wishes; only the person's side writes it. ``status.json`` is the
    running program's, in the runtime directory (memory) when there is one.
    """

    def __init__(self, app: str, *, clock: Callable[[], float] = time.time):
        self.app = app
        self._clock = clock
        self._wishes: dict = {}
        self._stopping = threading.Event()
        self._writer: threading.Thread | None = None

    # -- the person's wishes ---------------------------------------------------

    @property
    def wishes_path(self) -> Path:
        return state_dir(self.app) / "control.json"

    def wishes(self) -> dict:
        try:
            data = json.loads(self.wishes_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            data = {}
        except OSError:
            # Windows, while it is being replaced: what was read last still holds.
            return self._wishes
        self._wishes = data if isinstance(data, dict) else {}
        return self._wishes

    def _wish(self, **changes) -> None:
        try:
            _write_private(self.wishes_path, {**self.wishes(), **changes})
        except OSError as exc:
            raise SyncError(f"Não foi possível guardar o pedido em {self.wishes_path}: {exc}") from exc

    def pause(self, seconds: float | None = None) -> None:
        """Pause for ``seconds``, or until :meth:`resume`."""
        self._wish(paused=True, until=None if seconds is None else self._clock() + seconds)

    def resume(self) -> None:
        self._wish(paused=False, until=None)

    def request_sync(self) -> None:
        self._wish(sync_now=self._clock())

    def pause_state(self) -> tuple[bool, float | None]:
        """(paused now, until when; None: until resumed)."""
        wishes = self.wishes()
        until = wishes.get("until")
        if wishes.get("paused") is not True:
            return False, None
        if until is None:
            return True, None
        if _is_number(until) and self._clock() < until < _FAR_FUTURE:
            return True, float(until)
        return False, None

    def paused(self) -> bool:
        return self.pause_state()[0]

    def sync_requested(self):
        """Changes each time "sync now" is asked for; the program remembers the last one it served."""
        return self.wishes().get("sync_now")

    # -- what the program is doing ---------------------------------------------

    @property
    def live_path(self) -> Path:
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if runtime and Path(runtime).is_dir():
            return Path(runtime) / self.app / "status.json"
        return state_dir(self.app) / "status.json"

    def start(self, snapshot: Callable[[], dict]) -> None:
        """Keep the live status written from ``snapshot()`` until :meth:`stop`."""
        self._stopping.clear()
        self._writer = threading.Thread(target=self._keep_written, args=(snapshot,),
                                        name="iris-local-status", daemon=True)
        self._writer.start()

    def _keep_written(self, snapshot: Callable[[], dict]) -> None:
        path = self.live_path
        gap = LIVE_GAP_ON_DISK if path.parent == state_dir(self.app) else LIVE_GAP
        last, written = None, float("-inf")
        while True:
            data, since = snapshot(), time.monotonic() - written
            if since >= LIVE_EVERY or (data != last and since >= gap):
                with contextlib.suppress(OSError):  # the next round tries again
                    _write_private(path, {**data, "pid": os.getpid(), "time": self._clock()})
                    last, written = data, time.monotonic()
            if self._stopping.wait(LOCAL_POLL):
                return

    def stop(self) -> None:
        """The program ends: no status left behind saying it runs."""
        self._stopping.set()
        if self._writer is not None:
            self._writer.join(timeout=5)
            self._writer = None
        with contextlib.suppress(OSError):
            self.live_path.unlink(missing_ok=True)

    def status(self) -> dict:
        """What `status --json` says of any of the programs; never fails, never asks the server."""
        try:
            data = json.loads(self.live_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        pid, at = data.pop("pid", None), data.pop("time", None)
        at = at if _is_number(at) else None
        running = at is not None and abs(self._clock() - at) <= LIVE_FRESH and _process_alive(pid)
        paused, until = self.pause_state()
        return {
            "program": self.app,
            "running": running,
            "pid": pid if running else None,
            "updated_at": at,
            "paused": paused,
            "paused_until": until,
            "state": str(data.get("state") or "idle") if running else "stopped",
            "error": str(data.get("error") or ""),
            # The program's own counters, as it reports them to the Iris page.
            "live": data if running else {},
        }


def paused_fields(until: float | None) -> dict:
    """How a pause made here is told to the Iris page, next to the program's other fields.

    ``paused`` is the word an older page already shows as "paused by you".
    """
    return {"state": "paused", "paused": "computer", "paused_here": True, "paused_until": int(until or 0)}


NOT_PAUSED = {"paused": "", "paused_here": False, "paused_until": 0}


def until_text(until: float | None) -> str:
    if until is None:
        return "até você retomar"
    at = dt.datetime.fromtimestamp(until)
    return at.strftime("até %H:%M" if at.date() == dt.date.today() else "até %d/%m às %H:%M")


def duration(text: str) -> int:
    """Seconds in "30m", "1h" or "2h30m"."""
    match = re.fullmatch(r"(?:(\d{1,4})h)?(?:(\d{1,5})m)?", text.strip().lower())
    seconds = int(match[1] or 0) * 3600 + int(match[2] or 0) * 60 if match else 0
    if not seconds:
        raise argparse.ArgumentTypeError(f"duração inválida: {text!r} (use 30m, 1h ou 2h30m)")
    return seconds


def cmd_pause(args) -> None:
    local = LocalControl(args.app)
    local.pause(args.seconds)
    print(f"{PROGRAMS[args.app]}: em pausa {until_text(local.pause_state()[1])}.")
    if not local.status()["running"]:
        print("Não está rodando agora; a pausa fica guardada e vale quando ele iniciar.")


def cmd_resume(args) -> None:
    local = LocalControl(args.app)
    was = local.paused()
    local.resume()
    print(f"{PROGRAMS[args.app]}: {'retomado' if was else 'não estava em pausa neste computador'}.")
    if not local.status()["running"]:
        print("Não está rodando agora: volta a trabalhar quando ele iniciar.")


def add_local_commands(commands, app: str, pausing: str) -> None:
    """The `pause` and `resume` commands, the same in every program."""
    note = ("Vale mesmo sem o servidor e depois de reiniciar o computador. É independente da pausa"
            " feita na página do Iris: retomar uma não retoma a outra.")
    p = commands.add_parser("pause", help="pausar neste computador", description=f"{pausing} {note}")
    p.add_argument("--for", dest="seconds", type=duration, metavar="DURAÇÃO",
                   help="retoma sozinho depois de 30m, 1h, 2h30m… (sem isto: até `resume`)")
    p.set_defaults(func=cmd_pause, app=app)
    p = commands.add_parser("resume", help="retomar depois de `pause`", description=note)
    p.set_defaults(func=cmd_resume, app=app)


def print_local_status(status: dict, doing: str) -> None:
    """The first lines of `status`; ``doing`` describes a running program's work."""
    running = f"rodando (processo {status['pid']})" if status["running"] else "não está rodando"
    print(f"{PROGRAMS[status['program']]}: {running}")
    if status["paused"]:
        finishing = "" if status["state"] in ("paused", "stopped") else " (terminando o que estava fazendo)"
        print(f"Em pausa {until_text(status['paused_until'])}{finishing}")
    elif status["running"]:
        print(f"Agora: {doing}")
    if status["error"]:
        print(f"Último erro: {status['error']}")


# ── Local record of what was sent ───────────────────────────────────────────


class State:
    """path → (size, mtime) last sent or found on the server, and failures."""

    def __init__(self, path: Path | None = None):
        path = path or state_dir() / "state.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS files (
                   path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
                   sha256 TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL,
                   error TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"""
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS passes (finished_at TEXT, summary TEXT)"
        )
        # Why a file failed, in a word the web turns into plain language (FAILURE_CODES).
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(files)")}
        if "code" not in columns:
            self.db.execute("ALTER TABLE files ADD COLUMN code TEXT NOT NULL DEFAULT ''")
            self.db.commit()

    def is_done(self, path: str, size: int, mtime_ns: int) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM files WHERE path = ? AND size = ? AND mtime_ns = ? AND outcome = 'done'",
            (_path_key(path), size, mtime_ns),
        ).fetchone()
        return row is not None

    def record(self, path: str, size: int, mtime_ns: int, sha256: str, outcome: str,
               error: str = "", code: str = "") -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO files (path, size, mtime_ns, sha256, outcome, error, updated_at, code)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (_path_key(path), size, mtime_ns, sha256, outcome, error, _now(), code),
        )
        self.db.commit()

    def record_pass(self, summary: str) -> None:
        self.db.execute("INSERT INTO passes VALUES (?, ?)", (_now(), summary))
        self.db.execute(
            "DELETE FROM passes WHERE rowid NOT IN (SELECT rowid FROM passes ORDER BY rowid DESC LIMIT 20)"
        )
        self.db.commit()

    def last_pass(self) -> tuple[str, str] | None:
        return self.db.execute(
            "SELECT finished_at, summary FROM passes ORDER BY rowid DESC LIMIT 1"
        ).fetchone()

    def failures(self, limit: int = 50) -> list[tuple[str, str, str]]:
        """(path, error, code) of the files that failed, the latest first."""
        return self.db.execute(
            "SELECT path, error, code FROM files WHERE outcome = 'failed'"
            " ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def readable(name: str | Path) -> str:
    """``name`` as text that can be shown and sent.

    Linux file names are bytes: one from an old disk or a zip may not be UTF-8,
    and Python then holds it with characters nothing can encode. Those are
    nearly always names written in the Western Windows encoding, read as such.
    """
    text = str(name)
    try:
        text.encode()
    except UnicodeEncodeError:
        return os.fsencode(text).decode("cp1252", "replace")
    return text


def _path_key(path: str | Path) -> str:
    """``path`` as storable text, a different one for each path (see :func:`readable`)."""
    text = str(path)
    try:
        text.encode()
    except UnicodeEncodeError:
        return text.encode("utf-8", "backslashreplace").decode()
    return text


# ── One pass ────────────────────────────────────────────────────────────────


@dataclass
class Candidate:
    path: Path
    root: Path
    size: int
    mtime_ns: int
    sha256: str = ""
    client_id: str = ""
    retried: bool = False
    folder: str = ""  # the chosen folder it was found in, as configured


@dataclass
class Summary:
    sent: int = 0
    already: int = 0
    failed: int = 0
    waiting: int = 0

    def text(self) -> str:
        parts = [f"{self.sent} enviados", f"{self.already} já estavam no Iris"]
        if self.failed:
            parts.append(f"{self.failed} com falha")
        if self.waiting:
            parts.append(f"{self.waiting} ainda sendo gravados (ficam para a próxima)")
        return ", ".join(parts)


@dataclass
class FolderStats:
    """How one chosen folder stands, for the web: every media file in it is in
    Iris, waiting (new, changed, still being written, or about to be retried)
    or failed on its last try."""

    path: str
    files: int = 0
    in_iris: int = 0
    pending: int = 0
    failed: int = 0
    missing: bool = False

    def as_dict(self) -> dict:
        return {"path": self.path, "files": self.files, "in_iris": self.in_iris,
                "pending": self.pending, "failed": self.failed, "missing": self.missing}


# Why a file did not go, as the web explains it (static/desktop_folders.js):
# no_space (the account's quota), damaged (Iris could not take the file in),
# permission and unreadable (this computer would not let it be read),
# network (the transfer broke; tried again next pass), rejected and server
# (the server refused it; the error says why).
FAILURE_CODES = ("no_space", "damaged", "permission", "unreadable", "network", "rejected", "server")


def _read_failure(exc: OSError) -> str:
    return "permission" if isinstance(exc, PermissionError) else "unreadable"


def _answer_failure(code: int) -> str:
    return {413: "no_space", 400: "rejected"}.get(code, "server")


def scan(folders: list[str], state: State, now: float | None = None,
         stats: dict[str, FolderStats] | None = None,
         check: Callable[[], None] = lambda: None) -> tuple[list[Candidate], int]:
    """New or changed media under the folders; and how many are still settling.

    ``stats``, when given, gets each folder's counts as the pass starts.
    ``check`` runs at each directory and stops the scan by raising.
    """
    now = time.time() if now is None else now
    found: list[Candidate] = []
    settling = 0
    for folder in folders:
        root = Path(folder)
        counts = stats.setdefault(folder, FolderStats(folder)) if stats is not None else None
        for directory, dirnames, filenames in os.walk(root):
            check()
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                path = Path(directory) / name
                if name.startswith(".") or path.suffix.lower() not in MEDIA_EXTENSIONS:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if counts is not None:
                    counts.files += 1
                if state.is_done(str(path), stat.st_size, stat.st_mtime_ns):
                    if counts is not None:
                        counts.in_iris += 1
                    continue
                if counts is not None:
                    counts.pending += 1
                # A date ahead of the clock (a camera set wrong) is not a file being written.
                if abs(now - stat.st_mtime) < SETTLE_SECONDS:
                    settling += 1
                    continue
                found.append(Candidate(path, root, stat.st_size, stat.st_mtime_ns, folder=folder))
    return found, settling


def sha256_of(path: Path, check: Callable[[], None] = lambda: None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            check()
            digest.update(block)
    return digest.hexdigest()


def _fnv1a(text: str) -> str:
    value = 0x811C9DC5
    for byte in text.encode():
        value = ((value ^ byte) * 0x01000193) & 0xFFFFFFFF
    return f"{value:08x}"


def _reservation(candidate: Candidate) -> dict:
    folder = candidate.path.parent
    relative = readable(folder.relative_to(candidate.root.parent).as_posix())
    kind = "video" if candidate.path.suffix.lower() in VIDEO_EXTENSIONS else "image"
    return {
        "client_upload_id": candidate.client_id,
        "filename": readable(candidate.path.name),
        "size": candidate.size,
        "sha256": candidate.sha256,
        "captured_at": dt.datetime.fromtimestamp(
            candidate.mtime_ns / 1e9, dt.UTC
        ).isoformat(timespec="seconds"),
        "source": {
            "id": f"pc:{socket.gethostname()}:{readable(folder)}"[:512],
            "name": readable(folder.name),
            "relative_path": relative,
            "media_kind": kind,
        },
    }


def send(client: Client, candidate: Candidate, upload_id: str, offset: int, chunk_size: int,
         check: Callable[[], None] = lambda: None) -> str:
    """Send the rest of a reserved file and complete it; returns the final state.

    ``check`` runs before each chunk and stops the transfer by raising; the
    server keeps what arrived, and the next pass goes on from there.
    """
    conflicts = 0
    with candidate.path.open("rb") as handle:
        while offset < candidate.size:
            check()
            handle.seek(offset)
            chunk = handle.read(max(1, chunk_size))
            if not chunk:
                raise RuntimeError("Arquivo mudou durante o envio (truncado no disco)")
            status, body = client.request(
                "PUT", f"/api/sync/uploads/{upload_id}?offset={offset}",
                data=chunk, content_type="application/octet-stream",
            )
            if status == 200:
                conflicts = 0
                new_offset = int(body.get("offset", offset + len(chunk)))
                if new_offset <= offset:
                    raise RuntimeError(f"Servidor não avançou o envio (offset {new_offset})")
                offset = new_offset
                continue
            if status != 409:
                raise RuntimeError(body.get("detail") or f"HTTP {status}")
            conflicts += 1
            if conflicts > MAX_CONFLICT_RETRIES:
                raise RuntimeError("Conflito repetido de offset durante o envio")
            # Offset mismatch (a retried chunk had landed): ask where it stands.
            status, body = client.request("GET", f"/api/sync/uploads/{upload_id}")
            if status != 200:
                raise RuntimeError(body.get("detail") or f"HTTP {status}")
            if body.get("state") == "finalizing":
                break
            if body.get("state") != "uploading":
                if body.get("state") in ALREADY_THERE:
                    return body["state"]
                raise RuntimeError(f"Estado inesperado do servidor: {body.get('state')}")
            offset = int(body.get("offset", 0))
            client.sleep(min(5, conflicts))
    status, body = client.request("POST", f"/api/sync/uploads/{upload_id}/complete")
    if status != 200 or body.get("state") not in ALREADY_THERE:
        raise RuntimeError(body.get("detail") or f"Estado inesperado do servidor: {body.get('state')}")
    return body["state"]


def sync_once(client: Client, config: Config, state: State, *, log=print, progress=None,
              report_status=None, paused: Callable[[], bool] = lambda: False) -> Summary:
    """One pass. ``progress(done, total, current_path)`` follows it, for the web.

    ``report_status(fields)``, when given, receives what the web's folder view
    shows as it changes: ``folders`` (each folder's FolderStats), the folder
    being sent (``current_folder``) and ``eta_seconds``.

    Once ``paused()`` says so the pass stops with :class:`Paused`, between
    files or between chunks of a large one. Files not reached are neither sent
    nor failed, and the pass is not recorded: the next one finds them again.
    """
    def check() -> None:
        if paused():
            raise Paused

    summary = Summary()
    folders = [f for f in config.folders if Path(f).is_dir()]
    for missing in set(config.folders) - set(folders):
        log(f"Pasta não encontrada (fica para a próxima): {missing}")
    stats = {folder: FolderStats(folder, missing=folder not in folders) for folder in config.folders}
    candidates, summary.waiting = scan(folders, state, stats=stats, check=check)
    if candidates:
        log(f"{len(candidates)} arquivo(s) novo(s) ou alterado(s) para conferir")
    total = len(candidates)
    # The time left follows what was really sent, not files already there.
    remaining_bytes = sum(c.size for c in candidates)
    sent_bytes, sending_seconds = 0, 0.0
    current_folder = ""

    def eta() -> int | None:
        if sent_bytes <= 0 or sending_seconds <= 0 or remaining_bytes <= 0:
            return None
        return int(remaining_bytes / (sent_bytes / sending_seconds))

    def report(current: Path | None = None) -> None:
        if progress is not None:
            progress(summary.sent + summary.already + summary.failed, total, readable(current or ""))
        if report_status is not None:
            report_status({
                "folders": [stats[f].as_dict() for f in config.folders],
                "current_folder": current_folder if current else "",
                "eta_seconds": eta(),
            })

    report()

    def settle(candidate: Candidate) -> FolderStats | None:
        nonlocal remaining_bytes
        remaining_bytes -= candidate.size
        counts = stats.get(candidate.folder)
        if counts is not None:
            counts.pending -= 1
        return counts

    def fail(candidate: Candidate, error: str, code: str) -> None:
        summary.failed += 1
        counts = settle(candidate)
        if counts is not None:
            counts.failed += 1
        state.record(str(candidate.path), candidate.size, candidate.mtime_ns,
                     candidate.sha256, "failed", error, code)
        log(f"Falha: {readable(candidate.path)}: {error}")
        report()

    def done(candidate: Candidate, sent: bool) -> None:
        if sent:
            summary.sent += 1
        else:
            summary.already += 1
        counts = settle(candidate)
        if counts is not None:
            counts.in_iris += 1
        state.record(str(candidate.path), candidate.size, candidate.mtime_ns,
                     candidate.sha256, "done")
        report()

    queue = list(candidates)
    while queue:
        batch: list[Candidate] = []
        while queue and len(batch) < RESERVE_BATCH:
            candidate = queue.pop(0)
            if not candidate.sha256:
                check()
                try:
                    candidate.sha256 = sha256_of(candidate.path, check)
                except OSError as exc:
                    fail(candidate, f"Não foi possível ler o arquivo: {exc}", _read_failure(exc))
                    continue
                candidate.client_id = f"pc:{candidate.sha256[:48]}:{_fnv1a(_path_key(candidate.path))}"
            batch.append(candidate)
        if not batch:
            continue
        status, body = client.request(
            "POST", "/api/sync/uploads/batch",
            json_body={"uploads": [_reservation(c) for c in batch]},
        )
        if status != 200:
            for candidate in batch:
                fail(candidate, body.get("detail") or f"HTTP {status}", _answer_failure(status))
            continue
        answers = {item.get("client_upload_id"): item for item in body.get("uploads", [])}
        for candidate in batch:
            answer = answers.get(candidate.client_id)
            if not answer or answer.get("error_code"):
                fail(candidate, (answer or {}).get("error_message") or "Resposta incompleta do servidor",
                     _answer_failure(int((answer or {}).get("error_code") or 0)))
            elif answer.get("state") == "uploading":
                current_folder = candidate.folder
                report(candidate.path)
                started = time.monotonic()
                try:
                    send(client, candidate, answer["upload_id"], int(answer.get("offset", 0)),
                         int(answer.get("chunk_size") or 8 << 20), check)
                    sent_bytes += candidate.size
                    sending_seconds += time.monotonic() - started
                    done(candidate, sent=True)
                except OSError as exc:
                    fail(candidate, str(exc), _read_failure(exc))
                except RuntimeError as exc:
                    fail(candidate, str(exc), "network")
            elif answer.get("state") in ALREADY_THERE:
                done(candidate, sent=False)
            elif answer.get("state") == "failed" and not candidate.retried:
                # A transfer that arrived corrupted stays failed for good on
                # the server: reserve it once more under a new id.
                candidate.retried = True
                candidate.client_id = f"{candidate.client_id}:r{int(time.time()):x}"
                queue.append(candidate)
            elif answer.get("state") == "failed":
                fail(candidate, "O Iris não conseguiu receber este arquivo", "damaged")
            else:
                fail(candidate, f"Estado inesperado do servidor: {answer.get('state')}", "server")
    current_folder = ""
    report()
    state.record_pass(summary.text())
    return summary


# ── Driven from the web: folder listing and the check-in ────────────────────

# Not worth offering: system and program folders, where no one keeps photos.
_SKIP_DIRS = {"$recycle.bin", "system volume information", "windows", "program files",
              "program files (x86)", "programdata", "appdata", "proc", "sys", "dev", "run",
              "boot", "lost+found", "snap", "node_modules", "__pycache__"}
# Counting stops here: enough to tell an empty folder from a full one.
_COUNT_CAP = 200


def browse_roots() -> list[str]:
    """Where browsing starts: the home folder and the disks (drives on Windows)."""
    roots = [str(Path.home())]
    if WINDOWS:
        import string

        roots += [f"{letter}:\\" for letter in string.ascii_uppercase if os.path.isdir(f"{letter}:\\")]
    else:
        user = os.environ.get("USER") or Path.home().name
        for mounts in (Path("/media") / user, Path("/run/media") / user, Path("/mnt")):
            try:
                roots += [str(p) for p in sorted(mounts.iterdir()) if p.is_dir()]
            except OSError:
                pass
        roots.append("/")
    return list(dict.fromkeys(roots))


def _root_name(root: str) -> str:
    """What a person calls it: "Sua pasta pessoal", "Disco C:", a drive's name."""
    if root == str(Path.home()):
        return "Sua pasta pessoal"
    if WINDOWS and len(root) <= 3:
        return f"Disco {root[:2]}"
    if root == "/":
        return "Todo o computador (/)"
    return Path(root).name or root


def _media_count(folder: Path) -> int:
    count = 0
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False) and Path(entry.name).suffix.lower() in MEDIA_EXTENSIONS:
                    count += 1
                    if count >= _COUNT_CAP:
                        break
    except OSError:
        pass
    return count


# The folders where people keep photos, in the languages a computer names
# them; the web offers the ones with media in them, under "also on this computer".
SUGGESTED = (
    ("pictures", ("Pictures", "Imagens", "Fotos", "Photos")),
    ("screenshots", ("Pictures/Screenshots", "Imagens/Capturas de tela", "Pictures/Capturas de tela",
                     "Imagens/Screenshots")),
    ("videos", ("Videos", "Vídeos")),
    ("downloads", ("Downloads", "Transferências")),
    ("desktop", ("Desktop", "Área de trabalho", "Área de Trabalho")),
    ("onedrive", ("OneDrive/Pictures", "OneDrive/Imagens")),
)
# How much of the computer one look at the suggestions may cost.
SUGGEST_FILES_CAP = 5000
SUGGEST_COUNT_CAP = 1000
SUGGEST_EVERY = 600


def _count_media_under(folder: Path, cap: int = SUGGEST_COUNT_CAP) -> tuple[int, bool]:
    """Media files under ``folder``, subfolders too, stopping at ``cap``; True when it stopped early."""
    count = seen = 0
    for _directory, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            seen += 1
            if Path(name).suffix.lower() in MEDIA_EXTENSIONS and not name.startswith("."):
                count += 1
            if count >= cap or seen >= SUGGEST_FILES_CAP:
                return count, True
    return count, False


def _overlaps(path: str, chosen: list[str]) -> bool:
    here = Path(path)
    for folder in chosen:
        other = Path(folder)
        if here == other or other in here.parents or here in other.parents:
            return True
    return False


def suggest_folders(chosen: list[str], home: Path | None = None) -> list[dict]:
    """Photo folders on this computer that are not being sent, with how much media they hold."""
    home = home or Path.home()
    found: list[dict] = []
    seen: set[str] = set()
    for kind, names in SUGGESTED:
        for name in names:
            folder = home / name
            key = str(folder)
            # One inside another is offered once (Pictures, not also its Screenshots).
            taken = chosen + [f["path"] for f in found]
            if key in seen or not folder.is_dir() or _overlaps(key, taken):
                continue
            seen.add(key)
            media, more = _count_media_under(folder)
            if media:
                found.append({"path": key, "kind": kind, "media": media, "more": more})
            break
    return found


def list_folder(path: str) -> dict:
    """The subfolders of ``path`` ("" lists the roots), each with its media count."""
    if not path:
        return {"path": "", "parent": None, "entries": [
            {"name": _root_name(root), "path": root, "media": _media_count(Path(root)), "home": root == str(Path.home())}
            for root in browse_roots()
        ]}
    folder = Path(path)
    try:
        names = sorted(
            (entry.name for entry in os.scandir(folder) if entry.is_dir(follow_symlinks=False)),
            key=str.lower,
        )
    except OSError as exc:
        return {"path": path, "parent": None, "entries": [], "error": f"Não foi possível abrir: {exc.strerror or exc}"}
    entries = [
        {"name": name, "path": str(folder / name), "media": _media_count(folder / name)}
        for name in names
        # A name that is not text (see readable) could not come back as the choice.
        if not name.startswith((".", "$")) and name.lower() not in _SKIP_DIRS and readable(name) == name
    ][:1000]
    parent = str(folder.parent) if folder.parent != folder else ""
    return {"path": str(folder), "parent": parent, "entries": entries}


# A listing asked for with this "path" means: open the computer's own folder
# window, for the person sitting at it, and answer with what they chose.
PICK_REQUEST = "::pick::"
PICK_TITLE = "Escolha a pasta que vai para o Iris"


def _graphical_env() -> dict:
    """The environment with the desktop session's display, also from a service.

    A systemd --user service often starts without DISPLAY/WAYLAND_DISPLAY; the
    session's sockets are found where they always are.
    """
    env = dict(os.environ)
    if WINDOWS or env.get("WAYLAND_DISPLAY") or env.get("DISPLAY"):
        return env
    runtime = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    sockets = sorted(runtime.glob("wayland-[0-9]")) if runtime.is_dir() else []
    if sockets:
        env["XDG_RUNTIME_DIR"] = str(runtime)
        env["WAYLAND_DISPLAY"] = sockets[0].name
    elif Path("/tmp/.X11-unix/X0").exists():
        env["DISPLAY"] = ":0"
    return env


def _picker_command() -> list[str] | None:
    """The command that shows this computer's folder window, or None when there is none."""
    import shutil

    if WINDOWS:
        script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
            f"$d.Description='{PICK_TITLE}';$d.ShowNewFolderButton=$false;"
            "$o=New-Object System.Windows.Forms.Form -Property @{TopMost=$true};"
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
            "if($d.ShowDialog($o) -eq 'OK'){$d.SelectedPath}"
        )
        return ["powershell", "-NoProfile", "-STA", "-Command", script]
    env = _graphical_env()
    if not (env.get("WAYLAND_DISPLAY") or env.get("DISPLAY")):
        return None
    if shutil.which("zenity"):
        return ["zenity", "--file-selection", "--directory", f"--title={PICK_TITLE}", f"--filename={Path.home()}/"]
    if shutil.which("kdialog"):
        return ["kdialog", "--getexistingdirectory", str(Path.home()), "--title", PICK_TITLE]
    return None


def native_picker_available() -> bool:
    return _picker_command() is not None


def pick_folder_natively(timeout: int = 300) -> dict:
    """Opens the computer's folder window; the answer a listing request gets back."""
    import subprocess

    command = _picker_command()
    if command is None:
        return {"path": "", "entries": [], "error": "unavailable"}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                              timeout=timeout, env=_graphical_env(), creationflags=flags)
    except (OSError, subprocess.TimeoutExpired):
        return {"path": "", "entries": [], "error": "unavailable"}
    chosen = done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""
    if not chosen or not Path(chosen).is_dir():
        return {"path": "", "entries": [], "error": "cancelled"}
    return {"path": chosen, "entries": [], "error": ""}


def failure_report(folders: list[str], state: State) -> list[dict]:
    """The files that did not go, each with its chosen folder, for the web."""
    report = []
    for path, error, code in state.failures():
        folder = next((f for f in folders if Path(path).is_relative_to(f)), "")
        if folder:  # a folder no longer chosen has nothing to show
            report.append({"path": path, "error": error, "code": code or "server", "folder": folder})
    return report


class Status:
    """How the sync goes, for the web: shared by the sync loop and the check-in."""

    def __init__(self):
        self._lock = threading.Lock()
        self._data: dict = {"state": "idle", "done": 0, "total": 0, "current": "", **NOT_PAUSED}

    def update(self, **fields) -> None:
        with self._lock:
            self._data.update(fields)

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._data)


class Control:
    """Checks in with the server while `run` runs: reports, and applies what the web asked.

    Folders chosen on the web are written to this computer's config; a folder
    listing asked for is answered on the next check-in, at once; "sync now" and
    a change of folders wake the sync loop. A server without this (older)
    is left alone.
    """

    def __init__(self, config: Config, status: Status, wake: threading.Event, *, log=print,
                 client: Client | None = None):
        # The sync loop's own client: one per thread would each rotate the
        # refresh token, and the server revokes a device that reuses one.
        # A Client keeps a connection per thread and refreshes under a lock.
        self.client = client or Client(config)
        self.status = status
        self.wake = wake
        self.log = log
        self.stopping = threading.Event()
        self._answer: dict | None = None
        self._picked_request = ""  # the folder-window request already being shown
        self._suggested: tuple[tuple[str, ...], float, list[dict]] = ((), 0.0, [])
        # The web offers "open the computer's folder window" only when there is one.
        status.update(native_picker=native_picker_available())

    def suggestions(self, chosen: list[str]) -> list[dict]:
        """The photo folders not being sent, looked at again every few minutes or when the choice changes."""
        key, at, found = self._suggested
        if key != tuple(chosen) or time.monotonic() - at > SUGGEST_EVERY:
            found = suggest_folders(chosen)
            self._suggested = (tuple(chosen), time.monotonic(), found)
        return found

    def check_in(self) -> bool:
        """One check-in; True when there is more to say at once (a listing to send)."""
        config = Config.load()
        self.status.update(suggestions=self.suggestions(config.folders))
        report = {
            "os": "windows" if WINDOWS else sys.platform,
            "machine": machine_id(),
            "utc_offset": utc_offset_minutes(),
            "roots": browse_roots(),
            "folders": config.folders,
            "status": self.status.snapshot(),
        }
        sent = self._answer
        if sent is not None:
            report["browse"] = sent
        code, body = self.client.request("POST", "/api/sync/desktop/check-in", json_body=report)
        if code == 404:
            raise LookupError("server without folder control")
        if code == 429 or code >= 500:
            raise SyncError(body.get("detail") or f"HTTP {code}")
        if code != 200:
            return False
        if self._answer is sent:  # one that arrived meanwhile goes next time
            self._answer = None
        folders = body.get("folders")
        if isinstance(folders, list) and folders != config.folders:
            chosen = [str(f) for f in folders]
            with Config.changing() as latest:
                latest.folders = chosen
                self.client.config.folders = list(chosen)
            self.log(f"{_now()} Pastas escolhidas no Iris: {', '.join(chosen) or 'nenhuma'}")
            self.wake.set()
        if body.get("sync_now"):
            self.wake.set()
        request = body.get("browse")
        if isinstance(request, dict) and request.get("id"):
            if request.get("path") == PICK_REQUEST:
                # The window waits for the person: check-ins go on meanwhile.
                if request["id"] != self._picked_request:
                    self._picked_request = request["id"]

                    def pick(request_id=request["id"]):
                        self._answer = {"id": request_id, **pick_folder_natively()}

                    threading.Thread(target=pick, name="iris-sync-pick", daemon=True).start()
                return False
            self._answer = {"id": request["id"], **list_folder(str(request.get("path") or ""))}
            return True
        return False

    def loop(self) -> None:
        failures = 0
        try:
            while not self.stopping.is_set():
                try:
                    more = self.check_in()
                    failures = 0
                except LookupError:
                    return
                except TooOld:
                    failures += 1
                    self.stopping.wait(3600)
                    continue
                except SyncError:
                    failures += 1
                    wait = min(CHECK_IN_MAX_BACKOFF, CHECK_IN_SECONDS * (2 ** (failures - 1)))
                    self.stopping.wait(wait)
                    continue
                if not more:
                    self.stopping.wait(CHECK_IN_SECONDS)
        finally:
            self.client.close_thread_connection()


# ── Updating itself from the server ─────────────────────────────────────────

# How often a running iris-sync asks whether the server hands out a newer one.
UPDATE_EVERY = 6 * 3600


def _from_checkout() -> bool:
    """Run from a copy of the Iris repository: updated with it, never by itself."""
    return (Path(__file__).resolve().parents[1] / ".git").exists()


def self_update(client: Client, *, log=print, script: Path | None = None) -> bool:
    """Replace this file with the newer iris-sync the server serves; True when it did.

    The installer left a copy of iris-sync on the computer; the server carries
    the one of its own version. A newer one is downloaded, checked (it compiles
    and says the version the server announced) and put in place in one step,
    so a failure leaves the running version as it was.
    """
    script = script or Path(__file__).resolve()
    if script == Path(__file__).resolve() and _from_checkout():
        return False
    code, body = client.request("GET", "/api/version")
    served = ((body or {}).get("iris_sync") or {}).get("version") if code == 200 else None
    if not served or _version_tuple(served) <= _version_tuple(VERSION):
        return False
    temporary = script.with_name(script.name + ".new")
    try:
        client.download("/api/sync/desktop/iris-sync.py", temporary)
        text = temporary.read_text(encoding="utf-8")
        compile(text, str(temporary), "exec")
        if f'VERSION = "{served}"' not in text:
            raise ValueError("versão inesperada no arquivo baixado")
        os.replace(temporary, script)
    except (OSError, SyntaxError, ValueError, RuntimeError) as exc:
        temporary.unlink(missing_ok=True)
        log(f"{_now()} Não foi possível atualizar o Iris Sync para {served}: {exc}")
        return False
    log(f"{_now()} Iris Sync atualizado: {VERSION} → {served}. Reiniciando.")
    return True


def _restart() -> None:
    """Start this (updated) file again in this process."""
    args = [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]]
    if WINDOWS:  # Windows rebuilds the command line from these: quote what has spaces
        args = [f'"{a}"' if " " in a else a for a in args]
    os.execv(sys.executable, args)


# ── Commands ────────────────────────────────────────────────────────────────


def _require_login(config: Config) -> None:
    if not (config.server and config.device_id and config.refresh_token):
        raise SyncError("Este computador ainda não entrou num servidor: use `iris-sync login URL`.")


def confirm_identity(code: str) -> bool:
    """Ask the person to compare the code with the one Iris shows."""
    print(f"O certificado deste servidor é de uma autoridade própria. Código de identidade: {code}")
    print("Confira se é o mesmo código que o Iris mostra (Sistema → Conectar um celular).")
    return input("É o mesmo? [s/N] ").strip().lower() in {"s", "sim", "y", "yes"}


def cmd_login(args) -> None:
    username = args.username or input("Usuário: ")
    password = getpass.getpass("Senha: ")
    name = args.device_name or f"{socket.gethostname()} (PC)"
    config = login(args.server, username, password, name, confirm=confirm_identity)
    print(f"Conectado a {config.server} como “{name}”.")
    print("Escolha as pastas no Iris (Sistema → Computadores) com `iris-sync run` rodando,")
    print("ou aqui com `iris-sync add PASTA`.")


def _desktop_dir() -> Path | None:
    """The person's desktop folder, wherever the system keeps it (OneDrive, a translated name)."""
    if WINDOWS:
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                folder = Path(os.path.expandvars(winreg.QueryValueEx(key, "Desktop")[0]))
                return folder if folder.is_dir() else None
        except OSError:
            pass
    else:
        import shutil
        import subprocess

        if shutil.which("xdg-user-dir"):
            try:
                found = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, timeout=5).stdout.strip()
                if found and Path(found).is_dir() and Path(found) != Path.home():
                    return Path(found)
            except (OSError, subprocess.SubprocessError):
                pass
    for name in ("Desktop", "Área de Trabalho", "Área de trabalho"):
        if (Path.home() / name).is_dir():
            return Path.home() / name
    return None


def create_shortcuts(server: str) -> list[Path]:
    """"Iris" on the desktop and in the menu: opens this computer's card on the Iris page."""
    url = server.rstrip("/") + "/#computadores"
    made: list[Path] = []
    if WINDOWS:
        content = f"[InternetShortcut]\r\nURL={url}\r\n"
        places = [_desktop_dir()]
        appdata = os.environ.get("APPDATA")
        if appdata:
            places.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        for place in places:
            if place and place.is_dir():
                (place / "Iris.url").write_text(content, encoding="utf-8")
                made.append(place / "Iris.url")
        return made
    entry = (
        "[Desktop Entry]\nType=Application\nName=Iris\nComment=Seus computadores no Iris: pastas e IA\n"
        f"Exec=xdg-open {url}\nIcon=folder-pictures\nTerminal=false\nCategories=Graphics;Photography;\n"
    )
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    places = [data / "applications", _desktop_dir()]
    for place in places:
        if place is None:
            continue
        place.mkdir(parents=True, exist_ok=True)
        target = place / "iris.desktop"
        target.write_text(entry, encoding="utf-8")
        target.chmod(0o755)
        made.append(target)
    return made


def cmd_shortcut(args) -> None:
    config = Config.load()
    _require_login(config)
    for path in create_shortcuts(config.server):
        print(f"  Atalho criado: {path}")


def cmd_setup(args) -> None:
    name = args.device_name or socket.gethostname()
    config = setup(args.server, args.code, args.identity, name)
    print(f"  Este computador entrou no Iris ({config.server}) como “{name}”.")


def cmd_logout(args) -> None:
    config = Config.load()
    ended = not (config.server and config.device_id and config.refresh_token)
    if not ended:
        try:
            with Client(config) as client:
                client.end_session()
            ended = True
        except (SyncError, OSError):
            pass  # unreachable, or a server from before this route: said below
    config.device_id = config.refresh_token = ""
    config.save()
    if ended:
        print("Sessão encerrada neste computador e no servidor.")
    else:
        print("Sessão esquecida neste computador. O servidor não respondeu: "
              "para encerrá-la também lá, use Sistema → Dispositivos.")


def cmd_add(args) -> None:
    folder = str(Path(args.folder).expanduser().resolve())
    if not Path(folder).is_dir():
        raise SyncError(f"Não é uma pasta: {folder}")
    with Config.changing() as config:
        if folder not in config.folders:
            config.folders.append(folder)
    print(f"Sincronizando: {folder}")


def cmd_remove(args) -> None:
    folder = str(Path(args.folder).expanduser().resolve())
    with Config.changing() as config:
        config.folders = [f for f in config.folders if f != folder]
    print(f"Não sincroniza mais: {folder} (o que já foi enviado continua no Iris)")


def _doing(live: dict) -> str:
    if live.get("state") == "syncing" and live.get("total"):
        return f"{live.get('done', 0)} de {live['total']} conferidos · {live.get('current') or 'preparando'}"
    return "esperando a próxima passada"


def cmd_status(args) -> None:
    config = Config.load()
    state = State()
    status = LocalControl(Config.APP).status()
    last = state.last_pass()
    if args.json:
        print(json.dumps({
            **status,
            "server": config.server,
            "signed_in": bool(config.server and config.device_id and config.refresh_token),
            "folders": [{"path": f, "missing": not Path(f).is_dir()} for f in config.folders],
            "last_pass": {"at": last[0], "summary": last[1]} if last else None,
            "failures": [{"path": path, "error": error, "code": code}
                         for path, error, code in state.failures(20)],
        }))
        return
    print_local_status(status, _doing(status["live"]))
    print(f"Servidor: {config.server or '(nenhum; use iris-sync login)'}")
    print("Pastas:" if config.folders else "Pastas: nenhuma (use iris-sync add PASTA)")
    for folder in config.folders:
        print(f"  {folder}{'' if Path(folder).is_dir() else '  (não encontrada)'}")
    print(f"Última passada: {last[0]} · {last[1]}" if last else "Última passada: nenhuma ainda")
    for path, error, _code in state.failures(20):
        print(f"  falha: {path}: {error}")


def cmd_sync_now(args) -> None:
    local = LocalControl(Config.APP)
    local.request_sync()
    status = local.status()
    if status["paused"]:
        print(f"O Iris Sync está em pausa {until_text(status['paused_until'])}: confere as pastas ao retomar"
              " (iris-sync resume).")
    elif not status["running"]:
        print("O Iris Sync não está rodando: ele confere as pastas assim que iniciar."
              " Para uma passada agora: iris-sync once")
    else:
        print("O Iris Sync confere as pastas agora.")


def cmd_once(args) -> None:
    config = Config.load()
    _require_login(config)
    if LocalControl(Config.APP).paused():
        print("O Iris Sync continua em pausa; só esta passada, pedida agora, é feita.")
    with Client(config) as client:
        summary = sync_once(client, config, State())
    print(f"Pronto: {summary.text()}.")


def cmd_run(args) -> None:
    config = Config.load()
    _require_login(config)
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    client, state = Client(config), State()
    status, wake = Status(), threading.Event()
    status.update(version=VERSION)
    control = Control(config, status, wake, log=lambda m: print(m, flush=True), client=client)
    threading.Thread(target=control.loop, name="iris-sync-control", daemon=True).start()
    local = LocalControl(Config.APP)
    local.start(status.snapshot)

    def stay_paused() -> None:
        """Nothing is sent until resumed; the check-ins go on, so the page shows it on and paused."""
        print(f"{_now()} Em pausa {until_text(local.pause_state()[1])}.", flush=True)
        while not stopping:
            paused, until = local.pause_state()
            if not paused:
                print(f"{_now()} Retomado.", flush=True)
                break
            status.update(**paused_fields(until), current="", current_folder="", eta_seconds=None)
            time.sleep(LOCAL_POLL)
        status.update(state="idle", **NOT_PAUSED)

    def progress(done: int, total: int, current: str) -> None:
        status.update(state="syncing", done=done, total=total, current=current)

    next_update_check = 0.0
    try:
        while not stopping:
            if local.paused():
                stay_paused()
                continue
            if time.monotonic() >= next_update_check:
                next_update_check = time.monotonic() + UPDATE_EVERY
                try:
                    if self_update(client, log=lambda m: print(m, flush=True)):
                        control.stopping.set()
                        _restart()
                except SyncError as exc:
                    print(f"{_now()} {exc}", file=sys.stderr, flush=True)
            # `add` and the web's choices take effect without a restart.
            config.folders = Config.load().folders
            wake.clear()
            served, interrupted = local.sync_requested(), False
            try:
                summary = sync_once(client, config, state, progress=progress, paused=local.paused,
                                    report_status=lambda fields: status.update(**fields))
                print(f"{_now()} {summary.text()}", flush=True)
                status.update(last_pass_at=_now(), last_summary=summary.text(), error="")
            except Paused:
                interrupted = True
            except TooOld as exc:
                # Nothing works until updated: say so where the person looks (the Iris page
                # cannot hear from it), and try to update again in an hour.
                print(f"{_now()} {exc}", file=sys.stderr, flush=True)
                status.update(error=str(exc), too_old=True)
                next_update_check = min(next_update_check, time.monotonic() + 3600)
            except SyncError as exc:
                print(f"{_now()} {exc}", file=sys.stderr, flush=True)
                status.update(error=str(exc))
            status.update(state="idle", current="", failures=failure_report(config.folders, state))
            # A pass cut short by a pause starts over as soon as it is resumed.
            deadline = time.monotonic() + (0 if interrupted else args.interval)
            while (not stopping and time.monotonic() < deadline and not wake.is_set()
                   and not local.paused() and local.sync_requested() == served):
                wake.wait(LOCAL_POLL)
    finally:
        control.stopping.set()
        local.stop()
        client.close()


SERVICE = """[Unit]
Description=Iris: sincroniza pastas deste computador
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={python} {script} run --interval {interval}
Restart=on-failure
RestartSec=60
# Background work: out of the way of whatever the computer is doing.
Nice=10
IOSchedulingClass=idle

[Install]
WantedBy=default.target
"""


def _install_windows_task(args) -> None:
    """A task that starts `run` at logon, windowless (pythonw), as this user."""
    import subprocess

    python = Path(sys.executable)
    windowless = python.with_name("pythonw.exe")
    command = f'"{windowless if windowless.exists() else python}" "{Path(__file__).resolve()}" run --interval {args.interval}'
    subprocess.run(
        ["schtasks", "/Create", "/TN", "Iris Sync", "/SC", "ONLOGON", "/RL", "LIMITED", "/TR", command, "/F"],
        check=True,
    )
    print("Tarefa “Iris Sync” criada: começa sozinha quando você entra no Windows.")
    print(f"Registro em: {state_dir() / 'iris-sync.log'}")
    if args.enable:
        subprocess.run(["schtasks", "/Run", "/TN", "Iris Sync"], check=True)
        print("Iniciada agora.")
    else:
        print('Para iniciar agora: schtasks /Run /TN "Iris Sync"')


def cmd_install_service(args) -> None:
    if WINDOWS:
        _install_windows_task(args)
        return
    unit_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit = unit_dir / "iris-sync.service"
    unit.write_text(SERVICE.format(
        python=sys.executable, script=Path(__file__).resolve(), interval=args.interval,
    ), encoding="utf-8")
    print(f"Serviço escrito em {unit}")
    if args.enable:
        import subprocess

        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", "iris-sync.service"], check=True)
        print("Ativo. Acompanhe com: journalctl --user -u iris-sync -f")
    else:
        print("Para ativar: systemctl --user daemon-reload && systemctl --user enable --now iris-sync")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="iris-sync", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("login", help="entrar num servidor Iris")
    p.add_argument("server")
    p.add_argument("--username")
    p.add_argument("--device-name")
    p.set_defaults(func=cmd_login)
    commands.add_parser("shortcut", help="atalho \"Iris\" na área de trabalho e no menu").set_defaults(func=cmd_shortcut)
    p = commands.add_parser("setup", help="entrar com o código de um instalador (sem senha)")
    p.add_argument("server")
    p.add_argument("code")
    p.add_argument("--identity", default="", help="código de identidade do servidor")
    p.add_argument("--device-name")
    p.set_defaults(func=cmd_setup)
    commands.add_parser("logout", help="esquecer a sessão deste computador").set_defaults(func=cmd_logout)
    for name, func, text in (("add", cmd_add, "sincronizar uma pasta"),
                             ("remove", cmd_remove, "parar de sincronizar uma pasta")):
        p = commands.add_parser(name, help=text)
        p.add_argument("folder")
        p.set_defaults(func=func)
    p = commands.add_parser("status", help="o que está fazendo, pastas e últimos resultados")
    p.add_argument("--json", action="store_true", help="um objeto JSON")
    p.set_defaults(func=cmd_status)
    commands.add_parser("once", help="uma passada pelas pastas (mesmo em pausa)").set_defaults(func=cmd_once)
    add_local_commands(commands, Config.APP, "Para de enviar em segundos, mesmo no meio de um arquivo grande;"
                                             " ao retomar, continua de onde parou.")
    sync_now = "Acorda o Iris Sync que está rodando. Em pausa, o pedido espera a retomada: " \
               "para uma passada sem retomar, use `once`."
    commands.add_parser("sync-now", help="conferir as pastas agora, sem esperar o intervalo",
                        description=sync_now).set_defaults(func=cmd_sync_now)
    p = commands.add_parser("run", help="passadas contínuas (como serviço)")
    p.add_argument("--interval", type=int, default=300, help="segundos entre passadas")
    p.set_defaults(func=cmd_run)
    p = commands.add_parser("install-service", help="criar o serviço systemd --user")
    p.add_argument("--interval", type=int, default=300)
    p.add_argument("--enable", action="store_true", help="também ativar e iniciar agora")
    p.set_defaults(func=cmd_install_service)
    args = parser.parse_args(argv)
    if sys.stdout is None or sys.stderr is None:
        # Started windowless (pythonw, the Windows logon task): no console to
        # print to, so the messages go to a log file.
        state_dir().mkdir(parents=True, exist_ok=True)
        log = open(state_dir() / "iris-sync.log", "a", encoding="utf-8", buffering=1)  # noqa: SIM115
        sys.stdout = sys.stdout or log
        sys.stderr = sys.stderr or log
    try:
        args.func(args)
    except SyncError as exc:
        print(f"iris-sync: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
