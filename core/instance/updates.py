"""Know when a newer release exists, and ask the host to install it.

Two halves, kept apart on purpose:

* ``UpdateChecker`` asks GitHub for the project's tags every few hours and
  remembers the newest stable one (exactly ``vX.Y.Z``: the same rule
  ``scripts/server.sh`` follows, so a pre-release is never offered).
* The container cannot replace itself, and it is never given the Docker socket.
  An administrator's "update now" only writes ``updater/request.json`` in the
  data directory. A systemd path unit on the host (``server.sh updater install``)
  notices the file and runs ``server.sh update`` -- new release, health check -- writing its progress to ``updater/status.json``. The request carries
  no command or version: the host always updates to what its own configuration
  selects, so a forged request can at most trigger a normal update.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

logger = logging.getLogger("iris.updates")

DEFAULT_REPOSITORY = "MiguelLopesDel/Iris"
CHECK_EVERY_SECONDS = 6 * 3600
_STABLE_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_TIMEOUT_SECONDS = 15

UPDATER_DIR = "updater"
REQUEST_FILE = "request.json"
STATUS_FILE = "status.json"
AGENT_FILE = "agent.json"


def parse_version(text: str | None) -> tuple[int, int, int] | None:
    """``0.9.0`` or ``v0.9.0`` as a comparable tuple; anything else is None."""
    if not text:
        return None
    match = _STABLE_TAG.match(text if text.startswith("v") else f"v{text}")
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def newest_stable(tags: list[str]) -> str | None:
    """The highest ``vX.Y.Z`` tag, without the ``v``; pre-releases are ignored."""
    versions = [version for version in map(parse_version, tags) if version is not None]
    return ".".join(map(str, max(versions))) if versions else None


def fetch_tags(repository: str, *, opener: Callable[..., object] = urlrequest.urlopen) -> list[str]:
    """Tag names from the GitHub API (public repository, no token)."""
    url = f"https://api.github.com/repos/{repository}/tags?per_page=100"
    req = urlrequest.Request(
        url, headers={"Accept": "application/vnd.github+json", "User-Agent": "iris-update-check"}
    )
    try:
        with opener(req, timeout=_TIMEOUT_SECONDS) as response:  # type: ignore[attr-defined]
            payload = json.loads(response.read().decode("utf-8"))
    except urlerror.HTTPError as exc:
        exc.close()
        raise
    if not isinstance(payload, list):
        raise ValueError("unexpected answer from the tags API")
    return [str(item.get("name", "")) for item in payload if isinstance(item, dict)]


@dataclass(frozen=True)
class UpdateInfo:
    current: str | None
    latest: str | None
    available: bool
    checked_at: str | None
    error: str | None = None
    enabled: bool = True


def checks_enabled() -> bool:
    return os.environ.get("IRIS_UPDATE_CHECK", "1").strip().lower() not in {"0", "false", "no", "off"}


class UpdateChecker:
    """Remembers the newest release; refreshed by a background thread."""

    def __init__(
        self,
        current: str | None,
        *,
        repository: str | None = None,
        fetch: Callable[[str], list[str]] = fetch_tags,
        clock: Callable[[], float] = time.time,
        enabled: bool | None = None,
    ) -> None:
        self.current = current
        self.repository = repository or os.environ.get("IRIS_UPDATE_REPOSITORY", DEFAULT_REPOSITORY)
        self._fetch = fetch
        self._clock = clock
        self.enabled = checks_enabled() if enabled is None else enabled
        self._lock = threading.Lock()
        self._checking = False
        self._latest: str | None = None
        self._checked_at: float | None = None
        self._error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def check(self) -> UpdateInfo:
        """Ask GitHub now; a failure keeps the previous answer and records why."""
        if not self.enabled:
            return self.info()
        with self._lock:
            if self._checking:
                return self.info()
            self._checking = True
        try:
            latest = newest_stable(self._fetch(self.repository))
            error = None
        except Exception as exc:  # network down, rate limit, bad JSON: try again later
            logger.info("update_check_failed error_type=%s", type(exc).__name__)
            latest, error = None, "Não foi possível consultar as versões publicadas."
        finally:
            with self._lock:
                self._checking = False
        with self._lock:
            if latest is not None:
                self._latest = latest
            self._error = error
            self._checked_at = self._clock()
        return self.info()

    def info(self) -> UpdateInfo:
        with self._lock:
            latest, checked, error = self._latest, self._checked_at, self._error
        current, newest = parse_version(self.current), parse_version(latest)
        return UpdateInfo(
            current=self.current,
            latest=latest,
            available=bool(current and newest and newest > current),
            checked_at=datetime.fromtimestamp(checked, UTC).isoformat() if checked is not None else None,
            error=error,
            enabled=self.enabled,
        )

    def start(self, startup_delay: float = 60.0, every: float = CHECK_EVERY_SECONDS) -> None:
        if self._thread is not None or not self.enabled:
            return

        def loop() -> None:
            if self._stop.wait(startup_delay):
                return
            while not self._stop.is_set():
                self.check()
                self._stop.wait(every)

        self._thread = threading.Thread(target=loop, name="iris-update-check", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


# -- the request channel to the host ---------------------------------------------


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class UpdaterState:
    installed: bool
    pending: bool
    status: dict | None


# No update takes this long, image downloads on a slow line included.
_UPDATE_LIMIT = 6 * 3600


def updater_state(data_dir: Path, *, clock: Callable[[], float] = time.time) -> UpdaterState:
    folder = Path(data_dir) / UPDATER_DIR
    status = _read_json(folder / STATUS_FILE)
    if _was_cut_short(status, clock()):
        # The host stopped half-way and nothing was left to write the result:
        # still "running", it would refuse every update from here on.
        status = {**status, "state": "failed"}
    return UpdaterState(
        installed=(folder / AGENT_FILE).is_file(),
        pending=(folder / REQUEST_FILE).exists(),
        status=status,
    )


def _was_cut_short(status: dict | None, now: float) -> bool:
    if not status or status.get("state") != "running":
        return False
    try:
        started = datetime.fromisoformat(str(status.get("started_at")))
    except ValueError:
        return False
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return now - started.timestamp() > _UPDATE_LIMIT


class UpdateRequestError(RuntimeError):
    pass


def request_update(data_dir: Path, *, requested_by: str, clock: Callable[[], float] = time.time) -> dict:
    """Leave a request for the host agent; refuse when none is installed or one is under way."""
    state = updater_state(data_dir, clock=clock)
    if not state.installed:
        raise UpdateRequestError(
            "A atualização pelo navegador não está ativada neste servidor. "
            "Rode ./scripts/server.sh updater install no servidor."
        )
    if state.pending or (state.status or {}).get("state") == "running":
        raise UpdateRequestError("Já há uma atualização em andamento.")
    folder = Path(data_dir) / UPDATER_DIR
    body = {
        "requested_by": requested_by,
        "requested_at": datetime.fromtimestamp(clock(), UTC).isoformat(),
    }
    # Written beside and renamed, so the path unit never sees half a file.
    temporary = folder / f".{REQUEST_FILE}.tmp"
    try:
        temporary.write_text(json.dumps(body), encoding="utf-8")
        os.replace(temporary, folder / REQUEST_FILE)
    except PermissionError as exc:
        # The folder was left to root by an older agent: say what fixes it
        # instead of failing with a bare server error.
        logger.warning("update_request_not_writable folder=%s", folder)
        raise UpdateRequestError(
            "O servidor não tem permissão para pedir a atualização (pasta data/updater). "
            "No servidor, rode ./scripts/server.sh updater install para corrigir."
        ) from exc
    return body


def info_dict(checker: UpdateChecker, data_dir: Path) -> dict:
    state = updater_state(data_dir)
    return {**asdict(checker.info()), "updater": asdict(state)}


# -- the newest Android app, for the phones of this server -----------------------
#
# Each phone asking GitHub itself shares GitHub's limit of 60 unauthenticated
# requests an hour per address with everyone behind the same IP (a home
# network, a carrier's NAT). The server asks once for all of them.

APP_RELEASE_EVERY_SECONDS = 15 * 60
_APP_RELEASE_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class AppRelease:
    version: str
    apk_url: str


def parse_app_release(payload: object) -> AppRelease | None:
    """The installable APK of a GitHub release, or None; given GitHub's list of
    releases, the newest one that has an APK.

    A draft, a pre-release, a tag other than ``vX.Y.Z``, or a release whose APK is
    missing (the signing workflow attaches it minutes later, and a release that
    changed nothing in the app has none) or not on HTTPS is not offered.
    """
    if isinstance(payload, list):
        found = [release for release in map(parse_app_release, payload) if release is not None]
        return max(found, key=lambda release: parse_version(release.version), default=None)
    if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
        return None
    tag = str(payload.get("tag_name") or "")
    if parse_version(tag) is None:
        return None
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name, url = str(asset.get("name") or ""), str(asset.get("browser_download_url") or "")
        if name.endswith(".apk") and url.startswith("https://"):
            return AppRelease(version=tag.removeprefix("v"), apk_url=url)
    return None


def fetch_latest_release(
    repository: str, etag: str | None, *, opener: Callable[..., object] = urlrequest.urlopen
) -> tuple[object | None, str | None]:
    """GitHub's recent releases and their ETag; ``(None, etag)`` when unchanged (304).

    The list, not ``releases/latest``: a release that changed nothing in the app
    carries no APK, and the phones still need the newest one that does.
    """
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "iris-update-check"}
    if etag:
        headers["If-None-Match"] = etag
    req = urlrequest.Request(f"https://api.github.com/repos/{repository}/releases?per_page=20", headers=headers)
    try:
        with opener(req, timeout=_APP_RELEASE_TIMEOUT_SECONDS) as response:  # type: ignore[attr-defined]
            return json.loads(response.read().decode("utf-8")), response.headers.get("ETag")
    except urlerror.HTTPError as exc:
        try:
            if exc.code == 304:
                return None, etag
            raise
        finally:
            exc.close()


class AppReleaseChecker:
    """The newest app release, asked of GitHub when a phone wants it and the
    last answer is older than :data:`APP_RELEASE_EVERY_SECONDS`.

    A repeated question carries the last ETag: GitHub answers 304 without
    counting it. A failure keeps the previous answer.
    """

    def __init__(
        self,
        *,
        repository: str | None = None,
        fetch: Callable[[str, str | None], tuple[object | None, str | None]] = fetch_latest_release,
        clock: Callable[[], float] = time.monotonic,
        enabled: bool | None = None,
        every: float = APP_RELEASE_EVERY_SECONDS,
    ) -> None:
        self.repository = repository or os.environ.get("IRIS_UPDATE_REPOSITORY", DEFAULT_REPOSITORY)
        self.enabled = checks_enabled() if enabled is None else enabled
        self._fetch, self._clock, self._every = fetch, clock, every
        self._lock = threading.Lock()
        self._refreshing = False
        self._release: AppRelease | None = None
        self._etag: str | None = None
        self._checked_at: float | None = None

    def latest(self) -> AppRelease | None:
        if not self.enabled:
            return None
        with self._lock:
            now = self._clock()
            if self._refreshing or (self._checked_at is not None and now - self._checked_at < self._every):
                return self._release
            self._refreshing = True
            self._checked_at = now
            etag = self._etag
        try:
            payload, new_etag = self._fetch(self.repository, etag)
        except Exception as exc:  # network down, rate limit, bad JSON: keep the last answer
            logger.info("app_release_check_failed error_type=%s", type(exc).__name__)
            with self._lock:
                self._refreshing = False
                return self._release
        with self._lock:
            if payload is not None:
                release = parse_app_release(payload)
                if release is not None:
                    self._release = release
                    self._etag = new_etag
                else:
                    # No APK yet: keep no ETag, so the next question sees it once attached.
                    self._etag = None
            self._refreshing = False
            return self._release
