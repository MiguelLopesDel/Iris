"""Instance-wide settings an administrator may change from the web interface.

Each setting has three possible sources, in precedence order: a value saved
from the interface (stored in ``users.db``), the installer's ``.env``, and the
built-in default. Removing the saved value falls back to the next source, so
the interface never has to rewrite ``.env``.

Settings here govern the instance, never the content of a library or a space:
administering them grants no access to anyone's media.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from core.accounts.users_db import ensure_users_schema, now_iso
from core.catalog.space_catalog import DEFAULT_QUOTA_BYTES, DEFAULT_TRASH_DAYS, SpaceStorage
from core.library import fs_clone
from core.library.fs_clone import DEFAULT_STRATEGY, STRATEGIES, StorageReport

_MAX_TRASH_DAYS = 3650
_MAX_KEEP = 1000


class SettingError(ValueError):
    """A value that this setting does not accept."""


def _strategy(raw: str) -> str:
    value = raw.strip().lower()
    if value not in STRATEGIES:
        raise SettingError(f"use um de: {', '.join(STRATEGIES)}")
    return value


def _choice(*allowed: str) -> Callable[[str], str]:
    def parse(raw: str) -> str:
        value = str(raw).strip().lower()
        if value not in allowed:
            raise SettingError(f"use um de: {', '.join(allowed)}")
        return value

    return parse


def _clock_time(raw: str) -> str:
    value = str(raw).strip()
    try:
        hours, minutes = (int(part) for part in value.split(":"))
    except ValueError as exc:
        raise SettingError("use o formato HH:MM, por exemplo 03:00") from exc
    if not (0 <= hours < 24 and 0 <= minutes < 60):
        raise SettingError("use um horário entre 00:00 e 23:59")
    return f"{hours:02d}:{minutes:02d}"


def _timezone(raw: str) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    value = str(raw).strip()
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SettingError(f"fuso horário desconhecido: {value} (ex.: America/Sao_Paulo)") from exc
    return value


def _count(maximum: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(str(raw).strip())
        except ValueError as exc:
            raise SettingError("precisa ser um número inteiro") from exc
        if not 0 <= value <= maximum:
            raise SettingError(f"precisa ser entre 0 e {maximum}")
        return value

    return parse


def _positive_int(maximum: int | None = None) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(str(raw).strip())
        except ValueError as exc:
            raise SettingError("precisa ser um número inteiro") from exc
        if value < 1 or (maximum is not None and value > maximum):
            raise SettingError(
                "precisa ser no mínimo 1" + (f" e no máximo {maximum}" if maximum else "")
            )
        return value

    return parse


def _addresses(raw: str) -> str:
    """Addresses devices may use to reach the server, normalised and space-separated."""
    from core.accounts.pairing import PairingError, parse_addresses

    try:
        return " ".join(parse_addresses(raw))
    except PairingError as exc:
        raise SettingError(str(exc)) from exc


# Before AI processing was a setting, IRIS_SYNC_AI_PROCESSING=1 meant "on this
# server" and anything else "not here"; that stays the default it maps to.
_AI_DEFAULT = (
    "server" if os.environ.get("IRIS_SYNC_AI_PROCESSING", "0").strip().lower() in {"1", "true", "yes", "on"}
    else "worker"
)
# Models a library may be moved to (core/ai/model_migration.py); "" = no move.
AI_NEXT_MODELS = ("", "google/siglip2-base-patch16-224")


def _next_model(raw: str) -> str:
    value = str(raw).strip()
    if value not in AI_NEXT_MODELS:
        raise SettingError(f"use um de: {', '.join(m or '(nenhum)' for m in AI_NEXT_MODELS)}")
    return value


@dataclass(frozen=True)
class Setting:
    key: str
    env: str
    default: object
    parse: Callable[[str], object]


SETTINGS: dict[str, Setting] = {
    setting.key: setting
    for setting in (
        Setting("space_storage", "IRIS_SPACE_STORAGE", DEFAULT_STRATEGY, _strategy),
        Setting("space_quota_bytes", "IRIS_SPACE_QUOTA_BYTES", DEFAULT_QUOTA_BYTES,
                _positive_int()),
        Setting("space_trash_days", "IRIS_SPACE_TRASH_DAYS", DEFAULT_TRASH_DAYS,
                _positive_int(_MAX_TRASH_DAYS)),
        Setting("library_trash_days", "IRIS_TRASH_DAYS", 30, _positive_int(_MAX_TRASH_DAYS)),
        Setting("backup_schedule", "IRIS_BACKUP_SCHEDULE", "daily", _choice("daily", "off")),
        Setting("backup_time", "IRIS_BACKUP_TIME", "03:00", _clock_time),
        Setting("backup_timezone", "IRIS_BACKUP_TIMEZONE", "UTC", _timezone),
        Setting("backup_keep_daily", "IRIS_BACKUP_KEEP_DAILY", 7, _count(_MAX_KEEP)),
        Setting("backup_keep_weekly", "IRIS_BACKUP_KEEP_WEEKLY", 4, _count(_MAX_KEEP)),
        Setting("backup_keep_monthly", "IRIS_BACKUP_KEEP_MONTHLY", 6, _count(_MAX_KEEP)),
        # 0: every scheduled backup is incremental (unchanged files hard-linked).
        Setting("backup_full_every_days", "IRIS_BACKUP_FULL_EVERY_DAYS", 0, _count(_MAX_KEEP)),
        Setting("backup_full_reflink", "IRIS_BACKUP_FULL_REFLINK", "on", _choice("on", "off")),
        # Rewrite each idle catalogue in order this often (core/catalog/catalog_layout.py); 0: never.
        Setting("catalog_rewrite_every_days", "IRIS_CATALOG_REWRITE_EVERY_DAYS", 7, _count(_MAX_KEEP)),
        # Read ahead, while the disk is idle, what a person opens next: the next
        # page of a grid, the neighbours of an opened item, the index every list
        # of a library reads once it opens (core/search/read_ahead.py).
        Setting("read_ahead", "IRIS_READ_AHEAD", "on", _choice("on", "off")),
        # Use an NVIDIA GPU when the installation can see one (core.ai.compute_device).
        Setting("gpu", "IRIS_GPU", "on", _choice("on", "off")),
        # Offered to devices by the pairing code, after the address the browser is using.
        Setting("pairing_addresses", "IRIS_PAIRING_ADDRESSES", "", _addresses),
        # Where AI runs: on this server at upload, on processing computers that
        # pull work (desktop/iris_ai_worker.py), automatically (computers first,
        # this server when none can; ADR 0003), or nowhere.
        Setting("ai_processing", "IRIS_AI_PROCESSING", _AI_DEFAULT, _choice("server", "worker", "auto", "off")),
        # In the automatic mode, the most threads the server's own AI may use
        # (0: half of this machine's cores).
        Setting("ai_server_threads", "IRIS_AI_SERVER_THREADS", 0, _count(256)),
        # No longer read: the server's models stay while memory is free and go
        # when it runs short (core/ai/model_host.idle_limit). Kept so a saved
        # value or the environment variable still validates and nothing breaks.
        Setting("ai_server_idle_minutes", "IRIS_AI_SERVER_IDLE_MINUTES", 10, _positive_int(24 * 60)),
        # Stop handing work to processing computers for now, keeping everything:
        # resuming continues where it stopped (ADR 0002, decision 3).
        Setting("ai_paused", "IRIS_AI_PAUSED", "off", _choice("on", "off")),
        # Accept AI results computed by members on their own computers, for
        # their own libraries, whatever the instance does itself (ADR 0002).
        Setting("ai_member_workers", "IRIS_AI_MEMBER_WORKERS", "on", _choice("on", "off")),
        # Also read text with Florence-2 (better on stylised text, slower).
        Setting("ai_florence_ocr", "IRIS_AI_FLORENCE_OCR", "on", _choice("on", "off")),
        # Describe images with Florence-2 (the caption search reads). Off, items
        # are processed without one and are not offered again for it.
        Setting("ai_captions", "IRIS_AI_CAPTIONS", "on", _choice("on", "off")),
        # A model libraries are being moved to, without a search outage.
        Setting("ai_model_next", "IRIS_MODEL_NEXT", "", _next_model),
        # The search model in this server's memory (core/model_host): loaded by
        # halves when a search needs it ("auto"), its text half loaded ahead too
        # ("always"), or never loaded ("off"). Both keep what is loaded while
        # memory is free and give it back when memory runs short.
        Setting("search_model", "IRIS_SEARCH_MODEL", "auto", _choice("auto", "always", "off")),
        # No longer read (see ai_server_idle_minutes): kept so saved values validate.
        Setting("search_model_idle_minutes", "IRIS_SEARCH_MODEL_IDLE_MINUTES", 10, _positive_int(24 * 60)),
        # The model that translates Iris's annotations into each account's
        # language (core/annotation_translation): MarianMT, small and fast, for
        # Portuguese, Spanish, French, Italian and Romanian; NLLB for about 200
        # languages, several times heavier.
        Setting("annotation_translator", "IRIS_ANNOTATION_TRANSLATOR", "marian", _choice("marian", "nllb")),
        # Search Iris's annotations by what they mean, not only by their words
        # (core/phrase_index): a 118 MB model, downloaded when turned on.
        Setting("annotation_synonyms", "IRIS_ANNOTATION_SYNONYMS", "off", _choice("on", "off")),
    )
}


@dataclass(frozen=True)
class Resolved:
    key: str
    value: object
    source: str  # "interface" | "env" | "default"
    env_value: object | None
    default: object


_ready_databases: set[tuple[str, int, int]] = set()
_ready_lock = threading.Lock()
_saved_generation = 0
_readers = threading.local()


def _db_identity(path: Path) -> tuple[str, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (str(path), stat.st_dev, stat.st_ino)


def _ensure_schema(path: Path) -> None:
    identity = _db_identity(path)
    if identity is not None and identity in _ready_databases:
        return
    ensure_users_schema(path)
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS instance_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL
                )
                """
            )
    finally:
        connection.close()
    identity = _db_identity(path)
    if identity is not None:
        with _ready_lock:
            _ready_databases.add(identity)


def _connect(path: Path) -> sqlite3.Connection:
    _ensure_schema(path)
    return sqlite3.connect(path)


def _reader(path: Path) -> tuple[sqlite3.Connection, tuple[str, int, int]]:
    _ensure_schema(path)
    identity = _db_identity(path)
    assert identity is not None
    cache: dict[tuple[str, int, int], sqlite3.Connection] = getattr(_readers, "connections", None) or {}
    _readers.connections = cache
    connection = cache.get(identity)
    if connection is None:
        for key in [key for key in cache if key[0] == str(path)]:
            cache.pop(key).close()
        connection = sqlite3.connect(path)
        cache[identity] = connection
    return connection, identity


def _saved(path: Path) -> dict[str, str]:
    connection, identity = _reader(path)
    data_version = int(connection.execute("PRAGMA data_version").fetchone()[0])
    saved_cache: dict[tuple[str, int, int], tuple[int, int, dict[str, str]]] = (
        getattr(_readers, "saved", None) or {}
    )
    _readers.saved = saved_cache
    cached = saved_cache.get(identity)
    if cached is not None and cached[0] == data_version and cached[1] == _saved_generation:
        return cached[2]
    rows = connection.execute("SELECT key, value FROM instance_settings").fetchall()
    result = {str(k): str(v) for k, v in rows}
    saved_cache[identity] = (data_version, _saved_generation, result)
    return result


def _env_value(setting: Setting) -> object | None:
    raw = os.environ.get(setting.env, "").strip()
    if not raw:
        return None
    try:
        return setting.parse(raw)
    except SettingError:
        # An invalid .env value is reported where it is consumed (startup);
        # here it simply does not count as a source.
        return None


def resolve_all(path: Path) -> dict[str, Resolved]:
    saved = _saved(path)
    resolved: dict[str, Resolved] = {}
    for key, setting in SETTINGS.items():
        env_value = _env_value(setting)
        value, source = setting.default, "default"
        if env_value is not None:
            value, source = env_value, "env"
        if key in saved:
            try:
                value, source = setting.parse(saved[key]), "interface"
            except SettingError:
                pass  # a stale stored value never blocks startup
        resolved[key] = Resolved(key, value, source, env_value, setting.default)
    return resolved


def parse(key: str, raw: object) -> object:
    setting = SETTINGS.get(key)
    if setting is None:
        raise SettingError(f"configuração desconhecida: {key}")
    return setting.parse(str(raw))


def save(path: Path, values: dict[str, object], actor_id: int) -> None:
    """Store already-validated values, all or nothing."""
    global _saved_generation
    connection = _connect(path)
    try:
        with connection:
            connection.executemany(
                """
                INSERT INTO instance_settings (key, value, updated_at, updated_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                    updated_at = excluded.updated_at, updated_by = excluded.updated_by
                """,
                [(key, str(value), now_iso(), actor_id) for key, value in values.items()],
            )
        _saved_generation += 1
    finally:
        connection.close()


def reset(path: Path, key: str) -> None:
    global _saved_generation
    if key not in SETTINGS:
        raise SettingError(f"configuração desconhecida: {key}")
    connection = _connect(path)
    try:
        with connection:
            connection.execute("DELETE FROM instance_settings WHERE key = ?", (key,))
        _saved_generation += 1
    finally:
        connection.close()


@dataclass(frozen=True)
class SpaceStoragePolicy:
    report: StorageReport
    storage: SpaceStorage
    warning: str | None  # a saved choice that could not be honoured


def space_storage_policy(path: Path, spaces_dir: Path) -> SpaceStoragePolicy:
    """Effective shared-space storage, honouring interface > .env > default.

    A bad ``.env`` is the installer's mistake and stops the server
    (:class:`StorageConfigError`). A saved interface choice that stopped
    working -- data moved to a disk without reflinks, say -- must not lock the
    administrator out of the page that fixes it, so it degrades to ``auto``
    and the reason is shown there.
    """
    raw_env = os.environ.get("IRIS_SPACE_STORAGE", "").strip()
    if raw_env:
        try:
            _strategy(raw_env)  # a typo in .env is always fatal
        except SettingError as exc:
            raise fs_clone.StorageConfigError(f"IRIS_SPACE_STORAGE={raw_env!r}: {exc}") from exc
    settings = resolve_all(path)
    chosen = settings["space_storage"]
    warning = None
    try:
        report = fs_clone.resolve(str(chosen.value), spaces_dir)
    except fs_clone.StorageConfigError as exc:
        if chosen.source != "interface":
            raise
        warning = f"{chosen.value}: {exc}"
        report = fs_clone.resolve("auto", spaces_dir)
    storage = SpaceStorage(
        strategy=report.strategy,
        quota_bytes=int(settings["space_quota_bytes"].value),
        trash_days=int(settings["space_trash_days"].value),
    )
    return SpaceStoragePolicy(report, storage, warning)


def gpu_allowed(path: Path) -> bool:
    return resolve_all(path)["gpu"].value == "on"


@dataclass(frozen=True)
class AiSettings:
    mode: str  # "server" | "worker" | "auto" | "off"
    florence_ocr: bool
    model_next: str
    captions: bool = True
    paused: bool = False
    member_workers: bool = True
    server_threads: int = 0
    server_idle_minutes: int = 10  # not read: models go when memory is short (model_host.idle_limit)
    search_model: str = "auto"
    search_model_idle_minutes: int = 10  # not read, as above
    annotation_translator: str = "marian"
    annotation_synonyms: str = "off"


def ai_settings(path: Path) -> AiSettings:
    resolved = resolve_all(path)
    return AiSettings(
        mode=str(resolved["ai_processing"].value),
        florence_ocr=resolved["ai_florence_ocr"].value == "on",
        model_next=str(resolved["ai_model_next"].value),
        captions=resolved["ai_captions"].value == "on",
        paused=resolved["ai_paused"].value == "on",
        member_workers=resolved["ai_member_workers"].value == "on",
        server_threads=int(resolved["ai_server_threads"].value),
        server_idle_minutes=int(resolved["ai_server_idle_minutes"].value),
        search_model=str(resolved["search_model"].value),
        search_model_idle_minutes=int(resolved["search_model_idle_minutes"].value),
        annotation_translator=str(resolved["annotation_translator"].value),
        annotation_synonyms=str(resolved["annotation_synonyms"].value),
    )
