"""Iris FastAPI application.

Serves the SPA shell and a REST JSON API consumed by vanilla JavaScript modules.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime as dt
import hashlib
import io
import itertools
import json
import logging
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any

import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES
from starlette.middleware.sessions import SessionMiddleware

# Ensure core/ is importable
sys.path.insert(0, str(Path(__file__).parent))

from core.accounts import pairing, server_identity, session_cookie
from core.accounts.auth import load_or_create_secret
from core.accounts.device_tokens import read_access_token
from core.accounts.users_db import (
    IrisUser,
    get_user_by_id,
    has_users,
    list_users,
    recently_active_user_ids,
    resolve_device_session,
    touch_device,
    user_ai_enabled,
    user_ai_paused,
    user_annotation_language,
)
from core.accounts.web_sessions import resolve_web_session
from core.ai import (
    ai_dispatch,
    ai_fallback,
    ai_jobs,
    ai_pipeline,
    ai_policy,
    compute_device,
    gpu_runtime,
    memory_release,
    model_host,
    model_migration,
    model_process,
)
from core.ai.embedding_models import is_siglip, resolve_embedding_model
from core.catalog import catalog_layout, catalog_views, equivalence_graph, space_catalog
from core.catalog.api_models import (
    CollectionFromSuggestionOut,
    FilesystemOut,
    HealthOut,
    ImportReviewOut,
    ImportStartedOut,
    ImportStatusOut,
    ImportSuggestionsOut,
    OkOut,
    ServerInfoOut,
)
from core.catalog.db_manager import CollectionNameTaken
from core.catalog.indexer_db import init_db, needs_rebuild
from core.catalog.record_catalog import (
    IdPositions,
    RecordCatalog,
    prefetch_page,
    records_by_ids,
    short_column_reads,
    word_index_reads,
)
from core.catalog.sqlite_write_registry import SQLiteWriteCoordinatorRegistry
from core.features import face_thumbnails, favorites
from core.features import faces as faces_mod
from core.features.concepts import ConceptNameTaken
from core.features.web_enrichment import (
    create_web_enrichment_tables,
)
from core.imaging import thumbnail_relay
from core.imaging.thumbnail_pack import HEADER, ThumbnailPack, key_bytes, open_pack, pack_file
from core.indexing import import_review
from core.indexing.ingest_policy import IngestPolicy
from core.instance import (
    app_config,
    compat,
    first_setup,
    instance_lock,
    instance_settings,
    perf_probe,
)
from core.instance.observability import client_kind, configure_logging, request_path
from core.instance.perf import dump, trace
from core.instance.polite import PressureGate, make_current_thread_polite
from core.instance.updates import AppReleaseChecker, UpdateChecker
from core.library import backup as backup_mod
from core.library import library_trash
from core.library.backup_scheduler import BackupService
from core.library.file_durability import FileDurabilityService
from core.library.file_ops import move_to_trash
from core.library.instance_backup import iris_version
from core.search import (
    annotation_translation,
    phrase_encoder,
    phrase_index,
    read_ahead,
    vector_sidecar,
)
from core.search.backend import create_backend
from core.search.backend_registry import BackendRegistry, cache_size_from
from core.search.search_backend import SearchBackend
from core.search.search_engine import (
    DEFAULT_MODEL,
    LOW_RESOURCE_MODEL,
    VIDEO_EXTENSIONS,
    media_kind,
    media_type_extensions,
    queries_may_leave_the_machine,
)
from core.search.search_types import IndexRecord, SearchOptions, SearchResult
from core.sync.sync_upload_service import SyncUploadService
from core.sync.upload_processing_workers import UploadProcessingWorkers
from routers.admin import router as admin_router
from routers.ai_jobs import router as ai_jobs_router
from routers.ai_settings import router as ai_settings_router
from routers.app_release import router as app_release_router
from routers.auth import router as auth_router
from routers.backup import BackupRouteOperations
from routers.backup import router as backup_router
from routers.collections import CollectionRouteOperations
from routers.collections import router as collections_router
from routers.concepts import ConceptRouteOperations
from routers.concepts import router as concepts_router
from routers.duplicates import DuplicatesRouteOperations
from routers.duplicates import router as duplicates_router
from routers.enrichment import EnrichmentRouteOperations
from routers.enrichment import router as enrichment_router
from routers.pairing import router as pairing_router
from routers.persons import PersonRouteOperations
from routers.persons import router as persons_router
from routers.records import RecordRouteOperations
from routers.records import filter_ids as _filter_ids
from routers.records import keep_mask as _keep_mask
from routers.records import narrowed as _narrowed
from routers.records import router as records_router
from routers.search import SearchRouteOperations
from routers.search import router as search_router
from routers.setup import router as setup_router
from routers.spaces import router as spaces_router
from routers.sync import router as sync_router
from routers.trash import TrashRouteOperations
from routers.trash import router as trash_router

# ── Constants ─────────────────────────────────────────────────────────────────
configure_logging()
logger = logging.getLogger("iris")

_DATA_DIR = Path(os.environ.get("IRIS_DATA_DIR", "data"))
_THUMB_DIR = _DATA_DIR / "thumbnails"
# The settings live beside the rest of this server's data, not in ./data of
# whatever directory the process was started from.
app_config.CONFIG_PATH = _DATA_DIR / "iris_settings.json"


def _default_db_path() -> str:
    """Resolve the default catalog path.

    Iris-branded name going forward, but if only the legacy ``meme_compass`` catalog
    exists we keep using it so the rebrand never orphans an existing library.
    """
    env = os.environ.get("IRIS_DB")
    if env:
        return env
    iris = str(_DATA_DIR / "iris_v1.db")
    legacy = str(_DATA_DIR / "meme_compass_full_v1.db")
    if not os.path.exists(iris) and os.path.exists(legacy):
        return legacy
    return iris


_DEFAULT_DB = _default_db_path()
_MEDIA_ROOT = os.environ.get("IRIS_MEDIA_ROOT", "media")
_LOAD_MODEL = os.environ.get("IRIS_LOAD_MODEL", "1").lower() not in {"0", "false", "no"}
_USERS_DB = _DATA_DIR / "users.db"


def _positive_env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


# Defaults deliberately fit a household's high-resolution photo/video imports,
# while still stopping a single request from exhausting the host by accident.
_MAX_UPLOAD_BYTES = _positive_env_int("IRIS_MAX_UPLOAD_BYTES", 32 * 1024**3)
_MAX_UPLOAD_FILES = _positive_env_int("IRIS_MAX_UPLOAD_FILES", 10_000)
_ACCOUNT_QUOTA_BYTES = _positive_env_int("IRIS_ACCOUNT_QUOTA_BYTES", 10 * 1024**4)
_MAX_IMAGE_PIXELS = _positive_env_int("IRIS_MAX_IMAGE_PIXELS", 500_000_000)
_MAX_REQUEST_BYTES = _positive_env_int("IRIS_MAX_REQUEST_BYTES", 64 * 1024**3)
_MAX_SEARCH_TOP_K = _positive_env_int("IRIS_MAX_SEARCH_TOP_K", 1_000)
_MAX_SEARCH_CANDIDATES = _positive_env_int("IRIS_MAX_SEARCH_CANDIDATES", 20_000)

# Request-local state is deliberately separate from the legacy globals below. A
# library backend must never be selected by a process-wide mutable variable when
# multiple authenticated requests are executing concurrently.
_request_backend: contextvars.ContextVar[SearchBackend | None] = contextvars.ContextVar(
    "iris_request_backend", default=None
)
_request_user: contextvars.ContextVar[IrisUser | None] = contextvars.ContextVar(
    "iris_request_user", default=None
)
# Who is browsing, for read-ahead to keep one guess per person (core/read_ahead):
# the paired device (a phone, or a browser's session) or, without one, the address.
_request_device: contextvars.ContextVar[object] = contextvars.ContextVar(
    "iris_request_device", default=None
)
_request_client: contextvars.ContextVar[str] = contextvars.ContextVar(
    "iris_request_client", default=""
)


def _search_worker_count() -> int:
    """Searches run at once: one per CPU, unless ``IRIS_SEARCH_WORKERS`` sets another number.

    A search spends much of its time waiting (for the model's process, which
    encodes the texts that arrive together in one call, and for the disk), and
    its products already use every core; fewer workers than CPUs made
    concurrent searches queue behind each other while the machine idled.
    """
    try:
        configured = int(os.environ.get("IRIS_SEARCH_WORKERS") or 0)
    except ValueError:
        configured = 0
    cpus = os.cpu_count() or 1
    return max(1, configured or cpus)


class _LazyThreadPoolExecutor(Executor):
    """ThreadPoolExecutor created on first submit and safely reusable after shutdown.

    ``lifespan()`` shuts down ``_search_executor`` when the app stops so threads do
    not outlive the server. Re-creating the pool lazily on the next submit keeps
    the same ``Executor`` handle working if the app object serves again in-process
    (for example across tests in the same worker).
    """

    def __init__(self, factory: Callable[[], ThreadPoolExecutor]) -> None:
        self._factory = factory
        self._lock = threading.Lock()
        self._pool: ThreadPoolExecutor | None = None

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        with self._lock:
            if self._pool is None:
                self._pool = self._factory()
            return self._pool.submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=cancel_futures)


_search_executor = _LazyThreadPoolExecutor(
    lambda: ThreadPoolExecutor(
        max_workers=_search_worker_count(), thread_name_prefix="iris-search"
    )
)
# Searches by words read the full-text index and a page of items: mostly
# waits for the disk, so several at once cost the machine little.
_word_search_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="iris-word-search")

# ── Backend singleton ─────────────────────────────────────────────────────────
_backend: SearchBackend | None = None
_backend_lock = threading.RLock()
_active_config: dict[str, Any] = {
    "db_path": _DEFAULT_DB,
    "media_root": _MEDIA_ROOT,
    "model_name": resolve_embedding_model(),
    "load_model": _LOAD_MODEL,
}
_import_job: dict[str, Any] = {
    "id": None,
    "status": "idle",
    "done": 0,
    "total": 0,
    "imported": 0,
    "quarantined": 0,
    "current": "",
    "message": "",
    "started_at": None,
    "finished_at": None,
}

# "Import anyway" queue: per-item clicks from the review panel accumulate here and a
# single worker drains them in coalesced batches. Lets the user click through many
# items without waiting for one import to finish (no more 409 between clicks).
_forced_queue: list[str] = []
_forced_lock = threading.Lock()
_forced_worker_running = False

# View-level memoization. Records are immutable between backend reloads, so the
# expensive part of /api/records — sorting the whole library — is cached per
# (sort_by, sort_asc). Filters (media type / collection / concept) stay live on
# each request so membership changes are never served stale. Cleared on reload.
# Gallery sorting used to pin a second full catalogue of IndexRecord objects in
# memory for every sort order.  Positions are enough to preserve the ordering;
# materialise records only for the requested page.
#
# Each of these follows the catalogue (core/catalog_views): after a catch-up
# only the items that came in or changed are worked out, not the whole library.
_sorted_records_cache = catalog_views.followed_order(
    lambda records, positions, sort_by: _order_keys(records, positions, sort_by)
)
# /api/info missing-file scan is one stat per item: done once, then only for new items.
_missing_count_cache = catalog_views.followed_labels(
    lambda records, positions: _missing_labels(records, positions)
)
# db_id -> catalogue position. Looking a record up by database id used to walk
# the whole library, and several callers did it once per item, turning a page
# of results into a full scan per row. Keep positions rather than IndexRecord
# instances: the engine's catalogue is intentionally columnar and materialises
# a record only for the item being handled.
_record_positions_by_db_id_cache: dict[str, Mapping[int, int]] = {}
# The records those positions index, as get_all_records handed them out.
_record_sequence_cache: dict[str, Sequence[IndexRecord]] = {}
# Paths /media/ is allowed to serve. Rebuilding this per request cost one
# Path.resolve() syscall per record — measured at 330 ms for a 17k library, paid
# on the event loop, on every single original the gallery opened.
_allowed_media_paths_cache = catalog_views.followed_array(
    lambda records, positions: _media_path_hashes(records, positions), np.int64, 0
)
# Extension histogram for /api/info, which the sidebar polls.
_extension_counts_cache = catalog_views.followed_labels(
    lambda records, positions: _extension_labels(records, positions)
)
# Fingerprint coverage per detector: one grouped scan, then only the items that changed.
_fingerprint_coverage_cache = catalog_views.followed_labels(
    lambda records, positions, conn: _phash_labels(records, positions, conn)
)
_FOLLOWED_VIEWS = (
    _sorted_records_cache,
    _missing_count_cache,
    _allowed_media_paths_cache,
    _extension_counts_cache,
    _fingerprint_coverage_cache,
)


_filtered_media_type_cache: dict[tuple[Any, ...], Sequence[int]] = {}
_FILTERED_MEDIA_TYPE_MAX = 32


def _invalidate_view_caches() -> None:
    from core.search import search_filters
    from routers import records as records_module

    _record_positions_by_db_id_cache.clear()
    _record_sequence_cache.clear()
    _filtered_media_type_cache.clear()
    search_filters.invalidate_facets_cache()
    records_module.invalidate_smart_albums_cache()
    for view in _FOLLOWED_VIEWS:
        view.drop()


def _invalidate_view_caches_for(db_path: Path | str) -> None:
    """Drops one library's view caches when its backend is replaced.

    Each backend has its own keys (its generation) and each catalogue state
    its own token, so nothing stale is served; this only lets go of what the
    replaced backend computed. A catch-up keeps the backend and its views,
    which follow the new state.
    """
    prefix = f"{db_path}#"

    def of_library(key) -> bool:
        return str(key[0] if isinstance(key, tuple) else key).startswith(prefix)

    for key in [key for key in _record_positions_by_db_id_cache if of_library(key)]:
        _record_positions_by_db_id_cache.pop(key, None)
        _record_sequence_cache.pop(key, None)
    for view in _FOLLOWED_VIEWS:
        view.drop(of_library)


def _library_opened(db_path: Path | str) -> None:
    """A backend was built for this library: drop what the last one computed, read its short index.

    The index every list reads a page per item of (paths and hashes) is brought
    into the page cache in order, once, in the gaps between requests. So are the
    word index and the vectors, when the search model is kept ready: the first search waits for
    none of them. Asked for first, they are read last (the newest goes ahead).
    """
    _invalidate_view_caches_for(db_path)
    if _LOAD_MODEL and model_host.policy().mode == "always":
        _warm_vectors_of(db_path)
        _read_word_index(db_path)
    _read_short_columns(db_path)


def _read_word_index(db_path: Path | str) -> None:
    """Bring the index a search looks its words up in into the page cache, in the gaps between requests."""
    _read_ahead.schedule(
        ("word index", str(db_path)),
        lambda: map(read_ahead.Call, word_index_reads(db_path)),
        budget=1,  # bounded by itself, as the short columns are
        patient=True,
    )


def _read_short_columns(db_path: Path | str) -> None:
    """Bring the index every list reads into the page cache, in the gaps between requests."""
    _read_ahead.schedule(
        ("short columns", str(db_path)),
        lambda: map(read_ahead.Call, short_column_reads(db_path)),
        budget=1,  # its pieces are not counted in bytes: it bounds itself
        patient=True,
    )


_backend_generations = itertools.count(1)
_backend_generation_lock = threading.Lock()


def _backend_cache_key(backend: SearchBackend) -> str:
    """The view-cache key of one backend's current catalogue state (see _backend_base_key)."""
    engine = getattr(backend, "engine", None)
    version = getattr(getattr(engine, "records", None), "version", None)
    return f"{_backend_base_key(backend)}.{version}"


def _backend_base_key(backend: SearchBackend) -> str:
    """The view-cache key of one backend instance: its database and its generation.

    A path alone is not enough. A request still holding the backend that was
    just replaced can finish after the invalidation and store the old
    catalogue's positions again; keyed by path, the new backend would read
    them and miss everything added since. Each backend gets its own
    generation, so results computed from one are never served for another.
    """
    engine = getattr(backend, "engine", None)
    db_path = str(getattr(engine, "db_path", "") or id(backend))
    generation = getattr(backend, "_iris_view_cache_generation", None)
    if generation is None:
        with _backend_generation_lock:
            generation = getattr(backend, "_iris_view_cache_generation", None)
            if generation is None:
                generation = next(_backend_generations)
                backend._iris_view_cache_generation = generation
    # A catalogue followed in place (IrisEngine.catch_up) keeps its backend;
    # the followed views tell its states apart by their change numbers.
    return f"{db_path}#{generation}"


def _fingerprint_coverage(backend: SearchBackend) -> dict[str, Any]:
    """How much of the library each detector can actually see.

    Detector quality and metadata coverage are different things, and only one of
    them was ever reported. perceptual_hash is an additive column with no
    backfill, so on a real catalogue 79% of rows were null and the duplicate
    finder was reading a fifth of the library while answering "460 groups" with
    no hint that the other four fifths were never examined.

    Split three ways on purpose, because the column already carries three
    meanings: a value, an empty string for "examined, no hash possible" (solid
    colours, blank screens), and null for "never examined".
    """
    engine = getattr(backend, "engine", None)
    if engine is None:
        return {}
    try:
        conn = engine.db.get_connection()
        records = getattr(engine, "records", None)
        if isinstance(records, RecordCatalog):
            counts = _fingerprint_coverage_cache.get(_backend_base_key(backend), records, conn).counts
        else:
            counts = dict(
                conn.execute(f"SELECT {_PHASH_STATE_SQL}, COUNT(*) FROM media GROUP BY 1").fetchall()  # noqa: S608
            )
        # Read inside the guard on purpose: a backend that answers something
        # unexpected must degrade to "no coverage reported", never take down the
        # endpoint that the sidebar polls.
        evaluated, unavailable, pending = (
            int(counts.get(state, 0)) for state in ("evaluated", "unavailable", "pending")
        )
    except Exception:
        return {}
    total = evaluated + unavailable + pending
    return {
        "total": total,
        "phash": {
            "evaluated": evaluated,
            "unavailable": unavailable,
            "pending": pending,
            "ratio": round(evaluated / total, 4) if total else 0.0,
        },
    }


_PHASH_STATE_SQL = (
    "CASE WHEN perceptual_hash IS NULL THEN 'pending'"
    " WHEN perceptual_hash = '' THEN 'unavailable' ELSE 'evaluated' END"
)


def _phash_labels(records, positions: np.ndarray, conn) -> list[str | None]:
    """Each position's perceptual-hash state, read from the catalogue's rows."""
    records = _unwrapped(records)
    if isinstance(records, RecordCatalog):
        ids = records.columns.db_id[positions].tolist()
    else:
        ids = [records[p].db_id for p in positions.tolist()]
    state: dict[int, str] = {}
    known = [int(i) for i in ids if i]
    low, high = (min(known), max(known)) if known else (0, -1)
    if known and high - low < 2 * len(known):
        # A run of the catalogue (kept in id order) is one range read.
        query = f"SELECT id, {_PHASH_STATE_SQL} FROM media WHERE id BETWEEN ? AND ?"  # noqa: S608
        state = {int(i): label for i, label in conn.execute(query, (low, high))}
    else:
        for start in range(0, len(ids), 500):
            chunk = [int(i) for i in ids[start : start + 500] if i]
            marks = ",".join("?" * len(chunk))
            query = f"SELECT id, {_PHASH_STATE_SQL} FROM media WHERE id IN ({marks})"  # noqa: S608
            state.update((int(i), label) for i, label in conn.execute(query, chunk))
    return [state.get(int(i)) if i else None for i in ids]


class _BackendRecords(Sequence):
    """The records of a backend without a followed catalogue, asked for only when needed.

    Such a backend's records do not change: it is replaced instead, and the
    view caches are keyed by backend.
    """

    def __init__(self, backend: SearchBackend) -> None:
        self._backend = backend
        self._records: Sequence[IndexRecord] | None = None
        self.view_token = ("backend", id(backend))

    def _all(self) -> Sequence[IndexRecord]:
        if self._records is None:
            self._records = self._backend.get_all_records()
        return self._records

    @property
    def records(self) -> Sequence[IndexRecord]:
        return self._all()

    def __len__(self) -> int:
        return len(self._all())

    def __getitem__(self, index):
        return self._all()[index]


def _catalogue(backend: SearchBackend):
    """The backend's catalogue state, read from its engine without asking for every record."""
    records = getattr(getattr(backend, "engine", None), "records", None)
    return records if isinstance(records, RecordCatalog) else _BackendRecords(backend)


def _unwrapped(records):
    """The records behind a :class:`_BackendRecords`, so a catalogue's columns are read as such."""
    return records.records if isinstance(records, _BackendRecords) else records


def _extension_counts(backend: SearchBackend) -> dict[str, int]:
    """Extension histogram for /api/info, following the catalogue.

    The sidebar polls this endpoint. Worked out once for the whole library,
    then only for the items each catch-up brings in (core/catalog_views).
    """
    return _extension_counts_cache.get(_backend_base_key(backend), _catalogue(backend)).counts


def _extension_labels(records, positions: np.ndarray) -> list[str]:
    labels = []
    for name in _names_at(records, positions):
        extension = os.path.splitext(name)[1].lower()
        # Path.suffix, which this replaced (it costs a Path per item), has none for "name."
        extension = extension if extension != "." else ""
        labels.append(extension or "(sem extensão)")
    return labels


def _names_at(records, positions: np.ndarray) -> list[str]:
    """The file names at these catalogue positions, from the resident column when there is one."""
    records = _unwrapped(records)
    if isinstance(records, RecordCatalog):
        names = records.columns.arquivo
        return [str(names[position]) for position in positions.tolist()]
    return [records[position].arquivo for position in positions.tolist()]


def _paths_at(records, positions: np.ndarray) -> Iterator[str | None]:
    """The paths at these positions, one at a time and not kept by the catalogue.

    Callers pass over many items once (missing files, the /media/ allow-list);
    keeping every path they found cost a string per item for good.
    """
    records = _unwrapped(records)
    if isinstance(records, RecordCatalog):
        paths = records.columns.resolved_path
        path_at = getattr(paths, "peek", paths.__getitem__)
        return (path_at(position) for position in positions.tolist())
    return (records[position].resolved_path for position in positions.tolist())


def _media_path_key(path: str, cwd: str) -> str:
    """The form a path takes in the /media/ allow-list: absolute and normalised.

    Pure string work. The list used to hold ``Path(p).resolve()`` of every
    record, which is one lstat per path component per record: seconds for a
    library of tens of thousands of items with a warm cache, and much longer
    on a cold disk. It ran on the event loop, on the first
    original opened after any library change -- every sync batch -- so it
    froze every other request with it.
    """
    return os.path.normpath(os.path.join(cwd, path))


class _MediaAllowList:
    """The paths /media/ may serve, for ``in``: one number per item, the paths read when asked.

    Holding every item's path as a string cost about 200 bytes per item;
    each item keeps a hash of its path instead, and a request's path is
    compared exactly with the paths of the few items whose hash matches.
    """

    def __init__(self, records, hashes: np.ndarray) -> None:
        self._records = records
        self._hashes = hashes

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        candidates = np.flatnonzero(self._hashes == _media_path_hash(key))
        if not len(candidates):
            return False
        cwd = os.getcwd()
        return any(path and _media_path_key(path, cwd) == key for path in _paths_at(self._records, candidates))

    def __len__(self) -> int:
        return int(np.count_nonzero(self._hashes))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _MediaAllowList):
            return NotImplemented
        return bool(np.array_equal(self._hashes, other._hashes))

    __hash__ = None  # type: ignore[assignment]


def _media_path_hash(key: str) -> int:
    """A non-zero number for a path key (0 stands for an item without a path)."""
    return hash(key) or 1


def _allowed_media_paths() -> _MediaAllowList:
    """The originals /media/ may serve (a container of path keys), following the catalogue.

    The check itself is a security boundary -- it is what stops the route from
    serving any file on disk -- so it stays exact: a request must name, after
    normalisation, a path the catalogue holds. It does not touch the disk to
    build (see ``_media_path_key``), and after a catch-up only the paths of
    the items that came in or changed are worked out; those of the items that
    left are no longer allowed.
    """
    backend = _get_backend()
    records = _catalogue(backend)
    return _MediaAllowList(records, _allowed_media_paths_cache.get(_backend_base_key(backend), records))


def _media_path_hashes(records, positions: np.ndarray) -> list[int]:
    cwd = os.getcwd()
    return [_media_path_hash(_media_path_key(path, cwd)) if path else 0 for path in _paths_at(records, positions)]


def _catalogue_names(key: str) -> bool:
    """Whether the catalogue holds an item whose file is ``key`` (see :func:`_allowed_media_paths`).

    The items that could name it are found by the indexes on the stored paths,
    and each one's path is then compared exactly. Working out every item's path
    instead looks for every file of the library on disk: tens of seconds on a
    hard disk, for the first photo opened after a start.
    """
    backend = _get_backend()
    records = _catalogue(backend)
    if isinstance(records, RecordCatalog):
        paths = records.columns.resolved_path
        cwd = os.getcwd()
        for position in records.id_positions.positions(backend.engine.ids_storing_path(key)).tolist():
            if position >= 0 and (path := paths[position]) and _media_path_key(path, cwd) == key:
                return True
        # Only a path stored in some unusual spelling is left for the whole
        # list, and only for a file that is there to be served.
        if not os.path.exists(key):
            return False
    return key in _allowed_media_paths()


def _media_request_path(file_path: str) -> str | None:
    """The catalogued path a /media/ request names, or None.

    A request that only names a catalogued file after ``.``/``..`` or doubled
    slashes are collapsed is refused: normalisation is string-level, and with a
    symlinked directory ``a/link/../b`` is not the file ``a/b`` names.
    """
    raw = "/" + file_path
    normalised = os.path.normpath(raw)
    if normalised != raw or not _catalogue_names(normalised):
        return None
    return normalised


def _record_positions_by_db_id() -> Mapping[int, int]:
    """Database id -> position, for a backend whose catalogue the engine does not hold.

    A followed catalogue finds an id by binary search (RecordCatalog.id_positions);
    this indexes, once per backend load, what ``get_all_records`` hands out.
    Positions, not records: a catalogue materialises only the item asked for.
    """
    backend = _get_backend()
    key = _backend_cache_key(backend)
    cached = _record_positions_by_db_id_cache.get(key)
    if cached is None:
        records = backend.get_all_records()
        if isinstance(records, RecordCatalog):
            cached = records.id_positions
        else:
            cached = {
                record.db_id: position
                for position, record in enumerate(records)
                if record.db_id is not None
            }
        _record_positions_by_db_id_cache[key] = cached
        _record_sequence_cache[key] = records
    return cached


def _record_for_db_id(db_id: int) -> IndexRecord | None:
    """Materialise the one catalogue record identified by ``db_id``."""
    records = _catalogue(_get_backend())
    if isinstance(records, RecordCatalog):
        return records_by_ids(records, (db_id,)).get(int(db_id))
    position = _record_positions_by_db_id().get(db_id)
    if position is None:
        return None
    held = _record_sequence_cache.get(_backend_cache_key(_get_backend()))
    return held[position] if held is not None else _get_backend().get_record(position)


@contextmanager
def _import_db():
    """Short-lived connection to the active DB for import_jobs / import_review ops."""
    engine = getattr(_get_backend(), "engine", None)
    db_path = getattr(engine, "db_path", None)
    conn = sqlite3.connect(str(db_path if db_path else _active_config["db_path"]))
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _get_backend() -> SearchBackend:
    request_backend = _request_backend.get()
    if request_backend is not None:
        return request_backend
    if _backend is None:
        raise HTTPException(503, "Backend not initialised yet")
    return _backend


def _current_user() -> IrisUser | None:
    return _request_user.get()


def _multiuser_enabled() -> bool:
    return bool(getattr(app.state, "multiuser_enabled", False)) if "app" in globals() else False


def _setup_required() -> bool:
    return bool(getattr(app.state, "setup_required", False)) if "app" in globals() else False


def _thumbnail_dir() -> Path:
    user = _current_user()
    if user is None:
        return _THUMB_DIR
    return user.db_path.parent / "thumbnails"


async def _write_upload_limited(upload: UploadFile, destination: Path, remaining_bytes: int) -> int:
    """Persist one upload with a per-file and per-library budget."""
    written = 0
    try:
        with destination.open("wb") as output:
            while chunk := await upload.read(1024 * 1024):
                written += len(chunk)
                if written > _MAX_UPLOAD_BYTES or written > remaining_bytes:
                    raise HTTPException(413, "Upload excede o limite configurado da biblioteca")
                output.write(chunk)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return written


def _enforce_uploaded_file_size(upload: UploadFile) -> None:
    position = upload.file.tell()
    upload.file.seek(0, os.SEEK_END)
    size = upload.file.tell()
    upload.file.seek(position)
    if size > _MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Arquivo excede o limite configurado")


def _open_uploaded_image(upload: UploadFile):
    """Decode an image only after bounding decompression work and dimensions."""
    from PIL import Image

    try:
        _enforce_uploaded_file_size(upload)
        upload.file.seek(0)
        Image.MAX_IMAGE_PIXELS = _MAX_IMAGE_PIXELS
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(upload.file)
            if image.width * image.height > _MAX_IMAGE_PIXELS:
                raise HTTPException(413, "Imagem excede o limite de pixels configurado")
            return image.convert("RGB")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Não foi possível abrir a imagem: {exc}") from exc


def _require_admin() -> IrisUser | None:
    """Require an Iris administrator only after multi-user mode is bootstrapped."""
    if not _multiuser_enabled():
        return None
    user = _current_user()
    if user is None or not user.is_admin:
        raise HTTPException(403, "Apenas administradores podem executar esta ação")
    return user


def _reload_backend(config: dict[str, Any] | None = None) -> SearchBackend:
    global _backend
    previous_config = dict(_active_config)
    if config:
        _active_config.update(config)
    try:
        with _backend_lock:
            # Ensure the full core schema (media/collections/concepts/…) exists
            # before opening the backend. Without this, launching the server on a
            # fresh DB (before any indexing) leaves it without a `media` table,
            # which crashes the engine on the next start. init_db is idempotent.
            db_path = Path(_active_config["db_path"])
            if needs_rebuild(db_path):
                # Renaming the item table or moving its vectors out leaves a
                # catalogue an older Iris cannot read: keep the way back, when
                # backups are on.
                maybe_auto_snapshot("before-catalog-migration")
            init_db(db_path).close()
            backend = create_backend(
                db_path=str(_active_config["db_path"]),
                media_root=str(_active_config["media_root"]),
                model_name=str(_active_config["model_name"]),
                load_model=bool(_active_config["load_model"]),
            )
            _ensure_web_enrichment_tables(backend)
            favorites.forget(db_path)
            _backend = backend
            _invalidate_view_caches()
            return backend
    except Exception:
        _active_config.clear()
        _active_config.update(previous_config)
        raise


def _available_databases() -> list[str]:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    return sorted(
        (path.as_posix() for path in _DATA_DIR.rglob("*.db")),
        reverse=True,
    )


def _backend_connection(backend: SearchBackend | None = None):
    backend = backend or _get_backend()
    engine = getattr(backend, "engine", None)
    if engine is None:
        raise HTTPException(503, "Backend local indisponível para enriquecimento web")
    return engine.db.get_connection()


def _ensure_web_enrichment_tables(backend: SearchBackend | None = None) -> None:
    try:
        conn = _backend_connection(backend)
    except HTTPException:
        return
    create_web_enrichment_tables(conn)
    engine = getattr(backend or _get_backend(), "engine", None)
    if engine is not None:
        engine.db.invalidate_table_cache()


def _refresh_backend_metadata() -> None:
    """Apply what changed in the catalogue to the running backend: only those items."""
    backend = _get_backend()
    engine = getattr(backend, "engine", None)
    if engine is None:
        return
    engine.db.invalidate_table_cache()
    # The views follow the new catalogue state themselves (core/catalog_views).
    engine.catch_up()


def _open_folder_in_file_manager(path: Path) -> None:
    if sys.platform.startswith("darwin"):
        subprocess.Popen(["open", str(path)])
        return
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
        return
    subprocess.Popen(["xdg-open", str(path)])


# ── Lifespan ──────────────────────────────────────────────────────────────────


def _ai_job_models(user: IrisUser) -> tuple[str, str]:
    """(model the library's items are produced in, migration target or "")."""
    target = model_migration.migration_target(user.db_path, user.model_name)
    return target or model_migration.library_model(user.db_path, user.model_name), target


def _build_ai_fallback(app: FastAPI) -> ai_fallback.ServerFallback:
    """The server's own consumer of the AI queue: in the automatic mode, what no
    computer takes (ADR 0003); in the server mode, everything."""
    dispatcher: ai_dispatch.Dispatcher = app.state.ai_dispatch
    # In a process of its own: letting the models go ends it (core/ai/model_process).
    pipeline = ai_pipeline.PipelineProcess()
    device = ai_jobs.SERVER_DEVICE

    def connect(user: IrisUser) -> sqlite3.Connection:
        conn = sqlite3.connect(user.db_path, timeout=30)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def libraries() -> list[ai_fallback.Library]:
        return [ai_fallback.Library(user.id, user) for user in list_users(_USERS_DB)
                if ai_policy.server_fallback(_USERS_DB, user, _LOAD_MODEL)]

    def claim(user: IrisUser) -> dict | None:
        model, target = _ai_job_models(user)
        captions = instance_settings.ai_settings(_USERS_DB).captions
        with closing(connect(user)) as conn:
            jobs = ai_jobs.claim(conn, device, 1, target=target, captions=captions, faces=True)
        if not jobs:
            return None
        job = jobs[0]
        return {"id": f"{user.id}.{job.media_id}", "media_id": job.media_id, "filename": job.filename,
                "sha256": job.sha256, "steps": list(job.steps), "faces": job.faces,
                "model_name": model, "target": target, "captions": captions}

    def original(user: IrisUser, job: dict) -> Path | None:
        found = _original_for_user(user, job["media_id"])
        return Path(found.path) if found is not None else None

    def run(job: dict, original_path: Path, workdir: Path) -> dict | None:
        # The pipeline reads a scratch folder, as on a processing computer: a link
        # to the original, never the library folder itself.
        path = workdir / f"{job['media_id']}{original_path.suffix.lower()}"
        try:
            path.symlink_to(original_path)
        except OSError:
            shutil.copy2(original_path, path)
        settings = instance_settings.ai_settings(_USERS_DB)
        pipeline.configure(florence_ocr=settings.florence_ocr, captions=job["captions"])
        if job["steps"] == list(ai_jobs.STEPS_FACES):
            results = pipeline.process_faces([path], workdir)
        else:
            results = pipeline.process_batch([path], job["model_name"], workdir, faces=job["faces"] is not False)
        # One file per run: whatever name the indexer recorded it under.
        result = results.get(path.name) or (next(iter(results.values())) if len(results) == 1 else None)
        if result is None:
            return None
        result["sha256"] = job["sha256"]
        if job["steps"] != list(ai_jobs.STEPS_FACES):
            result["captioned"] = job["captions"]
        return result

    def store(user: IrisUser, job: dict, result: dict) -> str:
        media_id, target = job["media_id"], job["target"]
        with closing(connect(user)) as conn:
            if job["steps"] == list(ai_jobs.STEPS_FACES):
                write = lambda: ai_jobs.store_faces_result(  # noqa: E731
                    conn, media_id, device, result, producer=ai_jobs.PRODUCER_INSTANCE)
            else:
                current = model_migration.library_model(user.db_path, user.model_name)
                write = lambda: ai_jobs.store_result(  # noqa: E731
                    conn, media_id, device, job["model_name"], result, migrating=bool(target),
                    current_model=current, producer=ai_jobs.PRODUCER_INSTANCE)
            return ai_jobs.finish_first(conn, media_id, device, write, target=target,
                                        steps=tuple(job["steps"]), taken_from_it=True)

    def fail(user: IrisUser, job: dict, error: str) -> None:
        with closing(connect(user)) as conn:
            if job["media_id"] in ai_jobs.leased_to(conn, [job["media_id"]], device):
                ai_jobs.record_failure(conn, job["media_id"], device, error)

    def release(user: IrisUser, job: dict) -> None:
        with closing(connect(user)) as conn:
            ai_jobs.release_lease(conn, job["media_id"], device)
        dispatcher.notify()

    def settle(user: IrisUser) -> None:
        _model, target = _ai_job_models(user)
        with closing(connect(user)) as conn:
            ai_jobs.settle_library(conn, user.db_path, target)
        registry = getattr(app.state, "backend_registry", None)
        if registry is not None:
            registry.refresh(user.id)

    def threads() -> int:
        chosen = instance_settings.ai_settings(_USERS_DB).server_threads
        return chosen or max(1, (os.cpu_count() or 2) // 2)

    def set_threads(count: int) -> int:
        return pipeline.set_threads(count)

    gate = PressureGate()
    return ai_fallback.ServerFallback(
        libraries=libraries, claim=claim, original=original, run=run, store=store, fail=fail,
        release=release, settle=settle, available=dispatcher.available, wait=dispatcher.wait,
        wake=dispatcher.notify, next_deadline=dispatcher.next_deadline, sweep=dispatcher.sweep,
        polite=make_current_thread_polite, calm=gate.wait_until_calm, threads=threads,
        set_threads=set_threads,
        # Kept while memory is free, let go once short and idle (core/ai/model_host).
        idle_unload=model_host.idle_limit,
        unload=pipeline.unload, loaded=lambda: pipeline.loaded,
    )


# The small model behind the search by meaning in the annotations, shared by the
# searches and the background work; loaded when one of them needs it.
# In a model process of its own, kept while memory is free (core/ai/model_host).
_phrase_encoder = model_host.PhraseEncoderProcess()


def _synonyms_on() -> bool:
    return _LOAD_MODEL and instance_settings.ai_settings(_USERS_DB).annotation_synonyms == "on"


def _query_may_leave(backend: SearchBackend) -> bool:
    """Whether a translated query can go to a web translator (core/search_engine.queries_may_leave_the_machine).

    Only for a model that reads English alone (CLIP), and only when the local
    translator cannot load: a multilingual one (SigLIP) translates on the server.
    """
    engine = getattr(backend, "engine", None)
    model = getattr(engine, "model_name", "") or ""
    return bool(_LOAD_MODEL and model and not is_siglip(model) and queries_may_leave_the_machine())


def _query_phrase_encoder(backend: SearchBackend) -> Callable[[str], Any] | None:
    """What turns a query into a vector, when this library can be searched by meaning."""
    engine = getattr(backend, "engine", None)
    if engine is None or not _synonyms_on():
        return None
    if not phrase_index.ready(engine.db.get_connection(), phrase_encoder.NAME):
        return None
    return lambda query: _phrase_encoder.encode([query])[0]


def _annotation_phrases() -> Callable[[sqlite3.Connection], int] | None:
    """Encodes one batch of a catalogue's annotations; None while the option is off."""
    if not _synonyms_on():
        return None

    def batch(conn: sqlite3.Connection) -> int:
        phrase_index.ensure(conn, phrase_encoder.NAME)
        return phrase_index.index_batch(conn, _phrase_encoder.encode, annotation_translation.annotation_text)

    return batch


def _release_phrase_encoder() -> None:
    """Give the model's memory back once memory is short and it sits idle, or as soon as the option is off."""
    if _phrase_encoder.loaded and (not _synonyms_on() or _phrase_encoder.idle_seconds() >= model_host.idle_limit()):
        _phrase_encoder.unload()
        memory_release.release_freed_memory()


def _build_translation(handoff: annotation_translation.Handoff) -> annotation_translation.TranslationRunner:
    """Translates the accounts' annotations into their languages, in the background."""
    translators: dict[str, annotation_translation.TranslatorProcess] = {}
    gate = PressureGate()

    def translator() -> annotation_translation.TranslatorProcess:
        name = instance_settings.ai_settings(_USERS_DB).annotation_translator
        if name not in translators:
            for other in translators.values():
                other.unload()
            translators.clear()
            # In a process of its own: letting it go ends it (core/ai/model_process).
            translators[name] = annotation_translation.TranslatorProcess(
                name, compute_device.resolve("auto"), pause=gate.wait_until_calm
            )
        return translators[name]

    def libraries() -> list[annotation_translation.Library]:
        settings = instance_settings.ai_settings(_USERS_DB)
        if settings.mode == "off":
            return []
        out = []
        for user in list_users(_USERS_DB):
            if not user_ai_enabled(_USERS_DB, user.id) or user_ai_paused(_USERS_DB, user.id):
                continue
            language, _source = user_annotation_language(_USERS_DB, user.id)

            def connect(path=user.db_path) -> sqlite3.Connection:
                return sqlite3.connect(path, timeout=30)

            out.append(annotation_translation.Library(user.id, connect, language))
        return out

    return annotation_translation.TranslationRunner(
        libraries=libraries, translator=translator, polite=make_current_thread_polite,
        calm=gate.wait_until_calm,
        # Kept while memory is free, let go once short and idle (core/ai/model_host).
        idle_unload=model_host.idle_limit,
        phrases=_annotation_phrases, tidy=_release_phrase_encoder, handoff=handoff,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Kill browsers leaked by a previous run (a crash that skipped shutdown);
    # they hold the profile lock and would block a fresh launch.
    try:
        from core.features.browser_session import kill_orphan_browsers

        killed = kill_orphan_browsers()
        if killed:
            print(f"[iris] Limpou {killed} navegador(es) orfao(s) de execucao anterior")
    except Exception:
        pass
    if compute_device.gpu_allowed():
        # A GPU whose runtime is not in the image (an AMD one) gets it now, in
        # the background: the server serves on the CPU until it is ready.
        app.state.gpu_runtime.start()
    # Maintenance commands (scripts/attach_library.py) refuse while this is held.
    server_lock = instance_lock.hold_for_server(_DATA_DIR) if app.state.multiuser_enabled else None
    if app.state.multiuser_enabled:
        pairing.instance_id(_DATA_DIR)  # the identifier pairing codes and /healthz report
        # The key paired devices verify; its short code is what /healthz reports.
        app.state.identity_code = server_identity.server_identity(_DATA_DIR).short_code
    if app.state.setup_required:
        # Whoever completes setup becomes the administrator; the code proves
        # they can read this console or the data folder, not just reach the page.
        code = first_setup.ensure_setup_code(_DATA_DIR)
        print(f"[iris] Setup required — open /setup and enter the installation code: {code}")
    if app.state.multiuser_enabled:
        report = app.state.space_policy.report
        print(
            "[iris] Ready — private libraries enabled; shared-space storage: "
            f"{report.strategy} (requested {report.requested}, filesystem {report.filesystem})"
        )
    elif _backend is None:
        print(f"[iris] Loading backend — DB: {_active_config['db_path']}")
        backend = _reload_backend()
        print(f"[iris] Ready — {backend.get_total_records()} records")
    else:
        backend = _backend
        print(f"[iris] Ready — {backend.get_total_records()} records")
    if _LOAD_MODEL:
        # The models' imports read thousands of small files; begun now in the
        # background, the first search does not wait for them, and read ahead
        # from the list the last template left, they come in far fewer reads.
        model_process.remember_template_files(_DATA_DIR / "model_template_files.json")
        model_host.warm_template_in_background()
    perf_probe_task = None
    if perf_probe.enabled():
        app.state.perf_probe = perf_probe.LoopLagProbe()
        perf_probe_task = asyncio.create_task(app.state.perf_probe.run())
    if not app.state.multiuser_enabled:
        _resume_unfinished_imports()
    else:
        ingest_policy = IngestPolicy.from_env()
        write_registry = SQLiteWriteCoordinatorRegistry(
            coordinator_options={
                "max_batch_items": ingest_policy.db_group_max_items,
                "batch_window_s": ingest_policy.db_window_s,
            }
        )
        app.state.sqlite_write_registry = write_registry
        processing_workers = UploadProcessingWorkers(
            write_registry=write_registry, gate=PressureGate()
        )
        app.state.upload_processing_workers = processing_workers
        file_durability = FileDurabilityService(ingest_policy)
        app.state.file_durability = file_durability
        app.state.sync_upload_service = SyncUploadService(
            ingest_policy=ingest_policy,
            write_registry=write_registry,
            durability=file_durability,
        )
        app.state.backup_service.start(
            startup_delay=float(os.environ.get("IRIS_BACKUP_STARTUP_DELAY", "300"))
        )
        app.state.update_checker.start(
            startup_delay=float(os.environ.get("IRIS_UPDATE_STARTUP_DELAY", "60"))
        )
        _read_ahead.start()
        if os.environ.get("IRIS_THUMBNAIL_WARMUP", "1").lower() not in {"0", "false", "no"}:
            from core.imaging.thumbnail_warmer import Library, StoredOriginals, ThumbnailWarmer
            from core.search.search_engine import stored_path_resolver

            registry = app.state.backend_registry

            def _warmup_records(registry, account):
                cached = registry.records_of(account.id)
                if cached is not None:
                    return cached
                # Read a page at a time rather than loading the account's catalogue.
                init_db(account.db_path).close()
                return StoredOriginals(
                    account.db_path, stored_path_resolver(account.db_path, account.media_root)
                )

            def warmup_libraries():
                for account in list_users(app.state.users_db_path):
                    yield Library(
                        str(account.id),
                        account.db_path.parent / "thumbnails",
                        lambda account=account: _warmup_records(registry, account),
                        db_path=account.db_path,
                    )

            def _warm_repair(library, stop, gate):
                from core.imaging.thumb_hash import encode_thumb_hash
                from core.imaging.thumbnail_warmer import repair_rotated_library

                return repair_rotated_library(
                    library,
                    pack=open_pack(library.thumb_dir),
                    key_for=_original_thumbnail_key,
                    legacy_key_for=_thumbnail_key,
                    is_image=lambda path: media_kind(path) == "image",
                    thumb_size=_THUMB_SIZE,
                    thumb_quality=_THUMB_QUALITY,
                    encode_hash=encode_thumb_hash,
                    stop=stop,
                    gate=gate,
                    pause=0.02,
                    write_registry=write_registry,
                )

            app.state.thumbnail_warmer = ThumbnailWarmer(
                warmup_libraries, _warm_has, _warm_build, gate=PressureGate(), repair=_warm_repair
            )
            app.state.thumbnail_warmer.start(
                startup_delay=float(os.environ.get("IRIS_THUMBNAIL_WARMUP_DELAY", "60"))
            )
        if os.environ.get("IRIS_BACKEND_PRELOAD", "1").lower() not in {"0", "false", "no"}:
            # The first request after a restart would otherwise load the whole
            # catalog and the search model while the person waits (a minute on
            # a large library on a cold disk).
            registry = app.state.backend_registry

            def preload() -> None:
                user_ids = recently_active_user_ids(app.state.users_db_path, registry.cache_size)
                registry.preload(user_ids)
                if app.state.load_model:
                    from core.ai.embedding_models import is_siglip
                    from core.search import query_translation

                    # MarianMT (~300 MB) is only needed for multilingual SigLIP models.
                    active_ids = set(user_ids)
                    uses_siglip = is_siglip(str(_active_config.get("model_name") or "")) or any(
                        is_siglip(u.model_name)
                        for u in list_users(app.state.users_db_path)
                        if u.id in active_ids
                    )
                    if uses_siglip:
                        query_translation.to_english("bom dia")

            threading.Thread(target=preload, name="iris-backend-preload", daemon=True).start()
        from core.sync.sync_recovery import (
            settle_interrupted_batches,
            start_pending_upload_recovery,
        )

        # Before the app accepts requests: a device re-sending a batch upload
        # left by a stop must find it resolved, not race recovery for its file.
        await asyncio.to_thread(
            settle_interrupted_batches,
            users_db_path=app.state.users_db_path,
            write_registry=write_registry,
        )
        stop_event, worker = start_pending_upload_recovery(
            users_db_path=app.state.users_db_path,
            on_finished=app.state.backend_registry.refresh,
            processing_workers=processing_workers,
            write_registry=write_registry,
        )
        app.state.sync_recovery_stop_event = stop_event
        app.state.sync_recovery_worker = worker
        if app.state.load_model:
            app.state.ai_fallback = _build_ai_fallback(app)
            app.state.ai_fallback.start()
            app.state.translation = _build_translation(app.state.translation_handoff)
            app.state.translation.start()
    yield
    if perf_probe_task is not None:
        perf_probe_task.cancel()
        try:
            await perf_probe_task
        except asyncio.CancelledError:
            pass
    if app.state.multiuser_enabled:
        stop_event = getattr(app.state, "sync_recovery_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        recovery_worker = getattr(app.state, "sync_recovery_worker", None)
        if recovery_worker is not None:
            recovery_worker.join(timeout=10)
            if recovery_worker.is_alive():
                logger.warning("sync_recovery_shutdown_timeout")
        fallback = getattr(app.state, "ai_fallback", None)
        if fallback is not None:
            fallback.stop(timeout=10)
        translation = getattr(app.state, "translation", None)
        if translation is not None:
            translation.stop()
        processing_workers = getattr(app.state, "upload_processing_workers", None)
        if processing_workers is not None and not processing_workers.stop(timeout=10):
            logger.warning("upload_processing_shutdown_timeout")
        app.state.backup_service.stop()
        app.state.update_checker.stop()
        _relay_stop.set()
        if _relay_thread is not None:
            _relay_thread.join(timeout=10)
        thumbnail_warmer = getattr(app.state, "thumbnail_warmer", None)
        if thumbnail_warmer is not None:
            thumbnail_warmer.stop()
        _read_ahead.stop()
        file_durability = getattr(app.state, "file_durability", None)
        if file_durability is not None and not file_durability.stop(timeout=10):
            logger.warning("file_durability_shutdown_timeout")
        write_registry = getattr(app.state, "sqlite_write_registry", None)
        if write_registry is not None and not write_registry.shutdown(timeout=10):
            logger.warning("sqlite_write_coordinator_shutdown_timeout")
    dump()
    try:
        from core.features.browser_session import close_browser_session

        close_browser_session()
    except Exception:
        pass
    _search_executor.shutdown(wait=False, cancel_futures=True)
    # The word-search queue is left running: its searches are short, and the
    # app object (tests reuse it) may serve again after a shutdown.
    if server_lock is not None:
        instance_lock.release(server_lock)
    print("[iris] Shutdown complete")


# ── App ───────────────────────────────────────────────────────────────────────

app = FastAPI(lifespan=lifespan, title="Iris")
app.state.data_dir = _DATA_DIR
app.state.users_db_path = _USERS_DB
app.state.auth_secret = load_or_create_secret(_DATA_DIR / "secret_key")
app.state.account_quota_bytes = _ACCOUNT_QUOTA_BYTES
app.state.load_model = _LOAD_MODEL
model_migration.set_next_model_provider(
    lambda: instance_settings.ai_settings(_USERS_DB).model_next
)


def _search_model_policy() -> model_host.Policy:
    settings = instance_settings.ai_settings(_USERS_DB)
    return model_host.Policy(settings.search_model)


model_host.set_policy_provider(_search_model_policy)


@app.exception_handler(model_host.ModelUnavailable)
async def _search_model_unavailable(_request: Request, exc: model_host.ModelUnavailable):
    # Turned off is a choice (409); short of memory or failing to load, a state
    # that passes (503): the message says which.
    return JSONResponse({"detail": str(exc)}, status_code=409 if exc.reason == "off" else 503)


@app.exception_handler(CollectionNameTaken)
async def _collection_name_taken(_request: Request, exc: CollectionNameTaken):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(ConceptNameTaken)
async def _concept_name_taken(_request: Request, exc: ConceptNameTaken):
    return JSONResponse({"detail": str(exc)}, status_code=409)


_server_mode = os.environ.get("IRIS_SERVER_MODE", "legacy").lower()
_private_server_requested = _server_mode in {"private", "multiuser"}
_has_users = has_users(_USERS_DB)
app.state.multiuser_enabled = _private_server_requested or (
    os.environ.get("IRIS_MULTIUSER", "auto").lower() not in {"0", "false", "no"} and _has_users
)
app.state.setup_required = app.state.multiuser_enabled and not _has_users
# A legacy single library found here is migrated into the first account.
app.state.setup_media_root = Path(_MEDIA_ROOT)
# The newest Android app, asked of GitHub once for every phone of this server.
app.state.app_release_checker = AppReleaseChecker()


def _revoke_ai_lease(job_id: str, device_id: str) -> None:
    """Give an item taken back from a quiet processing computer to the queue (ADR 0003)."""
    try:
        user_id, media_id = (int(part) for part in job_id.split(".", 1))
    except ValueError:
        return
    user = get_user_by_id(_USERS_DB, user_id)
    if user is None:
        return
    with closing(sqlite3.connect(user.db_path, timeout=30)) as conn:
        ai_jobs.release_lease(conn, media_id, device_id)


# AI work handed to processing computers the moment it arrives, and taken back on
# deadlines learned from each one; in the automatic mode, the server processes
# what no computer can take (core/ai/ai_dispatch.py, core/ai/ai_fallback.py).
app.state.ai_dispatch = ai_dispatch.Dispatcher(revoke=_revoke_ai_lease)
# Libraries whose annotation translation a processing computer took (routers/ai_jobs).
app.state.translation_handoff = annotation_translation.Handoff()
app.state.translation_queue = annotation_translation.WorkerQueue(app.state.translation_handoff)
app.state.ai_fallback = None
app.state.translation = None
if app.state.multiuser_enabled:
    app.state.backend_registry = BackendRegistry(
        _USERS_DB,
        cache_size=cache_size_from(os.environ.get("IRIS_ENGINE_CACHE_SIZE")),
        load_model=_LOAD_MODEL,
        on_new_backend=_library_opened,
        on_refresh=lambda _user_id: app.state.ai_dispatch.notify(),
    )
    # Shared-space storage policy: the administrator's choice in the interface,
    # else the installer's .env, else the defaults. An impossible .env choice
    # (reflink on ext4, say) stops the server here rather than failing on the
    # first shared photo.
    app.state.space_policy = instance_settings.space_storage_policy(_USERS_DB, _DATA_DIR / "spaces")
    app.state.space_storage = app.state.space_policy.storage
    compute_device.set_gpu_allowed(instance_settings.gpu_allowed(_USERS_DB))
    # Newer releases, checked against GitHub; installing one goes through the host
    # agent (scripts/server.sh updater install), never through this process.
    app.state.update_checker = UpdateChecker(iris_version())
    # Whole-instance backups: scheduled by this process, configured in the
    # interface. The destination is a volume in Docker (IRIS_BACKUP_DIR).
    _media_root = Path(os.environ.get("IRIS_MEDIA_DIR", "media"))
    app.state.backup_service = BackupService(
        _USERS_DB,
        {"data": _DATA_DIR, **({"media": _media_root} if _media_root.is_dir() else {})},
        Path(os.environ.get("IRIS_BACKUP_DEST", "backups")),
        maintenance=lambda: _hourly_upkeep(),
    )


@app.middleware("http")
async def authenticate_library_request(request: Request, call_next):
    """Bind every protected request to exactly one private-library backend."""
    if not request.app.state.multiuser_enabled:
        return await call_next(request)
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > _MAX_REQUEST_BYTES:
        return Response(
            status_code=413,
            content='{"detail":"Requisição excede o limite configurado"}',
            media_type="application/json",
        )
    path = request.url.path
    public = path in {
        "/login",
        "/setup",
        "/api/setup",
        "/healthz",
        "/api/version",
        "/favicon.ico",
        "/api/auth/login",
        "/api/auth/devices/login",
        "/api/auth/devices/refresh",
        # The refresh token it shows is what proves the device.
        "/api/auth/devices/logout",
        # A computer's installer, with the one-time code made on the web.
        "/api/auth/devices/claim-desktop",
        "/api/pairing/ca.pem",
        "/api/tls/ca.crt",
        # A device proves who it is talking to before it signs in.
        "/api/identity",
    } or path.startswith("/static/")
    if public:
        return await call_next(request)
    if _setup_required():
        if path.startswith("/api/"):
            return Response(
                status_code=503,
                content='{"detail":"Configuração inicial necessária"}',
                media_type="application/json",
            )
        return RedirectResponse("/setup", status_code=303)
    session = request.session
    user_id = session.get("user_id")
    session_version = session.get("session_version")
    device_id = None
    bearer_user = None
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        payload = read_access_token(request.app.state.auth_secret, authorization[7:].strip())
        if payload:
            user_id = payload.get("user_id")
            session_version = payload.get("session_version")
            device_id = payload.get("device_id")
            # One indexed read on a reused connection, kept on the event loop:
            # sending it to the thread pool (two hops per request) cost far
            # more than the read and left the loop ~250 ms behind under load.
            # The database is read every time, so a revoked device or an ended
            # session is refused on its next request.
            auth_started = time.perf_counter()
            found = (
                resolve_device_session(request.app.state.users_db_path, str(device_id))
                if device_id
                else None
            )
            probe = getattr(request.app.state, "perf_probe", None)
            if probe is not None:
                probe.record_auth(time.perf_counter() - auth_started)
            device, bearer_user = found if found else (None, None)
            if (
                device is None
                or device.revoked_at
                or device.user_id != user_id
                or device.token_version != payload.get("token_version")
            ):
                user_id = None
                bearer_user = None
    if bearer_user is not None:
        user = bearer_user
    elif isinstance(user_id, int):
        # A browser: resolve both user and device in one reused-connection read,
        # and only touch last_seen_at off the event loop when the interval elapsed.
        user, device_id, needs_touch = resolve_web_session(
            session, request.app.state.users_db_path, request.headers.get("user-agent", "")
        )
        if needs_touch and device_id is not None:
            await run_in_threadpool(touch_device, request.app.state.users_db_path, device_id)
    else:
        user = None
    if user is None or user.session_version != session_version:
        session.clear()
        if path.startswith("/api/"):
            return Response(
                status_code=401,
                content='{"detail":"Autenticação necessária"}',
                media_type="application/json",
            )
        return RedirectResponse("/login", status_code=303)
    # These legacy endpoints operate on host-global paths/configuration. They
    # must not be reachable from a private-library deployment until they are
    # redesigned around an account-owned destination.
    if path.startswith("/api/backup/") or path in {
        "/api/settings",
        "/api/filesystem",
        "/api/open-folder",
    }:
        return Response(
            status_code=404,
            content='{"detail":"Indisponível em bibliotecas privadas"}',
            media_type="application/json",
        )
    # Device sync routes are backed directly by the account database and do
    # not use SearchBackend. Avoid creating it as an authentication side
    # effect: upload completion invalidates the cached backend so gallery reads
    # see the new catalog, and eagerly recreating it on the next sync request
    # reloads the search model for every uploaded item.
    backend = None
    # The perf probe (IRIS_PERF_PROBE only) reads no library either: loading
    # the backend for it rebuilt the whole catalog after every upload and
    # blocked the event loop, distorting the measurement it serves.
    if path != "/api/sync" and not path.startswith(("/api/sync/", "/api/_perf/")):
        try:
            # Building a backend loads the whole catalog; never on the event loop.
            backend = await run_in_threadpool(request.app.state.backend_registry.get, user.id)
        except KeyError:
            session.clear()
            return Response(
                status_code=401,
                content='{"detail":"Sessão inválida"}',
                media_type="application/json",
            )
    request.state.iris_user = user
    request.state.iris_device_id = device_id
    backend_token = None
    if backend is not None:
        request.state.backend = backend
        backend_token = _request_backend.set(backend)
    user_token = _request_user.set(user)
    device_token = _request_device.set(device_id)
    try:
        return await call_next(request)
    finally:
        _request_device.reset(device_token)
        _request_user.reset(user_token)
        if backend_token is not None:
            _request_backend.reset(backend_token)


@app.middleware("http")
async def log_request(request: Request, call_next):
    """Emit one safe, correlated line for every HTTP request.

    Request content, query parameters, cookies and authorization headers are
    intentionally omitted: they may contain a password, a search for private
    media, or a session token.
    """
    global _last_request
    if request.url.path != "/healthz":
        # Background upkeep waits for the server to be idle (_rewrite_idle_catalogues).
        _last_request = time.monotonic()
    request_id = uuid.uuid4().hex[:16]
    request.state.request_id = request_id
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception(
            "http_request_failed",
            extra={
                "event": "http_request_failed",
                "request_id": request_id,
                "method": request.method,
                "path": request_path(request.url.path),
            },
        )
        raise
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    response.headers["X-Request-ID"] = request_id
    access_enabled = os.environ.get("IRIS_LOG_ACCESS", "1").lower() not in {"0", "false", "no"}
    if access_enabled or response.status_code >= 400:
        user = getattr(request.state, "iris_user", None)
        logger.info(
            "http_request_completed request_id=%s method=%s path=%s status=%d duration_ms=%.1f",
            request_id,
            request.method,
            request_path(request.url.path),
            response.status_code,
            duration_ms,
            extra={
                "event": "http_request_completed",
                "request_id": request_id,
                "method": request.method,
                "path": request_path(request.url.path),
                "status_code": response.status_code,
                "duration_ms": duration_ms,
                "user_id": user.id if user is not None else None,
                # Which paired device asked (an opaque id; none for the web), to tell
                # one client loading twice from two clients loading the same thing.
                "device_id": getattr(request.state, "iris_device_id", None),
                "client": client_kind(request.headers.get("user-agent")),
            },
        )
    return response


# Compress JSON/HTML responses (records pages can be sizeable). Skips small bodies
# and is a no-op for already-compressed media/thumbnails (own content types).
# The version every answer carries (X-Iris-Server); read once, from pyproject.toml.
_IRIS_VERSION = iris_version()

# Paths an outdated client still reaches: to learn that it is outdated, and
# where its update is (the app's own update check).
_ALWAYS_SERVED = ("/healthz", "/api/version", "/api/app/latest-release", "/static/", "/login", "/favicon.ico")


@app.middleware("http")
async def check_client_version(request: Request, call_next):
    """Refuse a client too old for this server with 426 and a plain message (core/instance/compat.py).

    Every answer says which server this is, so a client can tell in turn when
    the server is too old for it.
    """
    client = compat.parse_client(request.headers.get(compat.CLIENT_HEADER))
    refused = compat.refusal(client) if client else None
    path = request.url.path
    if refused and not (path in _ALWAYS_SERVED or path.startswith("/static/")):
        # Outside log_request (outermost, see scripts/perf_lab): logged here.
        logger.info("client_too_old kind=%s protocol=%s path=%s", client.kind, client.protocol, path)
        response = JSONResponse(refused, status_code=426)
    else:
        response = await call_next(request)
    response.headers[compat.SERVER_HEADER] = compat.server_header(_IRIS_VERSION)
    return response


app.add_middleware(
    GZipMiddleware,
    minimum_size=1024,
    compresslevel=6,
    exclude_content_types=(
        *DEFAULT_EXCLUDED_CONTENT_TYPES,
        "image/heic",
        "image/heif",
        "image/tiff",
        "image/bmp",
        "application/octet-stream",
    ),
)
if app.state.multiuser_enabled:
    _cookie_mode = session_cookie.https_only_mode(os.environ)
    # Must be outermost so the authentication middleware can read request.session.
    app.add_middleware(
        SessionMiddleware,
        secret_key=app.state.auth_secret,
        session_cookie="iris_session",
        max_age=60 * 60 * 24 * 14,
        same_site="lax",
        https_only=_cookie_mode == session_cookie.ALWAYS,
    )
    if _cookie_mode == session_cookie.AUTO:
        app.add_middleware(session_cookie.SecureCookieOverHttps, cookie_name="iris_session")



class _CountRequests:
    """Counts the requests in progress, for read-ahead to wait them out (core/read_ahead).

    Plain ASGI, outermost: a request counts from its arrival until its body is
    sent, a file's included.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == "/healthz":
            await self.app(scope, receive, send)
            return
        client = scope.get("client") or ("", 0)
        token = _request_client.set(str(client[0]))
        try:
            # Every open page asks this every few seconds and it is answered from
            # memory: counted, a few people left read-ahead no moment to work.
            quiet = scope.get("path") == "/api/records/version"
            with contextlib.nullcontext() if quiet else read_ahead.REQUESTS.active():
                await self.app(scope, receive, send)
        finally:
            _request_client.reset(token)


app.add_middleware(_CountRequests)

# Static assets
static_dir = Path(__file__).parent / "static"
template_dir = Path(__file__).parent / "templates"
static_dir.mkdir(parents=True, exist_ok=True)
template_dir.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
app.include_router(auth_router)
app.include_router(sync_router)
app.include_router(spaces_router)
app.include_router(admin_router)
app.include_router(app_release_router)
app.include_router(pairing_router)
app.include_router(backup_router)
app.include_router(records_router)
app.include_router(setup_router)
app.include_router(ai_jobs_router)
app.include_router(ai_settings_router)
app.include_router(collections_router)
app.include_router(concepts_router)
app.include_router(persons_router)
app.include_router(search_router)
app.include_router(enrichment_router)
app.include_router(duplicates_router)
app.include_router(trash_router)
if perf_probe.enabled():

    @app.get("/api/_perf/probe", include_in_schema=False)
    async def read_perf_probe(request: Request):
        """Loop lag since the last read and thread-pool load; performance lab only."""
        return {**request.app.state.perf_probe.snapshot(), **perf_probe.thread_pool_stats()}

# ── Helpers ───────────────────────────────────────────────────────────────────


def _options_from_params(
    top_k: int = 50,
    threshold: float = 0.15,
    balance: float = 0.5,
    text_bonus: float = 1.0,
    lexical_weight: float = 0.25,
    translate: bool = True,
    candidate_pool: int = 3000,
    media_type: str = "all",
    collection_ids: str = "",
    concept_ids: str = "",
) -> SearchOptions:
    def _parse_ints(raw: str) -> frozenset[int]:
        if not raw.strip():
            return frozenset()
        return frozenset(int(x) for x in raw.split(",") if x.strip().isdigit())

    return SearchOptions(
        top_k=max(1, min(int(top_k), _MAX_SEARCH_TOP_K)),
        threshold=max(-1.0, min(float(threshold), 1.0)),
        balance=balance,
        text_bonus=text_bonus,
        lexical_weight=lexical_weight,
        translate=translate,
        candidate_pool=max(1, min(int(candidate_pool), _MAX_SEARCH_CANDIDATES)),
        media_type=media_type,
        collection_ids=_parse_ints(collection_ids),
        concept_ids=_parse_ints(concept_ids),
    )


# The text an item's JSON carries. A list asked with ``light=1`` (a grid) leaves it
# out: the rest comes from the catalogue's resident columns and its small index, so
# the page reads none of the items' rows. The viewer, which shows the text, asks
# for the item on its own (GET /api/records/{index}).
_RECORD_TEXT_FIELDS = (
    "texto_extraido", "descricao_ia", "tags", "visual_json", "objects",
    "style", "source_work", "humor", "context",
)


def _record_to_json(r: IndexRecord, *, light: bool = False) -> dict[str, Any]:
    """IndexRecord → JSON, excluding heavy numpy arrays.

    ``light``: without the text fields (left null), so the item's row is not
    read, and without the path (null), so its file is not looked for on disk:
    a grid shows neither, and the viewer asks for the item when it opens it.
    """
    text = {} if light else {name: getattr(r, name) for name in _RECORD_TEXT_FIELDS}
    return {
        "index": r.index,
        "db_id": r.db_id,
        "arquivo": r.arquivo,
        "resolved_path": None if light else r.resolved_path,
        **text,
        "content_hash": r.content_hash,
        "file_size": r.file_size,
        "file_mtime": r.file_mtime,
        # The kind is the extension's, the same in every place the file may be.
        "media_type": media_kind(r.caminho or r.arquivo if light else r.resolved_path or r.caminho),
        "thumbnail_url": _thumbnail_url(r),
        # Inline placeholder so a client can paint the cell before the
        # thumbnail request finishes. See core/imaging/thumb_hash.py.
        "thumb_hash": r.thumb_hash,
        "favorite": bool(r.db_id) and r.db_id in _favorite_ids(),
    }


def _favorite_ids() -> frozenset[int]:
    """The active library's favourites; empty where the backend has no database."""
    engine = getattr(_get_backend(), "engine", None)
    db_path = getattr(engine, "db_path", None)
    if not db_path:
        return frozenset()
    try:
        return favorites.favorite_ids(engine.db.get_connection(), db_path)
    except Exception:
        return frozenset()


def _result_to_json(r: SearchResult, *, light: bool = False) -> dict[str, Any]:
    base = _record_to_json(_get_backend().get_record(r.index) or _empty_record(r), light=light)
    base["score"] = round(r.score, 4)
    base["score_details"] = r.score_details
    return base


def _attach_persons(dicts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bulk-attach the persons present in each media (single query, no N+1)."""
    backend = _get_backend()
    persons_map: dict[int, list[dict]] = {}
    try:
        if backend.has_face_tables():
            ids = [d["db_id"] for d in dicts if d.get("db_id")]
            if ids:
                persons_map = backend.get_media_persons(ids)
    except Exception:
        persons_map = {}
    for d in dicts:
        d["persons"] = persons_map.get(d.get("db_id") or 0, [])
    return dicts


async def _results_to_json(results: list[SearchResult], *, light: bool = False) -> list[dict[str, Any]]:
    """Search results as JSON; ``light`` as in :func:`_record_to_json`, and without persons."""
    # Same reasoning as get_records: _result_to_json can decode/resize a source
    # file on a thumbnail-cache miss, which must not run on the event loop.
    def build() -> list[dict[str, Any]]:
        prefetch_page(_catalogue(_get_backend()), [r.index for r in results], text=not light)
        shown = [_result_to_json(r, light=light) for r in results]
        positions = [r.index for r in results]
        _read_ahead_list(positions, 0, len(positions), paged=False, text=not light)
        return shown if light else _attach_persons(shown)

    return await run_in_threadpool(build)


def _empty_record(r: SearchResult) -> IndexRecord:
    return IndexRecord(
        index=r.index,
        arquivo=r.arquivo,
        caminho=r.caminho,
        resolved_path=r.resolved_path,
        texto_extraido=r.texto_extraido,
        descricao_ia=r.descricao_ia,
        tags=r.tags,
        embedding=np.zeros(1, dtype=np.float32),
        desc_embedding=None,
    )


# ── Thumbnail helpers ───────────────────────────────────────────────────────────

_THUMB_SIZE = (300, 300)
_THUMB_QUALITY = 75

# Cache TTL curto (path -> (expiry_ts, url)) para evitar re-stat do mesmo arquivo
# quando a galeria pré-busca páginas vizinhas em rajada. A TTL se auto-invalida,
# então mudanças no arquivo aparecem em segundos (o miss recomputa a chave real).
_THUMB_URL_TTL = 5.0
_THUMB_URL_CACHE_MAX = 100_000
_thumb_url_cache: dict[str, tuple[float, str]] = {}


def _thumbnail_url(r: IndexRecord) -> str:
    """Return the thumbnail URL without decoding anything, nor looking at the file.

    Building this URL used to generate the thumbnail on a cache miss, inside
    the metadata request. Opening a collection whose previews were never built
    therefore paid one decode-and-resize per item, sequentially: measured at
    74 ms per image on the real library, a 125-item collection spent about
    9 seconds before the client received a single byte of JSON. That is the
    "collections take several seconds to open" report.

    The work itself is not avoidable, but it belongs to the request that
    actually wants the pixels. ``/thumbs/item/{db_id}/{key}.jpg`` generates on
    demand, so the browser and the Android client pay it in parallel and only
    for the items they really display. The item's id makes the source file
    recoverable from the URL alone; the key still identifies the content, so a
    stale address cannot serve the wrong image.

    The key is made of the catalogue's row (:func:`_record_thumbnail_key`), so
    a page of URLs reads no file: it used to stat each original, a disk seek
    per item on a cold hard disk.
    """
    # An audio has no picture: no URL, so clients show their audio icon instead
    # of requesting a preview that cannot exist.
    if media_kind(getattr(r, "arquivo", "") or getattr(r, "caminho", "") or "") == "audio":
        return ""
    if getattr(r, "index", None) is None:
        # No index to resolve later (import review, synthetic records): keep the
        # old eager path so the URL is still serviceable.
        return _thumbnail_url_from_path(r.resolved_path)
    key = _record_thumbnail_key(r)
    if not key:
        return ""
    rev = _thumbnail_revision(getattr(r, "db_id", None))
    suffix = f"?v={rev}" if rev > 1 else ""
    # By the item's own id: positions move when an older item is deleted, and
    # every later thumbnail would be downloaded again under its new address.
    db_id = getattr(r, "db_id", None)
    if db_id:
        return f"/thumbs/item/{int(db_id)}/{key}.jpg{suffix}"
    return f"/thumbs/{r.index}/{key}.jpg{suffix}"


def _thumbnail_revision(db_id: int | None) -> int:
    """Cache-busting revision for items whose stored thumbnail was rebuilt (0: original)."""
    if not db_id:
        return 0
    try:
        return _thumbnail_pack().revision_of(int(db_id))
    except Exception:
        return 0


def _thumbnail_url_for_item(index: int, resolved_path: str, arquivo: str) -> str:
    """Lazy thumbnail URL of the item at ``index``, without decoding pixels."""
    record = _get_backend().get_record(index)
    if record is None:
        return ""
    return _thumbnail_url(record)


def _record_thumbnail_key(r: IndexRecord) -> str:
    """An item's thumbnail key, from its catalogue row: the bytes it was indexed from.

    The content hash and size change only when the item does: a file changed
    on disk is indexed again as a new item with its new hash, and a rename
    keeps its thumbnail. An item without a hash (catalogued before hashing)
    falls back to the key of its file on disk, which costs a stat.
    """
    content_hash = getattr(r, "content_hash", None)
    if content_hash:
        return _content_thumbnail_key(content_hash, getattr(r, "file_size", None))
    return _thumbnail_key(r.resolved_path)


def _content_thumbnail_key(content_hash: str, file_size: int | None) -> str:
    # An unknown size is 0 however it is spelled (None, or -1 in the catalogue's columns).
    size = max(int(file_size or 0), 0)
    return hashlib.md5(f"content:{content_hash}:{size}".encode()).hexdigest()


def _thumbnail_key(fp: str) -> str:
    """Key of a file on disk: md5(path:mtime:size), or "" if unreadable.

    The key of items without a content hash, and the name every thumbnail
    was saved under before keys came from the catalogue (see
    :func:`_thumbnail_file`). Invalidates when the bytes change.
    """
    if not fp:
        return ""
    try:
        stat = os.stat(fp)
    except OSError:
        return ""
    return hashlib.md5(f"{fp}:{stat.st_mtime}:{stat.st_size}".encode()).hexdigest()


def _thumbnail_file(thumb_dir: Path, key: str, source_path: str) -> bytes | None:
    """A thumbnail saved as its own file: under its key, or under its file's older key.

    Thumbnails were files named after their original's path, mtime and size.
    Each one is read into the pack the first time it is wanted, by its request
    or by the warm-up, which costs a stat of the original instead of reading
    and decoding it again: no burst of regeneration after the upgrade. The
    files are left where they are, as a fallback.
    """
    for name in dict.fromkeys((key, _thumbnail_key(source_path))):
        if not name:
            continue
        try:
            return (thumb_dir / f"{name}.jpg").read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            continue
    return None


def _known_without_thumbnail(thumb_dir: Path, key: str, source_path: str) -> bool:
    """Whether the warm-up, when thumbnails were files, left a no-thumbnail marker for it."""
    return any(
        (thumb_dir / f"{name}.none").exists()
        for name in dict.fromkeys((key, _thumbnail_key(source_path)))
        if name
    )


def _library_thumbnail(
    pack: ThumbnailPack, media_id: int, key: str, source_path: str, *, remember_none: bool = False
) -> bytes:
    """An item's thumbnail from its library's pack, put there first if it is not yet.

    From the pack; else from a thumbnail file of before the pack; else built
    from the original. Built once however many callers want it at the same
    time. b"" when the item has no picture; with ``remember_none`` (the
    warm-up) that answer is kept so the original is not read again, while a
    request still tries.
    """
    wanted = key_bytes(key)
    if wanted is None:
        return b""
    with _one_build(("pack", pack.directory, media_id)):
        held = pack.get(media_id, wanted)
        if held or (held == b"" and remember_none):
            return held
        data = _thumbnail_file(pack.directory, key, source_path)
        if data is not None and media_kind(source_path) == "image":
            from core.imaging.image_orientation import exif_orientation, needs_transpose

            if needs_transpose(exif_orientation(source_path)):
                # A pre-pack thumbnail file may have been built before EXIF
                # orientation was applied; rebuild upright instead of copying it.
                data = None
        if data is None:
            if remember_none and _known_without_thumbnail(pack.directory, key, source_path):
                data = b""
            else:
                data = _thumbnail_bytes(source_path) or b""
        if data or remember_none:
            pack.put(media_id, wanted, data)
        return data


def _thumbnail_url_from_path(fp: str) -> str:
    """Return thumbnail URL, generating on-the-fly if missing.

    Uses md5(path:mtime:size) as cache key so thumbnails survive renames
    but invalidate when the source file changes.
    """
    if not fp:
        return ""
    cached = _thumb_url_cache.get(fp)
    now = time.monotonic()
    if cached is not None and cached[0] > now:
        return cached[1]
    url = _compute_thumbnail_url(fp)
    if len(_thumb_url_cache) > _THUMB_URL_CACHE_MAX:
        _thumb_url_cache.clear()
    _thumb_url_cache[fp] = (now + _THUMB_URL_TTL, url)
    return url


def _compute_thumbnail_url(fp: str) -> str:
    if not os.path.exists(fp):
        return ""
    try:
        stat = os.stat(fp)
        key = hashlib.md5(f"{fp}:{stat.st_mtime}:{stat.st_size}".encode()).hexdigest()
        thumb_dir = _thumbnail_dir()
        thumb = thumb_dir / f"{key}.jpg"

        if not thumb.exists():
            thumb_dir.mkdir(parents=True, exist_ok=True)
            if _multiuser_enabled():
                os.chmod(thumb_dir, 0o700)
            _generate_thumbnail(fp, thumb)

        return f"/thumbs/{key}.jpg" if thumb.exists() else ""
    except Exception as exc:
        # Corrupt/unreadable source, decode error or thumbnail write failure —
        # degrade to "no thumbnail" so the gallery still renders, but make the
        # failure visible instead of swallowing it silently.
        logger.warning("thumbnail generation failed for %s: %s", fp, exc)
        return ""


def _original_thumbnail_key(original) -> str:
    """The warm-up's key of an item: as :func:`_record_thumbnail_key`, from its row."""
    if original.content_hash:
        return _content_thumbnail_key(original.content_hash, original.file_size)
    return _thumbnail_key(original.path)


def _warm_has(thumb_dir: Path, original) -> bool:
    """Whether the warm-up has nothing to do for this item: its pack holds it, or knows it has none."""
    wanted = key_bytes(_original_thumbnail_key(original))
    return wanted is None or open_pack(thumb_dir).knows(original.media_id, wanted)


def _warm_build(thumb_dir: Path, original) -> bool:
    """The warm-up's build of one item into its pack; False when it has no picture."""
    key = _original_thumbnail_key(original)
    return bool(_library_thumbnail(open_pack(thumb_dir), original.media_id, key, original.path, remember_none=True))


def _generate_video_thumbnail(video_path: str, thumb_path: Path | io.BytesIO) -> None:
    """Extract a non-blank frame from video_path and save as JPEG thumbnail.

    Tries frames at start, 1/4, and 1/2 positions. Skips blank/solid-color frames
    (mean < 8 = all-black, mean > 247 = all-white, std < 12 = uniform color).
    """
    import cv2

    cap = cv2.VideoCapture(video_path)
    try:
        if not cap.isOpened():
            return
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if total <= 0:
            return

        frame = None
        for pos in (0, total // 4, total // 2):
            cap.set(cv2.CAP_PROP_POS_FRAMES, max(pos, 0))
            ok, frm = cap.read()
            if ok and not _is_blank_frame(frm):
                frame = frm
                break

        if frame is None:
            return

        from PIL import Image

        img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        img.thumbnail(_THUMB_SIZE, Image.LANCZOS)
        img.save(thumb_path, format="JPEG", quality=_THUMB_QUALITY, optimize=True)
    finally:
        cap.release()


# One lock per thumbnail being built, held only while it is.
_thumbnail_builds: dict[Any, tuple[threading.Lock, int]] = {}
_thumbnail_builds_lock = threading.Lock()


@contextmanager
def _one_build(key: Any) -> Iterator[None]:
    """Held by one builder of ``key`` at a time; the others wait, then find its result.

    Requests for a missing thumbnail arrive together: a card loaded twice, two
    devices, or the warm-up and the gallery. Each used to decode and resize the
    original itself.
    """
    with _thumbnail_builds_lock:
        lock, waiting = _thumbnail_builds.get(key, (threading.Lock(), 0))
        _thumbnail_builds[key] = (lock, waiting + 1)
    try:
        with lock:
            yield
    finally:
        with _thumbnail_builds_lock:
            lock, waiting = _thumbnail_builds[key]
            if waiting == 1:
                del _thumbnail_builds[key]
            else:
                _thumbnail_builds[key] = (lock, waiting - 1)


def _generate_thumbnail(source_path: str, thumb_path: Path) -> None:
    """Generate a thumbnail file once, however many callers want it at the same time.

    For the thumbnails kept as files (shared spaces, the trash, items without
    a catalogue index); a library's live in its pack (:func:`_library_thumbnail`).
    """
    with _one_build(thumb_path):
        if not thumb_path.exists():
            _build_thumbnail(source_path, thumb_path)


def _render_thumbnail(source_path: str, out: Path | io.BytesIO) -> None:
    """Draw the thumbnail of ``source_path`` into ``out``; nothing when it has no picture."""
    ext = os.path.splitext(source_path)[1].lower()
    if media_kind(source_path) == "audio":
        # Nothing to draw: the caller answers "no thumbnail" (404), not 500.
        return
    if ext in VIDEO_EXTENSIONS:
        _generate_video_thumbnail(source_path, out)
        return
    try:
        _generate_image_thumbnail(source_path, out)
    except (OSError, ValueError) as exc:
        # An unreadable or unsupported file has no thumbnail; it is
        # not a server error (Pillow raises OSError subclasses).
        logger.info("thumbnail_skipped path_kind=%s error=%s", ext, type(exc).__name__)


def _thumbnail_bytes(source_path: str) -> bytes:
    """The thumbnail of ``source_path`` as JPEG bytes; b"" when it has no picture."""
    out = io.BytesIO()
    _render_thumbnail(source_path, out)
    return out.getvalue()


def _build_thumbnail(source_path: str, thumb_path: Path) -> None:
    """Write a thumbnail so that a reader never sees a partial file.

    Each writer builds its own temporary file and the rename is atomic, so a
    reader sees either nothing or a complete image.
    """
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = thumb_path.with_name(f".{thumb_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        _render_thumbnail(source_path, temporary)
        if temporary.exists():
            os.replace(temporary, thumb_path)
    finally:
        temporary.unlink(missing_ok=True)


def _generate_image_thumbnail(image_path: str, thumb_path: Path | io.BytesIO) -> None:
    """Resize an image file in its display orientation and save as JPEG thumbnail."""
    from PIL import Image

    from core.imaging.image_orientation import apply_exif_orientation

    with Image.open(image_path) as opened:
        img = apply_exif_orientation(opened).convert("RGB")
    img.thumbnail(_THUMB_SIZE, Image.LANCZOS)
    img.save(thumb_path, format="JPEG", quality=_THUMB_QUALITY, optimize=True)


def _is_blank_frame(frame) -> bool:
    """Return True if frame is all-black, all-white, or a uniform solid color."""
    import cv2

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    mean = float(gray.mean())
    std = float(gray.std())
    # All-black (mean < 8), all-white (mean > 247), or uniform/solid (std < 12)
    return bool(mean < 8.0 or mean > 247.0 or std < 12.0)


def _guess_mime(path: str) -> str:
    mime, _ = mimetypes.guess_type(path)
    if mime:
        return mime
    ext = os.path.splitext(path)[1].lower()
    return {
        ".mp4": "video/mp4",
        ".webm": "video/webm",
        ".mov": "video/quicktime",
        ".mkv": "video/x-matroska",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(ext, "application/octet-stream")


# The imports this process is running. A job another process left "running" in an
# account's database when it stopped has no thread behind it any more.
_live_imports: set[str] = set()


def _refuse_import_in_progress(conn: sqlite3.Connection) -> None:
    """409 while an import of this account runs; closes the ones a stop left open."""
    for job in import_review.unfinished_jobs(conn):
        if job["status"] not in {"queued", "running"}:
            continue
        if job["id"] in _live_imports:
            raise HTTPException(409, "Já existe uma importação em andamento nesta biblioteca")
        import_review.update_job(
            conn,
            job["id"],
            status="failed",
            error_message="O servidor parou durante a importação. Envie os arquivos de novo.",
            finished_at=datetime.now(dt.UTC).isoformat(),
        )


def _set_import_progress(done: int, total: int, current: str) -> None:
    _import_job.update(done=done, total=total, current=current)


def _run_import_job(
    job_id: str,
    sources: list[Path],
    settings: dict[str, Any],
    cleanup: Path | None,
    *,
    explicit_files: list[Path] | None = None,
    dedup_enabled: bool = True,
) -> None:
    try:
        from core.indexing.indexer import (
            IndexerConfig,
            create_faiss_indices,
            process_images,
            resolve_device,
        )

        _import_job.update(
            id=job_id,
            status="running",
            done=0,
            total=0,
            imported=0,
            quarantined=0,
            current="",
            message="Carregando modelos e preparando importação.",
            started_at=datetime.now(dt.UTC).isoformat(),
            finished_at=None,
        )
        with _import_db() as conn:
            import_review.update_job(conn, job_id, status="running", message="Carregando modelos…")
        engine = getattr(_get_backend(), "engine", None)
        db_path = Path(str(getattr(engine, "db_path", _active_config["db_path"])))
        total_imported = 0
        total_quarantined = 0
        for source in sources:
            config = IndexerConfig(
                media_dir=source,
                db_path=db_path,
                model_name=str(settings["model_name"]),
                batch_size=int(settings["batch_size"]),
                device=resolve_device(str(settings["device"])),
                recursive=bool(settings["recursive"]),
                limit=None,
                rebuild_faiss_only=False,
                caption_model=str(settings["caption_model"]),
                whisper_model=str(settings["whisper_model"]),
                sample_manifest=None,
                library_name=str(settings["library_name"]),
                library_root=Path(str(settings["library_root"])),
                copy_to_library=bool(settings["copy_to_library"]),
                extract_faces=not bool(settings.get("low_resource", False)),
            )
            result = process_images(
                config,
                progress_callback=_set_import_progress,
                job_id=job_id,
                dedup_enabled=dedup_enabled,
                explicit_files=explicit_files,
            )
            total_imported += int(result.get("imported", 0))
            total_quarantined += int(result.get("quarantined", 0))
        create_faiss_indices(db_path, str(settings["model_name"]))
        # Apply only the imported items to the running backend; rebuild it only
        # when the import switched the library to another model.
        if _multiuser_enabled():
            user = _current_user()
            if user is not None:
                app.state.backend_registry.catch_up(user.id)
        elif str(settings["model_name"]) == str(_active_config.get("model_name")) and _backend is not None:
            _refresh_backend_metadata()
        else:
            _reload_backend({"model_name": str(settings["model_name"])})
        done_msg = (
            f"Importação concluída: {total_imported} nova(s), {total_quarantined} em revisão."
        )
        finished = datetime.now(dt.UTC).isoformat()
        _import_job.update(
            status="completed",
            imported=total_imported,
            quarantined=total_quarantined,
            message=done_msg,
            finished_at=finished,
        )
        with _import_db() as conn:
            import_review.update_job(
                conn,
                job_id,
                status="completed",
                imported=total_imported,
                quarantined=total_quarantined,
                message=done_msg,
                finished_at=finished,
            )
    except BaseException as exc:
        finished = datetime.now(dt.UTC).isoformat()
        # An unavailable source (folder unmounted / disappeared) is *pausable*, not a
        # failure: keep the job resumable so it picks up where it stopped once the
        # folder is back (on restart, or when the user re-imports it).
        paused = type(exc).__name__ == "ImportSourceUnavailable"
        if paused:
            msg = "Pasta de origem inacessível (desmontada?). Importação pausada — será retomada quando a pasta voltar."
            _import_job.update(status="interrupted", message=msg, finished_at=finished)
            try:
                with _import_db() as conn:
                    import_review.update_job(
                        conn,
                        job_id,
                        status="interrupted",
                        error_message=msg,
                    )
            except Exception:
                pass
        else:
            _import_job.update(status="failed", message=str(exc), finished_at=finished)
            try:
                with _import_db() as conn:
                    import_review.update_job(
                        conn,
                        job_id,
                        status="failed",
                        error_message=str(exc),
                        finished_at=finished,
                    )
            except Exception:
                pass
    finally:
        _live_imports.discard(job_id)
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)


def _resume_unfinished_imports() -> None:
    """Re-launch an import left running/queued by a previous (crashed) process.

    Relies on the indexer's skip-sets (already-imported media + queued review rows)
    so it picks up where it stopped without re-importing. Only folder sources that
    still exist can resume; upload temp dirs are gone after a restart.
    """
    try:
        with _import_db() as conn:
            jobs = import_review.unfinished_jobs(conn)
    except Exception:
        return
    for job in jobs:
        try:
            raw_sources = [Path(s) for s in json.loads(job.get("source") or "[]")]
            settings = json.loads(job.get("settings") or "{}")
        except Exception:
            raw_sources, settings = [], {}
        present = [s for s in raw_sources if s.exists() and s.is_dir()]
        if not raw_sources or not settings:
            # No source/settings recorded → genuinely unrecoverable.
            with _import_db() as conn:
                import_review.update_job(
                    conn,
                    job["id"],
                    status="failed",
                    error_message="Sem origem/configuração para retomar.",
                    finished_at=datetime.now(dt.UTC).isoformat(),
                )
            continue
        if not present:
            # Sources configured but not mounted yet → wait, don't fail. The job stays
            # 'interrupted' so a later restart (or re-import of the folder) resumes it.
            with _import_db() as conn:
                import_review.update_job(
                    conn,
                    job["id"],
                    status="interrupted",
                    error_message="Aguardando a pasta de origem ficar acessível para retomar.",
                )
            _import_job.update(
                id=job["id"],
                status="interrupted",
                imported=int(job.get("imported", 0)),
                quarantined=int(job.get("quarantined", 0)),
                message="Importação pausada: aguardando a pasta de origem ficar acessível.",
            )
            print(f"[iris] Importação {job['id'][:8]} aguardando pasta acessível")
            continue
        _import_job.update(
            id=job["id"],
            status="queued",
            done=int(job.get("done", 0)),
            total=int(job.get("total", 0)),
            imported=int(job.get("imported", 0)),
            quarantined=int(job.get("quarantined", 0)),
            message="Retomando importação interrompida.",
        )
        print(f"[iris] Retomando importação interrompida {job['id'][:8]}")
        threading.Thread(
            target=_run_import_job,
            args=(job["id"], present, settings, None),
            daemon=True,
            name=f"iris-import-{job['id'][:8]}",
        ).start()
        break  # only one import runs at a time


# ── Page routes ───────────────────────────────────────────────────────────────


@app.get("/login", response_class=HTMLResponse)
async def serve_login():
    if _setup_required():
        return RedirectResponse("/setup", status_code=303)
    if not _multiuser_enabled():
        return RedirectResponse("/", status_code=303)
    return HTMLResponse(
        (static_dir / "login.html").read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/setup", response_class=HTMLResponse)
async def serve_setup():
    if not _setup_required():
        return RedirectResponse("/", status_code=303)
    return HTMLResponse(
        (static_dir / "setup.html").read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/healthz", response_model=HealthOut)
async def healthz():
    """Unauthenticated liveness/readiness probe; never reveals library details."""
    return {
        "status": "setup_required" if _setup_required() else "ok",
        "mode": "multiuser" if _multiuser_enabled() else "legacy",
        # A random identifier: lets a paired device recognise this server at any address.
        # Created at startup; a probe only reads it.
        "instance_id": pairing.read_instance_id(_DATA_DIR),
        # The short code of the key paired devices verify, for `server.sh status`
        # and for comparing with the app. Public: the TLS certificate carries the key.
        "identity_code": getattr(app.state, "identity_code", None),
        # Which clients this server serves (core/instance/compat.py): readable before signing in.
        **compat.describe(),
    }


@app.get("/api/version")
async def api_version():
    """This server's version and protocol, and the versions of the programs it hands out.

    Public, like /healthz: a client checks it before anything else, and an
    outdated one must still be able to read it.
    """
    return {
        "version": _IRIS_VERSION,
        **compat.describe(),
        # iris-sync updates itself from the copy this server serves.
        "iris_sync": {"version": _iris_sync_version()},
    }


def _iris_sync_version() -> str | None:
    script = Path(__file__).resolve().parent / "desktop" / "iris_sync.py"
    try:
        match = re.search(r'^VERSION = "([^"]+)"', script.read_text(encoding="utf-8"), re.MULTILINE)
    except OSError:
        return None
    return match.group(1) if match else None


@app.get("/", response_class=HTMLResponse)
async def serve_index():
    return HTMLResponse(
        (template_dir / "index.html").read_text(),
        headers={"Cache-Control": "no-store"},
    )


# ── Info ──────────────────────────────────────────────────────────────────────


def _missing_count(backend: SearchBackend, total: int) -> int:
    """Count records whose file is gone: one stat per item once, then only for new items."""
    del total  # kept for callers; the followed catalogue state tells states apart
    return int(_missing_count_cache.get(_backend_base_key(backend), _catalogue(backend)).counts.get(True, 0))


def _missing_labels(records, positions: np.ndarray) -> list[bool | None]:
    return [
        True if not path or not os.path.exists(path) else None
        for path in _paths_at(records, positions)
    ]


def _has_similar_search(backend: SearchBackend) -> bool:
    """Similar search compares stored vectors and needs no live AI model."""
    if _LOAD_MODEL and model_host.policy().mode != "off":
        return True
    engine = getattr(backend, "engine", None)
    if engine is None:
        return False
    matrix = getattr(engine, "image_matrix", None)
    if matrix is None:
        return False
    present = getattr(matrix, "present", None)
    if present is not None:
        return bool(np.any(present))
    return len(matrix) > 0


@app.get("/api/info", response_model=ServerInfoOut)
def get_info(check_missing: int = Query(0)):
    backend = _get_backend()
    with trace("api.info"):
        # extension_counts is pure in-memory (cheap). The missing-file scan does
        # one stat() per record, so it's opt-in (the stats panel asks for it) and
        # cached — the sidebar's frequent /api/info stays syscall-free.
        records = backend.get_all_records()
        extension_counts = _extension_counts(backend)
        # Reads a column of every row: for the stats panel too.
        fingerprint_coverage = _fingerprint_coverage(backend) if check_missing else {}
        total = backend.get_total_records()
        missing_count = None
        if check_missing:
            missing_count = (
                0 if not records else _missing_count(backend, total)
            )
        user = _current_user()
        private_library = _multiuser_enabled()
        return {
            "total_records": total,
            "db_path": "" if user else str(_active_config["db_path"]),
            "media_root": "" if user else str(_active_config["media_root"]),
            "model_name": (
                model_migration.library_model(user.db_path, user.model_name)
                if user
                else str(_active_config["model_name"])
            ),
            "load_model": bool(_active_config["load_model"]),
            "multiuser": _multiuser_enabled(),
            "current_user": (
                {
                    "username": user.username,
                    "display_name": user.display_name,
                    "is_admin": user.is_admin,
                }
                if user
                else None
            ),
            "has_concepts": backend.has_concept_tables(),
            "has_faces": backend.has_face_tables(),
            "missing_count": missing_count,
            "extension_counts": extension_counts,
            "fingerprint_coverage": fingerprint_coverage,
            "databases": [] if user else _available_databases(),
            "capabilities": {
                "semantic_search": _LOAD_MODEL and model_host.policy().mode != "off",
                "annotation_synonyms": _query_phrase_encoder(backend) is not None,
                "query_may_leave": _query_may_leave(backend),
                "image_search": _LOAD_MODEL and model_host.policy().mode != "off",
                "similar_search": _has_similar_search(backend),
                "face_search": _LOAD_MODEL and backend.has_face_tables(),
                "host_administration": not private_library,
                "folder_import": not private_library,
                "host_backup": not private_library,
                "open_host_folder": not private_library,
                "webchat_enrichment": not private_library,
            },
        }


@app.post("/api/settings", response_model=OkOut)
async def update_settings(
    db_path: str = Form(...),
    media_root: str = Form(...),
    model_name: str = Form(DEFAULT_MODEL),
):
    _require_admin()
    if _multiuser_enabled():
        raise HTTPException(
            409, "As bibliotecas privadas não podem trocar de caminho pela interface"
        )
    candidate_db = Path(db_path)
    if not candidate_db.is_absolute() and candidate_db.parts[:1] != (_DATA_DIR.name,):
        candidate_db = _DATA_DIR / candidate_db
    if candidate_db.suffix.lower() != ".db":
        raise HTTPException(400, "O banco precisa ser um arquivo .db")
    candidate_db.parent.mkdir(parents=True, exist_ok=True)
    backend = await run_in_threadpool(
        _reload_backend,
        {
            "db_path": str(candidate_db),
            "media_root": str(Path(media_root).expanduser()),
            "model_name": model_name.strip() or DEFAULT_MODEL,
        },
    )
    return {"ok": True, "total_records": backend.get_total_records()}


@app.get("/api/filesystem", response_model=FilesystemOut)
def browse_filesystem(path: str = Query("")):
    _require_admin()
    current = Path(path).expanduser() if path.strip() else Path.home()
    try:
        current = current.resolve()
        if not current.exists() or not current.is_dir():
            raise HTTPException(404, "Pasta não encontrada")
        directories = sorted(
            (
                {"name": child.name, "path": str(child)}
                for child in current.iterdir()
                if child.is_dir() and not child.name.startswith(".")
            ),
            key=lambda item: item["name"].lower(),
        )
    except PermissionError as exc:
        raise HTTPException(403, "Sem permissão para listar esta pasta") from exc
    return {
        "path": str(current),
        "parent": str(current.parent),
        "directories": directories,
    }


@app.post("/api/open-folder", response_model=OkOut)
async def open_folder(path: str = Form(...)):
    _require_admin()
    target = Path(path).expanduser()
    try:
        target = target.resolve()
    except OSError as exc:
        raise HTTPException(400, "Caminho inválido") from exc
    if target.is_file():
        target = target.parent
    if not target.exists() or not target.is_dir():
        raise HTTPException(404, "Pasta não encontrada")
    try:
        _open_folder_in_file_manager(target)
    except FileNotFoundError as exc:
        raise HTTPException(500, "Gerenciador de arquivos não encontrado neste ambiente") from exc
    except OSError as exc:
        raise HTTPException(500, f"Não foi possível abrir a pasta: {exc}") from exc
    return {"ok": True, "path": str(target)}


@app.get("/api/import/status", response_model=ImportStatusOut)
def import_status():
    if _multiuser_enabled():
        try:
            with _import_db() as conn:
                job = import_review.latest_job(conn)
            if job:
                return {
                    "id": job["id"],
                    "status": job["status"],
                    "done": job["done"],
                    "total": job["total"],
                    "imported": job["imported"],
                    "quarantined": job["quarantined"],
                    "current": "",
                    "message": job["message"],
                }
        except Exception:
            pass
        return {
            "id": None,
            "status": "idle",
            "done": 0,
            "total": 0,
            "imported": 0,
            "quarantined": 0,
            "current": "",
            "message": "",
        }
    if _import_job.get("id"):
        return dict(_import_job)
    # No in-memory job (e.g. fresh process): hydrate from the persisted job row.
    try:
        with _import_db() as conn:
            job = import_review.latest_job(conn)
        if job:
            return {
                "id": job["id"],
                "status": job["status"],
                "done": job["done"],
                "total": job["total"],
                "imported": job["imported"],
                "quarantined": job["quarantined"],
                "current": "",
                "message": job["message"],
            }
    except Exception:
        pass
    return dict(_import_job)


_IMPORT_CAPTION_MODEL = "microsoft/Florence-2-large"
_IMPORT_WHISPER_MODEL = "tiny"


@app.post("/api/import", response_model=ImportStartedOut)
async def start_import(
    folder: str = Form(""),
    files: Annotated[list[UploadFile] | None, File()] = None,
    recursive: bool = Form(True),
    library_name: str = Form("default"),
    library_root: str = Form("data/library"),
    copy_to_library: bool = Form(True),
    batch_size: int = Form(8),
    device: str = Form("auto"),
    caption_model: str = Form(_IMPORT_CAPTION_MODEL),
    whisper_model: str = Form(_IMPORT_WHISPER_MODEL),
    low_resource: bool = Form(False),
):
    # Development/load-lab mode deliberately avoids a hidden model download or
    # heavyweight indexer process after accepting a multipart request. FastAPI
    # has already parsed the body at this point, so request-size/network limits
    # can still be exercised without unexpectedly consuming CPU/RAM in a fast
    # local sandbox.
    if not _LOAD_MODEL:
        raise HTTPException(409, "Indexing is disabled because IRIS_LOAD_MODEL=0")
    if _multiuser_enabled():
        with _import_db() as conn:
            _refuse_import_in_progress(conn)
    elif _import_job["status"] in {"queued", "running"}:
        raise HTTPException(409, "Já existe uma importação em andamento")
    if batch_size < 1 or batch_size > 64:
        raise HTTPException(400, "Batch size deve ficar entre 1 e 64")
    if device not in {"auto", "cuda", "mps", "cpu"}:
        raise HTTPException(400, "Dispositivo inválido")

    sources: list[Path] = []
    if _multiuser_enabled() and folder.strip():
        raise HTTPException(403, "Importe arquivos pelo envio; pastas do servidor são restritas")
    if folder.strip():
        source = Path(folder).expanduser().resolve()
        if not source.exists() or not source.is_dir():
            raise HTTPException(400, "Pasta de importação não encontrada")
        sources.append(source)

    cleanup: Path | None = None
    if files:
        if len(files) > _MAX_UPLOAD_FILES:
            raise HTTPException(413, "Quantidade de arquivos excede o limite configurado")
        user = _current_user()
        upload_root = (
            (user.db_path.parent / "import_uploads") if user else (_DATA_DIR / "import_uploads")
        )
        upload_root.mkdir(parents=True, exist_ok=True)
        cleanup = Path(tempfile.mkdtemp(prefix="iris-", dir=upload_root))
        # The usage counter, not a walk of the media folder (constant time).
        remaining_bytes = (
            max(0, SyncUploadService.remaining_quota(user, _ACCOUNT_QUOTA_BYTES))
            if user else _ACCOUNT_QUOTA_BYTES
        )
        try:
            for upload in files:
                name = Path(upload.filename or "upload")
                destination = cleanup / name.name
                number = 2
                while destination.exists():  # two cameras both have an IMG_0001.jpg
                    destination = cleanup / f"{name.stem} ({number}){name.suffix}"
                    number += 1
                written = await _write_upload_limited(upload, destination, remaining_bytes)
                remaining_bytes -= written
        except Exception:
            shutil.rmtree(cleanup, ignore_errors=True)
            raise
        sources.append(cleanup)

    if not sources:
        raise HTTPException(400, "Escolha uma pasta ou envie arquivos")

    # Reversibility: snapshot the catalog before a (re)index changes it.
    await run_in_threadpool(maybe_auto_snapshot, "pre-import")

    job_id = uuid.uuid4().hex
    user = _current_user()
    model_name = (
        LOW_RESOURCE_MODEL
        if low_resource
        else (
            model_migration.library_model(user.db_path, user.model_name)
            if user else str(_active_config["model_name"])
        )
    )
    if user and not user.is_admin:
        # A model named here is downloaded and loaded by the server: which ones
        # it runs is the administrator's choice. A member may only go without.
        caption_model = "none" if caption_model.strip() == "none" else _IMPORT_CAPTION_MODEL
        whisper_model = "none" if whisper_model.strip() == "none" else _IMPORT_WHISPER_MODEL
    settings = {
        "recursive": recursive,
        "library_name": "media" if user else (library_name.strip() or "default"),
        "library_root": str(user.media_root.parent)
        if user
        else (library_root.strip() or "data/library"),
        "copy_to_library": True if user else copy_to_library,
        "batch_size": 1 if low_resource else batch_size,
        "device": "cpu" if low_resource else device,
        "caption_model": "none" if low_resource else caption_model.strip() or "none",
        "whisper_model": "none" if low_resource else whisper_model.strip() or "none",
        "model_name": model_name,
        "low_resource": low_resource,
    }
    _import_job.update(
        id=job_id,
        status="queued",
        done=0,
        total=0,
        imported=0,
        quarantined=0,
        message="Importação na fila.",
    )
    _live_imports.add(job_id)
    with _import_db() as conn:
        import_review.create_job(
            conn, job_id, json.dumps([str(s) for s in sources]), json.dumps(settings)
        )
    context = contextvars.copy_context()
    threading.Thread(
        target=context.run,
        args=(_run_import_job, job_id, sources, settings, cleanup),
        daemon=True,
        name=f"iris-import-{job_id[:8]}",
    ).start()
    return {"ok": True, "job_id": job_id}


# ── Import review (deduplication quarantine) ────────────────────────────────────


@app.get("/api/import/review", response_model=ImportReviewOut)
def import_review_list(
    detection: str = Query(""),
    limit: int = Query(200),
    offset: int = Query(0),
):
    with _import_db() as conn:
        counts = import_review.counts_by_detection(conn)
        items = import_review.list_items(
            conn, detection=detection or None, limit=max(1, min(limit, 500)), offset=max(0, offset)
        )
    records_by_id = records_by_ids(
        _get_backend().get_all_records(), (item.get("match_meme_id") for item in items)
    )
    enriched = []
    for item in items:
        match = records_by_id.get(item.get("match_meme_id")) if item.get("match_meme_id") else None
        enriched.append(
            {
                "id": item["id"],
                "detection": item["detection"],
                "candidate_path": item["candidate_path"],
                "candidate_filename": os.path.basename(item["candidate_path"]),
                "candidate_thumb_url": (
                    f"/api/import/review/{item['id']}/thumb" if item["has_thumb"] else ""
                ),
                "candidate_full_url": f"/api/import/review/{item['id']}/full",
                "match_meme_id": item.get("match_meme_id"),
                "match_filename": os.path.basename(match.arquivo) if match else "",
                "match_thumb_url": _thumbnail_url(match) if match else "",
                "match_full_url": (
                    "/media/" + match.resolved_path.lstrip("/")
                    if match and match.resolved_path
                    else ""
                ),
                "score": round(float(item["score"]), 4),
            }
        )
    categories = [
        {
            "detection": d,
            "label": import_review.DETECTION_LABELS.get(d, d),
            "count": counts.get(d, 0),
        }
        for d in import_review.DETECTIONS
        if counts.get(d, 0)
    ]
    return {"categories": categories, "total": sum(counts.values()), "items": enriched}


@app.get("/api/import/suggestions", response_model=ImportSuggestionsOut)
def import_suggestions(job_id: str = Query("")):
    """Collection suggestions from the metadata of the most-recent import (or job_id)."""
    from core.indexing import import_suggestions as suggest_mod

    with _import_db() as conn:
        job = import_review.get_job(conn, job_id) if job_id else import_review.latest_job(conn)
        since = (job or {}).get("created_at", "")
        suggestions = suggest_mod.suggest_collections(conn, since=since) if since else []
    return {"job_id": (job or {}).get("id", ""), "suggestions": suggestions}


@app.post("/api/collections/from-suggestion", response_model=CollectionFromSuggestionOut)
def create_collection_from_suggestion(
    name: str = Form(...),
    db_ids: str = Form(...),
):
    """Create (or reuse) a collection by name and add the suggested members to it."""
    backend = _get_backend()
    name = name.strip()
    ids = [int(x) for x in db_ids.split(",") if x.strip().isdigit()]
    if not name or not ids:
        raise HTTPException(400, "Nome e itens são obrigatórios.")
    with trace("api.collections.from_suggestion"):
        existing = {c["name"]: c["id"] for c in backend.list_collections()}
        col_id = existing.get(name)
        if col_id is None:
            col_id = backend.engine.create_collection(name)
        added = backend.add_records_to_collection(ids, col_id)
        return {"collection_id": col_id, "name": name, "added": added}


@app.get("/api/import/review/{item_id}/thumb")
def import_review_thumb(request: Request, item_id: int):
    from core.imaging.http_cache import PER_ACCOUNT, cached_bytes_response

    with _import_db() as conn:
        blob = import_review.get_thumb(conn, item_id)
    if not blob:
        raise HTTPException(404, "Sem miniatura")
    return cached_bytes_response(
        request, blob, media_type="image/jpeg", cache_control=PER_ACCOUNT
    )


@app.get("/api/import/review/{item_id}/full")
def import_review_full(request: Request, item_id: int):
    """Serve the candidate file at full size for the review lightbox.

    The candidate isn't in the DB (it's a pending import), so it can't go through
    /media. Serve it straight from its recorded path; if the file is gone (e.g. the
    source was unmounted), fall back to the stored thumbnail so the panel still works.
    """
    from core.imaging.http_cache import (
        PER_ACCOUNT,
        cached_bytes_response,
        cached_file_response,
        original_file_headers,
    )

    with _import_db() as conn:
        row = conn.execute(
            "SELECT candidate_path FROM import_review WHERE id = ?", (item_id,)
        ).fetchone()
        path = row[0] if row else None
        if path and os.path.exists(path):
            mime = _guess_mime(path)
            return cached_file_response(
                request, path, media_type=mime, cache_control=PER_ACCOUNT,
                headers=original_file_headers(mime),
            )
        blob = import_review.get_thumb(conn, item_id)
    if not blob:
        raise HTTPException(404, "Arquivo indisponível")
    return cached_bytes_response(
        request, blob, media_type="image/jpeg", cache_control=PER_ACCOUNT
    )


@app.post("/api/import/review/resolve", response_model=OkOut)
def import_review_resolve(
    ids: str = Form(""),
    detection: str = Form(""),
    action: str = Form("ignore"),
):
    if action not in {"ignore", "trash", "import"}:
        raise HTTPException(400, "Ação inválida")
    if _multiuser_enabled() and action == "import":
        # The legacy coalesced queue is process-global. Do not let it cross a
        # library boundary; a per-library queue will replace it in a follow-up.
        raise HTTPException(
            409, "Importar itens em revisão ainda não está disponível em bibliotecas privadas"
        )
    with _import_db() as conn:
        id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()]
        if detection and not id_list:
            id_list = import_review.ids_for_detection(conn, detection)
        items = import_review.items_for_ids(conn, id_list)
        if not items:
            raise HTTPException(404, "Nenhum item pendente encontrado")
        item_ids = [it["id"] for it in items]

        if action == "ignore":
            resolved = import_review.mark_resolved(conn, item_ids, "ignored")
            # Remember the decision so re-imports skip these instantly.
            import_review.ledger_mark_paths(conn, [it["candidate_path"] for it in items], "ignored")
            return {"ok": True, "resolved": resolved}

        if action == "trash":
            # Better evidence than the gallery has: the quarantine already knows
            # which catalogue item this candidate matched, so the equivalence is
            # recorded, not inferred.
            try:
                _remember_quarantined_before_removal(items)
            except Exception as exc:
                logger.error("equivalence graph: recusando remover sem registrar: %s", exc)
                raise HTTPException(
                    503, "Não foi possível registrar as evidências antes de remover"
                ) from exc
            moved, failed = move_to_trash([it["candidate_path"] for it in items])
            trashed = set(moved)
            _mark_removed_in_graph(
                [
                    it["candidate_hash"]
                    for it in items
                    if it.get("candidate_hash") and it["candidate_path"] in trashed
                ]
            )
            resolved = import_review.mark_resolved(conn, item_ids, "trashed")
            import_review.ledger_mark_paths(conn, [it["candidate_path"] for it in items], "trashed")
            return {"ok": True, "resolved": resolved, "moved": len(moved), "failed": len(failed)}

    # action == "import": queue the candidates for force-indexing (dedup off).
    # Enqueuing (not launching one job per click) is what lets the user click
    # "import anyway" through many items in a row without waiting / hitting 409.
    paths = [Path(it["candidate_path"]) for it in items if Path(it["candidate_path"]).exists()]
    if not paths:
        raise HTTPException(400, "Nenhum arquivo disponível para importar")
    with _import_db() as conn:
        import_review.mark_resolved(conn, item_ids, "imported")
        import_review.ledger_mark_paths(conn, [str(p) for p in paths], "imported")
    depth = _enqueue_forced_import(paths)
    return {"ok": True, "imported_files": len(paths), "queued": depth}


def _enqueue_forced_import(paths: list[Path]) -> int:
    """Queue files to be force-indexed (dedup off) by the single drain worker.

    Returns the queue depth after enqueuing. Rapid per-item "import anyway" clicks
    coalesce into a few batches instead of one blocking job per click.
    """
    global _forced_worker_running
    started = False
    with _forced_lock:
        _forced_queue.extend(str(p) for p in paths)
        depth = len(_forced_queue)
        if not _forced_worker_running:
            _forced_worker_running = True
            started = True
    if started:
        threading.Thread(
            target=_forced_import_worker, daemon=True, name="iris-forced-import"
        ).start()
    return depth


def _forced_import_worker() -> None:
    """Drain the forced-import queue in coalesced batches, one batch at a time."""
    global _forced_worker_running
    try:
        while True:
            # Debounce: let a burst of clicks pile up so they index together.
            time.sleep(1.2)
            with _forced_lock:
                batch = list(dict.fromkeys(_forced_queue))  # dedupe, keep order
                _forced_queue.clear()
                if not batch:
                    _forced_worker_running = False
                    return
            # Defer to a normal (non-forced) import if one is in flight.
            while _import_job.get("status") in {"queued", "running"} and not _import_job.get(
                "forced"
            ):
                time.sleep(0.5)
            paths = [Path(p) for p in batch if Path(p).exists()]
            if paths:
                _run_forced_import_batch(paths)
    finally:
        with _forced_lock:
            _forced_worker_running = False


def _run_forced_import_batch(paths: list[Path]) -> None:
    """Synchronously force-index a batch of files even if flagged as duplicates."""
    job_id = uuid.uuid4().hex
    try:
        common = Path(os.path.commonpath([str(p) for p in paths]))
        media_dir = common if common.is_dir() else common.parent
    except Exception:
        media_dir = paths[0].parent
    settings = {
        "recursive": False,
        "library_name": "default",
        "library_root": "data/library",
        "copy_to_library": True,
        "batch_size": 8,
        "device": "auto",
        "caption_model": "microsoft/Florence-2-large",
        "whisper_model": "tiny",
        "model_name": str(_active_config["model_name"]),
    }
    _import_job.update(
        id=job_id,
        status="queued",
        done=0,
        total=0,
        imported=0,
        quarantined=0,
        forced=True,
        message="Importando itens marcados como “importar mesmo assim”.",
    )
    with _import_db() as conn:
        import_review.create_job(conn, job_id, json.dumps([str(media_dir)]), json.dumps(settings))
    try:
        _run_import_job(
            job_id,
            [media_dir],
            settings,
            None,
            explicit_files=paths,
            dedup_enabled=False,
        )
    finally:
        _import_job["forced"] = False


# ── Backup: versioned catalog snapshots (external destination) ──────────────────


def _active_db_path() -> Path:
    return Path(str(_active_config["db_path"]))


def _weights_path() -> Path:
    return _DATA_DIR / "best_weights.json"


def _library_root() -> Path:
    """Resolve the active media library root (storage_path is relative to it)."""
    try:
        with sqlite3.connect(str(_active_db_path())) as conn:
            row = conn.execute(
                "SELECT root_path FROM media_libraries ORDER BY id LIMIT 1"
            ).fetchone()
        if row and row[0]:
            return Path(row[0])
    except Exception:
        pass
    return _DATA_DIR / "library" / "default"


def _safe_snapshot_name(name: str) -> bool:
    return name.endswith(backup_mod.SNAPSHOT_SUFFIX) and "/" not in name and ".." not in name


def _rebuild_faiss(db_path: Path, model_name: str) -> None:
    from core.indexing.indexer import create_faiss_indices

    create_faiss_indices(Path(db_path), model_name or str(_active_config["model_name"]))


def _do_snapshot(reason: str, cfg: dict) -> dict:
    info = backup_mod.catalog_snapshot(
        _active_db_path(),
        cfg["backup_dir"],
        weights_path=_weights_path(),
        model_name=str(_active_config["model_name"]),
        reason=reason,
    )
    backup_mod.apply_retention(cfg["backup_dir"], int(cfg.get("backup_keep_last") or 0))
    return info


def maybe_auto_snapshot(reason: str) -> dict | None:
    """Take a pre-op catalog snapshot if auto-backup is on. Never raises (best effort)."""
    try:
        cfg = app_config.load()
        if not cfg.get("backup_auto") or not cfg.get("backup_dir"):
            return None
        if not app_config.validate_backup_dir(cfg["backup_dir"], _DATA_DIR).get("ok"):
            return None
        return _do_snapshot(reason, cfg)
    except Exception as exc:
        print(f"[iris] auto-snapshot ({reason}) falhou: {exc}")
        return None


def _do_restore(snap: Path, mode: str) -> dict:
    return backup_mod.restore_snapshot(
        snap,
        db_path=_active_db_path(),
        weights_path=_weights_path(),
        mode=mode,
        rebuild_faiss=_rebuild_faiss,
        model_name=str(_active_config["model_name"]),
    )


app.state.legacy_backup_operations = BackupRouteOperations(
    data_dir=_DATA_DIR,
    active_db_path=_active_db_path,
    library_root=_library_root,
    safe_snapshot_name=_safe_snapshot_name,
    do_snapshot=_do_snapshot,
    maybe_auto_snapshot=maybe_auto_snapshot,
    do_restore=_do_restore,
    reload_backend=_reload_backend,
)


# ── Records (paginated gallery) ───────────────────────────────────────────────


def _sort_key_for(sort_by: str):
    def _key(r: IndexRecord) -> object:
        if sort_by == "nome":
            return r.arquivo.lower()
        if sort_by == "data":
            return r.file_mtime or 0.0
        if sort_by == "tamanho":
            return r.file_size or 0
        if sort_by == "tipo":
            return os.path.splitext(r.arquivo)[1].lower()
        return r.db_id or r.index  # importacao

    return _key


def _sorted_records(backend: SearchBackend, sort_by: str, sort_asc: int) -> Sequence[int]:
    """Catalogue positions sorted by the given criteria, following the catalogue.

    The sort is the O(N log N) cost paid on every page nav (the gallery prefetches
    ±1 page). It is made once per view; after a catch-up only the items that
    came in or changed are placed (core/catalog_views). The import order of a
    catalogue kept in id order is its positions, and needs no sort at all.
    """
    records = _catalogue(backend)
    if (
        isinstance(records, RecordCatalog)
        and sort_by not in _ORDERED_COLUMNS
        and isinstance(records.id_positions, IdPositions)
        and (not len(records) or int(records.columns.db_id[0]) > 0)
    ):
        return range(len(records)) if sort_asc else range(len(records) - 1, -1, -1)
    order = _sorted_records_cache.get(
        (_backend_base_key(backend), sort_by, int(bool(sort_asc))), records, not bool(sort_asc), sort_by
    )
    return order.listed()


_ORDERED_COLUMNS = frozenset({"nome", "data", "tamanho", "tipo"})


def _order_keys(records, positions: np.ndarray, sort_by: str) -> list[object]:
    """The sort key of each position, as the gallery orders by it."""
    records = _unwrapped(records)
    if not isinstance(records, RecordCatalog):
        record_key = _sort_key_for(sort_by)
        return [record_key(records[position]) for position in positions.tolist()]
    columns = records.columns
    if sort_by == "nome":
        return [str(columns.arquivo[p]).lower() for p in positions.tolist()]
    if sort_by == "data":
        return [0.0 if value != value else float(value) for value in columns.file_mtime[positions].tolist()]
    if sort_by == "tamanho":
        return [max(int(value), 0) for value in columns.file_size[positions].tolist()]
    if sort_by == "tipo":
        return [os.path.splitext(str(columns.arquivo[p]))[1].lower() for p in positions.tolist()]
    return [int(db_id) or int(p) for db_id, p in zip(columns.db_id[positions].tolist(), positions.tolist(), strict=True)]


def _filter_records(
    record_indices: list[int],
    backend: SearchBackend,
    options: SearchOptions,
) -> list[int]:
    """Keep positions matching live filters without retaining record objects."""
    # The normal gallery has no filter. Its sorted positions are already the
    # answer, so walking the entire catalogue would merely materialise and
    # discard every record before returning one page.
    if options.media_type == "all" and not options.collection_ids and not options.concept_ids:
        return record_indices

    media_only = not options.collection_ids and not options.concept_ids
    cache_key = None
    if media_only:
        order_key = (
            ("range", record_indices.start, record_indices.stop, record_indices.step)
            if isinstance(record_indices, range)
            else ("seq", id(record_indices), len(record_indices))
        )
        cache_key = (_backend_cache_key(backend), order_key, options.media_type)
        cached = _filtered_media_type_cache.get(cache_key)
        if cached is not None:
            return cached

    allowed_collections = (
        backend.get_collection_db_ids(options.collection_ids) if options.collection_ids else None
    )
    allowed_concepts = (
        backend.get_concept_db_ids(options.concept_ids) if options.concept_ids else None
    )
    allowed_extensions = media_type_extensions(options.media_type)
    # One vectorised mask over the catalogue (routers/records.keep_mask): a
    # filtered page asked a Python function about every item of the library.
    mask = _keep_mask(
        backend, extensions=allowed_extensions or None, id_sets=(allowed_collections, allowed_concepts)
    )
    if mask is not None:
        result = _narrowed(record_indices, mask)
        if cache_key is not None:
            if len(_filtered_media_type_cache) >= _FILTERED_MEDIA_TYPE_MAX:
                _filtered_media_type_cache.clear()
            _filtered_media_type_cache[cache_key] = result
        return result
    # Name and id come from the resident columns: building each record for
    # them made every item of the catalogue a query once paths were read by id.
    records = backend.get_all_records()
    columns = records.columns if isinstance(records, RecordCatalog) else None

    def name_and_id(index: int) -> tuple[str, int] | None:
        if columns is not None:
            return columns.arquivo[index], int(columns.db_id[index])
        record = backend.get_record(index)
        return (record.arquivo, record.db_id) if record is not None else None

    filtered: list[int] = []
    for index in record_indices:
        found = name_and_id(index)
        if found is None:
            continue
        name, db_id = found
        if allowed_extensions and os.path.splitext(name)[1].lower() not in allowed_extensions:
            continue
        if allowed_collections is not None and db_id not in allowed_collections:
            continue
        if allowed_concepts is not None and db_id not in allowed_concepts:
            continue
        filtered.append(index)
    return filtered


def _library_trash_days() -> int:
    if _multiuser_enabled():
        return int(instance_settings.resolve_all(_USERS_DB)["library_trash_days"].value)
    # A single-user install has no account registry to hold interface choices.
    return _positive_env_int("IRIS_TRASH_DAYS", library_trash.DEFAULT_TRASH_DAYS)


# Monotonic time of the last HTTP request (any client, the AI worker included).
_last_request = time.monotonic()
# A catalogue is rewritten only after this long without a request (see core.catalog.catalog_layout).
_LAYOUT_IDLE_SECONDS = 15 * 60


def _idle() -> bool:
    return time.monotonic() - _last_request >= _LAYOUT_IDLE_SECONDS


def _hourly_upkeep() -> None:
    try:
        _sweep_trash()
    finally:
        try:
            _move_face_thumbnails()
        finally:
            try:
                _rewrite_idle_catalogues()
            finally:
                _relay_idle_thumbnails()


def _move_face_thumbnails() -> None:
    """Move face thumbnails still in a catalogue into its face pack (core.features.face_thumbnails).

    Before the catalogue rewrite of the same upkeep, which then gives their
    pages back; only while the server is idle and no backup runs.
    """
    def proceed() -> bool:
        return _idle() and not app.state.backup_service.running

    for user in list_users(_USERS_DB):
        if not proceed() or not user.db_path.exists():
            return
        try:
            with sqlite3.connect(user.db_path, timeout=30) as conn:
                moved = face_thumbnails.move_out(conn, face_thumbnails.pack_in(user.db_path.parent / "thumbnails"), proceed)
        except sqlite3.Error as exc:
            logger.info("face_thumbnails_move_failed error=%s", type(exc).__name__)
            continue
        if moved:
            print(f"[iris] {moved} miniaturas de rosto movidas para fora do catálogo")


def _rewrite_idle_catalogues() -> None:
    """Rewrite each private catalogue in order once it is due and the server idle.

    Hourly, from the backup scheduler's loop, never while a backup runs; stops
    as soon as a request arrives, so at most one rewrite delays a visitor.
    """
    every = int(instance_settings.resolve_all(_USERS_DB)["catalog_rewrite_every_days"].value)
    if every <= 0:
        return
    for user in list_users(_USERS_DB):
        if not _idle() or app.state.backup_service.running:
            return
        outcome = catalog_layout.rewrite(user.db_path, every_days=every)
        if outcome.rewritten:
            print(f"[iris] catálogo reorganizado em {outcome.seconds:.0f} s "
                  f"({outcome.bytes_before >> 20} → {outcome.bytes_after >> 20} MB)")


# The thread laying thumbnail packs out again, while there is one (core/imaging/thumbnail_relay.py).
_relay_thread: threading.Thread | None = None
_relay_stop = threading.Event()
_relay_gate = PressureGate()


def _may_relay() -> bool:
    """Whether the re-lay goes on: waits while the machine is busy, stops for a visitor or a backup."""
    while _idle() and not app.state.backup_service.running and not _relay_stop.is_set():
        if not _relay_gate.busy():
            return True
        _relay_stop.wait(5)
    return False


def _relay_idle_thumbnails() -> None:
    """Lay each private library's thumbnail pack out again when it is worth it.

    As the catalogues, under the same setting, but in a thread of its own: it
    reads and writes at the lowest priority and may take hours on a hard disk,
    which must not hold up the backup scheduler's loop. Stopped, it goes on
    from where it was the next hour the server is idle.
    """
    global _relay_thread
    if not _idle() or (_relay_thread is not None and _relay_thread.is_alive()):
        return

    def run() -> None:
        make_current_thread_polite()
        try:
            every = int(instance_settings.resolve_all(_USERS_DB)["catalog_rewrite_every_days"].value)
            for user in list_users(_USERS_DB):
                if not _may_relay():
                    return
                thumbs = user.db_path.parent / "thumbnails"
                outcome = thumbnail_relay.relay(thumbs, user.db_path, every_days=every, proceed=_may_relay)
                if outcome.relaid:
                    open_pack(thumbs).release_files()  # the replaced file takes up space while open
                    print(f"[iris] miniaturas reorganizadas em {outcome.seconds:.0f} s "
                          f"({outcome.bytes_before >> 20} → {outcome.bytes_after >> 20} MB)")
        except Exception:
            logger.exception("thumbnail re-lay stopped")

    _relay_stop.clear()
    _relay_thread = threading.Thread(target=run, name="iris-thumbnail-relay", daemon=True)
    _relay_thread.start()


def _sweep_trash() -> None:
    """Purge expired items of every private library and every shared space.

    Hourly, from the backup scheduler's loop, so a trash nobody opens still
    empties on time.
    """
    days = _library_trash_days()
    for user in list_users(_USERS_DB):
        try:
            library_trash.settle_interrupted_moves(user.db_path)
            library_trash.purge_expired(user.db_path, days)
        except (OSError, sqlite3.Error) as exc:
            # One library's trouble must not keep the others' trash.
            logger.warning("trash_sweep_failed user_id=%s error=%s", user.id, type(exc).__name__)
    space_days = app.state.space_storage.trash_days
    for root in sorted((_DATA_DIR / "spaces").glob("*")):
        if (root / "space.db").is_file():
            space_catalog.purge_expired(root, space_days)


def _remember_quarantined_before_removal(items: list[dict]) -> None:
    """Record a rejected import and the item it was judged equal to.

    The candidate never entered the catalogue, so without this its fingerprints
    vanish with the file and a later detector has nothing to bridge from. The
    quarantine knows which catalogue item it matched, so the equivalence here is
    recorded rather than inferred.

    Raises rather than logging, for the same reason as _remember_before_removal:
    the caller must not delete what it could not record.
    """
    if not items:
        return
    # No local catalogue means no graph to preserve, which is a deployment
    # without deduplication rather than a failure to record. Distinguished from
    # a real write failure on purpose: only the latter must stop a deletion.
    if getattr(_get_backend(), "engine", None) is None:
        return
    conn = _backend_connection()
    for item in items:
        candidate_hash = item.get("candidate_hash")
        if not candidate_hash:
            continue
        fingerprints = {}
        if item.get("candidate_phash"):
            fingerprints[equivalence_graph.KIND_PHASH] = item["candidate_phash"]
        member = equivalence_graph.record_member(
            conn,
            content_hash=candidate_hash,
            fingerprints=fingerprints,
            original_path=item.get("candidate_path"),
        )
        matched = _record_for_db_id(item.get("match_meme_id") or 0)
        if matched is None or not matched.content_hash:
            continue
        counterpart = equivalence_graph.record_member(
            conn,
            content_hash=matched.content_hash,
            fingerprints=(
                {equivalence_graph.KIND_PHASH: matched.perceptual_hash}
                if getattr(matched, "perceptual_hash", "")
                else {}
            ),
            media_id=matched.db_id,
            original_path=matched.resolved_path,
        )
        # The quarantine knows which catalogue item this candidate matched,
        # so this equivalence is recorded rather than inferred.
        equivalence_graph.assert_equivalent(
            conn,
            member,
            counterpart,
            provenance=equivalence_graph.PROVENANCE_IMPORT_QUARANTINE,
            confirmed_at=dt.datetime.now(dt.UTC).isoformat(),
        )
    conn.commit()


def _remember_before_removal(records: list[IndexRecord]) -> None:
    """Persist each record's identity and evidence into the equivalence graph.

    Evidence only. No equivalence is asserted here, because nothing in this
    request says the user believes these files are the same picture: the only
    question the interface asked was whether to move them to the trash. An
    earlier version inferred it -- "B was deleted while A survived nearby" -- and
    wrote a permanent edge. On a burst of near-identical frames, deleting the
    blurry one would have declared the whole burst equivalent, and a later
    detector would have inherited that as fact. Asserting equivalence needs an
    action that means it; recording evidence does not.

    Raises rather than logging: the caller must not delete what it could not
    record. Swallowing this would report a successful deletion while quietly
    discarding the only copy of the evidence.
    """
    if not records:
        return
    # No local catalogue means no graph to preserve, which is a deployment
    # without deduplication rather than a failure to record. Distinguished from
    # a real write failure on purpose: only the latter must stop a deletion.
    if getattr(_get_backend(), "engine", None) is None:
        return
    conn = _backend_connection()
    for record in records:
        equivalence_graph.record_member(
            conn,
            content_hash=record.content_hash,
            fingerprints=_record_fingerprints(record),
            media_id=record.db_id,
            original_path=record.resolved_path,
            now=dt.datetime.now(dt.UTC).isoformat(),
        )
    conn.commit()


def _record_fingerprints(record: IndexRecord) -> dict[str, str]:
    if getattr(record, "perceptual_hash", ""):
        return {equivalence_graph.KIND_PHASH: record.perceptual_hash}
    return {}


def _mark_removed_in_graph(content_hashes: list[str]) -> None:
    if not content_hashes:
        return
    try:
        conn = _backend_connection()
        equivalence_graph.mark_removed(conn, content_hashes, dt.datetime.now(dt.UTC).isoformat())
        conn.commit()
    except Exception as exc:
        logger.warning("equivalence graph: falha ao marcar remoção: %s", exc)


# ── Read-ahead (core/search/read_ahead.py) ──────────────────────────────────────────
#
# A served page warms the next one (its rows, the inodes of its originals, its
# thumbnails); an opened item warms its neighbours in the set it was opened from
# (their rows and details, thumbnails and originals: a video only its ends).

_READ_AHEAD_PAGE_ITEMS = 60
_READ_AHEAD_SHOWN_ITEMS = 120
_READ_AHEAD_PAGE_BYTES = 4 * 1024**2
_READ_AHEAD_NEIGHBOUR_BYTES = 24 * 1024**2
_READ_AHEAD_IMAGE_BYTES = 12 * 1024**2
_READ_AHEAD_VIDEO_HEAD = 1024**2
_READ_AHEAD_VIDEO_TAIL = 256 * 1024
_read_ahead_switch: list[float | bool] = [float("-inf"), True]


def _read_ahead_enabled() -> bool:
    """The ``read_ahead`` instance setting, read again at most every few seconds."""
    checked, value = _read_ahead_switch
    now = time.monotonic()
    if now - float(checked) > 5.0:
        try:
            value = instance_settings.resolve_all(_USERS_DB)["read_ahead"].value == "on"
        except Exception:
            value = True
        _read_ahead_switch[:] = [now, value]
    return bool(value)


_read_ahead = read_ahead.ReadAhead(enabled=_read_ahead_enabled, machine_busy=PressureGate().busy)
_read_ahead_sets = read_ahead.SetWindows()
_page_reads = read_ahead.PageReads()


def _read_ahead_session() -> tuple[object, object]:
    user = _current_user()
    device = _request_device.get()
    return (user.id if user is not None else None, device if device is not None else _request_client.get())


def _read_ahead_thumbnail(record: IndexRecord, thumb_dir: Path) -> read_ahead.Read | None:
    """Where the record's thumbnail is read from: its bytes in the library's pack.

    Found by the item's id in the pack's index, no stat of the original. An
    item not in the pack yet may still have its thumbnail file of before the
    pack, named by the catalogue row.
    """
    if not record.caminho or media_kind(record.caminho) == "audio":
        return None
    pack = open_pack(thumb_dir)
    held = pack.lookup(record.db_id) if record.db_id else None
    if held is not None:
        if not held.length:
            return None
        # The row points at the record's header; the JPEG follows it.
        path = pack_file(thumb_dir, held.generation)
        return read_ahead.Read(str(path), held.offset, HEADER.size + held.length)
    key = _record_thumbnail_key(record)
    return read_ahead.Read(str(thumb_dir / f"{key}.jpg")) if key else None


def _read_ahead_list(positions: Sequence[int], start: int, end: int, *, paged: bool, text: bool) -> None:
    """A list was served: ask for its thumbnails, remember it, and warm what comes next in it.

    The thumbnails of the items served are what the client asks for next, one
    request each, and they lie together in the pack: read now as the few
    stretches they are, a hard disk moves once or twice instead of per item.

    ``paged``: the client asks for the rest page by page, so the next page is
    warmed (rows and thumbnails). Otherwise the whole list was served, and the
    thumbnails the client asks for as it scrolls are.
    """
    if not _read_ahead_enabled():
        return
    session = _read_ahead_session()
    _read_ahead_sets.remember(session, positions, start, end)
    backend = _get_backend()
    thumb_dir = _thumbnail_dir()

    def thumbnails(wanted: list[int]) -> list[read_ahead.Read]:
        records = (backend.get_record(position) for position in wanted)
        found = (_read_ahead_thumbnail(record, thumb_dir) for record in records if record is not None)
        return read_ahead.joined(thumb for thumb in found if thumb)

    shown = [int(p) for p in positions[start : min(end, start + _READ_AHEAD_SHOWN_ITEMS)]]
    if shown:
        _page_reads.submit(lambda: thumbnails(shown))
    first = end if paged else start + len(shown)
    ahead = [int(p) for p in positions[first : first + _READ_AHEAD_PAGE_ITEMS]]
    if not ahead:
        return

    def plan():
        if paged:
            yield read_ahead.Call(lambda: backend.prefetch_records(ahead, text=text))
        yield from thumbnails(ahead)

    _read_ahead.schedule(session, plan, budget=_READ_AHEAD_PAGE_BYTES, small=True)


def _warm_search_vectors() -> None:
    """A search by content ran, or is about to: bring the library's vectors into memory, in the gaps.

    Each new query rereads other scattered rows of the vectors; on a hard disk
    that is a seek per row. Read once in order (vector_sidecar.cold_spans: only
    what is not cached yet, and only when it fits in the memory available), the
    next searches read memory. Patient: it waits for quiet as long as it takes,
    and a newer one for the same library replaces it.
    """
    if not _read_ahead_enabled():
        return
    try:
        backend = _get_backend()
    except HTTPException:
        return  # no library open (yet): nothing to warm
    db_path = getattr(getattr(backend, "engine", None), "db_path", None)
    if db_path is not None:
        _warm_vectors_of(db_path)


def _warm_vectors_of(db_path: Path | str) -> None:
    """Read this library's vector files, what is not cached of them, in the gaps between requests."""

    def plan():
        for path, offset, length in vector_sidecar.cold_spans(Path(db_path)):
            yield read_ahead.Read(str(path), offset, length)

    # The plan bounds itself (what is missing, within the memory available).
    _read_ahead.schedule(("search vectors", str(db_path)), plan, budget=sys.maxsize, patient=True)


def _keep_search_files_cached() -> None:
    """The search model is kept ready: keep what a search reads of the open libraries in memory with it.

    The vectors, the word index and the short columns its results show. Read
    again every few seconds they stay in the page cache, where pages read once
    are the first to go. What was lost meanwhile is read again in the gaps
    between requests; with nothing missing, that takes milliseconds.
    """
    registry = getattr(app.state, "backend_registry", None)
    if registry is None or not _read_ahead_enabled():
        return
    for db_path in registry.open_libraries():
        vector_sidecar.keep_cached(db_path)
        _warm_vectors_of(db_path)
        _read_word_index(db_path)
        _read_short_columns(db_path)


model_host.set_ready_upkeep(_keep_search_files_cached)


def _read_ahead_open(position: int, detail: Callable[[int], object] | None = None) -> None:
    """An item was opened: warm its neighbours in the set the session was shown.

    ``detail`` builds one item's answer as the detail route does, discarded:
    it reads the rows and details a request for that neighbour reads.
    """
    if not _read_ahead_enabled():
        return
    session = _read_ahead_session()
    neighbours = _read_ahead_sets.opened(session, position)
    if not neighbours:
        return
    backend = _get_backend()
    thumb_dir = _thumbnail_dir()

    def plan():
        if detail is not None:
            for neighbour in neighbours:
                yield read_ahead.Call(lambda neighbour=neighbour: detail(neighbour))
        records = [r for r in (backend.get_record(p) for p in neighbours) if r is not None]
        for record in records:
            thumb = _read_ahead_thumbnail(record, thumb_dir)
            if thumb:
                yield thumb
        for record in records:
            path = record.resolved_path
            kind = media_kind(path) if path else ""
            if kind == "image":
                yield read_ahead.Read(path, 0, _READ_AHEAD_IMAGE_BYTES)
            elif kind in {"video", "audio"}:
                yield read_ahead.Read(path, 0, _READ_AHEAD_VIDEO_HEAD)
                if kind == "video":
                    yield read_ahead.Read(path, -_READ_AHEAD_VIDEO_TAIL)

    _read_ahead.schedule(session, plan, budget=_READ_AHEAD_NEIGHBOUR_BYTES)


# ── Static media ──────────────────────────────────────────────────────────────


_THUMBNAIL_CACHE_CONTROL = "private, max-age=86400, immutable"


def _thumbnail_pack() -> ThumbnailPack:
    """The pack of the current library's thumbnails (each account has its own folder)."""
    return open_pack(_thumbnail_dir())


def _face_thumbnail(face_id: int) -> bytes | None:
    """A face's thumbnail: from the face pack, the catalogue, or cropped from the original again."""
    backend = _get_backend()
    if not backend.has_face_tables():
        return None
    return face_thumbnails.read(
        backend.engine.db.get_connection(),
        face_thumbnails.pack_in(_thumbnail_dir()),
        face_id,
        _crop_face_again,
    )


def _crop_face_again(media_id: int, bbox: str, frame_time: float | None) -> bytes | None:
    """The face's crop from its original, read as the indexer read it."""
    from core.indexing.indexer import face_source_image

    record = _record_for_db_id(media_id)
    path = record.resolved_path if record is not None else None
    if not path or not os.path.exists(path):
        return None
    try:
        image = face_source_image(Path(path), frame_time)
    except (OSError, ValueError) as exc:
        logger.info("face_thumbnail_rebuild_failed error=%s", type(exc).__name__)
        return None
    return faces_mod.crop_stored_face(image, bbox) if image is not None else None


def _db_id_at(index: int) -> int | None:
    """The media id at a catalogue position, from the resident column: no row is read."""
    backend = _get_backend()
    records = _catalogue(backend)
    if isinstance(records, RecordCatalog):
        return int(records.columns.db_id[index]) if 0 <= index < len(records) else None
    record = backend.get_record(index)
    return int(record.db_id) if record is not None and record.db_id else None


@app.get("/thumbs/{index}/{filename}")
def serve_thumbnail_at(request: Request, index: int, filename: str, v: int = 0):
    """A thumbnail by catalogue position: addresses given out before they used the item's id."""
    db_id = _db_id_at(index)
    if db_id is None:
        raise HTTPException(404, "Thumbnail not found")
    return serve_record_thumbnail(request, db_id, filename, v)


@app.get("/thumbs/item/{db_id}/{filename}")
def serve_record_thumbnail(request: Request, db_id: int, filename: str, v: int = 0):
    """Serve a record's thumbnail from its library's pack, putting it there if missing.

    This is where the decode-and-resize moved to (see ``_thumbnail_url``). The
    cost is the same per image, but it is now paid concurrently by the requests
    that display the pixels, instead of serially inside the metadata response.

    A thumbnail held by the pack costs an index lookup and one read of its
    record, neighbours of the page's other records when they were stored
    together (see core/imaging/thumbnail_pack.py): a file per thumbnail cost a name
    lookup and a seek each. The ETag is the key, which names the content.
    """
    from core.imaging.http_cache import cached_bytes_response

    key = filename[:-4] if filename.endswith(".jpg") else ""
    wanted = key_bytes(key)
    if wanted is None:
        raise HTTPException(404, "Thumbnail not found")
    backend = _get_backend()
    # Not in the catalogue: an item in the trash, whose thumbnail the pack still holds.
    index = backend.index_of_db_id(db_id)
    if index is None:
        raise HTTPException(404, "Thumbnail not found")
    pack = _thumbnail_pack()
    data = pack.get(db_id, wanted)
    if not data:
        record = backend.get_record(index)
        # The key is derived from the source bytes, so a stale address (the
        # catalog changed since the URL was built) fails this check instead of
        # quietly serving a different photo.
        if record is None or _record_thumbnail_key(record) != key or not record.resolved_path:
            raise HTTPException(404, "Thumbnail not found")
        data = _library_thumbnail(pack, db_id, key, record.resolved_path)
        if not data:
            raise HTTPException(404, "Thumbnail not found")
    etag = f'"{key}-v{v}"' if v > 1 else f'"{key}"'
    return cached_bytes_response(
        request, data, media_type="image/jpeg", cache_control=_THUMBNAIL_CACHE_CONTROL,
        etag=etag,
    )


@app.get("/thumbs/{filename}")
def serve_thumbnail(request: Request, filename: str):
    from core.imaging.http_cache import cached_file_response

    # Prevent path traversal and keep cached previews inside the caller's library.
    thumb_dir = _thumbnail_dir()
    thumb_path = (thumb_dir / filename).resolve()
    if not thumb_path.is_relative_to(thumb_dir.resolve()):
        raise HTTPException(404, "Thumbnail not found")
    if not thumb_path.exists():
        raise HTTPException(404, "Thumbnail not found")
    return cached_file_response(
        request,
        thumb_path,
        media_type="image/jpeg",
        cache_control="private, max-age=86400",
    )


@app.get("/ai-preview", response_class=HTMLResponse)
async def ai_preview_page():
    """The page that compares the current and the next search model.

    Linked from the model-change progress in Settings › AI; its text lives in
    the web dictionaries like every other page, and its results come from
    /api/ai/preview.
    """
    return HTMLResponse(
        (static_dir / "ai_preview.html").read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/ai/preview")
async def ai_preview_results(q: str = ""):
    """Rank one query with both models over the items the new one processed so far.

    A model change keeps search on the current model until every item has the
    new vectors (see core/ai/ai_preview.py); this is how a person sees, before
    that, whether the new one finds things better.
    """
    from core.ai import ai_preview
    from core.search import query_translation

    user = _current_user()
    if user is None:
        raise HTTPException(401, "Autenticação necessária")
    target = model_migration.migration_target(user.db_path, user.model_name)
    if not target:
        return {"migrating": False}
    result: dict[str, Any] = {
        "migrating": True,
        "target": target,
        "current_model": model_migration.library_model(user.db_path, user.model_name),
    }
    query = q.strip()
    if not query:
        return result

    def build():
        # The target's text tower, held like the search model's: loaded for the
        # page and let go when unused (core/model_host).
        encoder = model_host.host_for(target, compute_device.resolve("auto")).get(model_host.TEXT)
        new_query, _shown = query_translation.encode_multilingual(encoder, query)
        engine = getattr(_get_backend(), "engine", None)
        current_query = None
        if engine is not None and getattr(engine, "model", None) is not None:
            current_query, _ = engine.encode_text(query)
        conn = sqlite3.connect(user.db_path)
        try:
            return ai_preview.compare(conn, target, new_query, current_query)
        finally:
            conn.close()

    preview = await run_in_threadpool(build)

    def hits(items) -> list[dict[str, Any]]:
        out = []
        for hit in items:
            record = _record_for_db_id(hit.media_id)
            out.append({
                "db_id": hit.media_id,
                "name": record.arquivo if record is not None else str(hit.media_id),
                "thumbnail_url": _thumbnail_url(record) if record is not None else "",
                "score": round(hit.score, 4),
                "text": hit.text[:160],
            })
        return out

    result.update(
        processed=preview.processed,
        with_current=preview.with_current,
        new=hits(preview.new),
        current=hits(preview.current),
    )
    return result


@app.get("/media/{file_path:path}")
def serve_media(request: Request, file_path: str):
    """Serve an original media file. Path is relative to filesystem root.

    Not async, like the other routes that read the catalogue or look for files:
    on the event loop, each wait for the disk holds every other request.
    """
    from core.imaging.http_cache import cached_file_response, original_file_headers

    path = _media_request_path(file_path)
    if path is None or not os.path.exists(path):
        raise HTTPException(404, f"File not found: {file_path}")
    mime = _guess_mime(path)
    return cached_file_response(
        request,
        path,
        media_type=mime,
        cache_control="private, max-age=3600",
        headers=original_file_headers(mime),
    )


def _private_original_for(db_id: int) -> PrivateOriginal | None:
    """The caller's own original for a private record id, or None.

    Used by shared spaces to copy an item in. The id is looked up only in the
    authenticated library, and the file must pass the same allow-list as
    /media/, so an id from another library -- or a row pointing outside the
    catalogue -- names nothing. The description and vector the photo already
    has travel with it, so the space can be searched without reprocessing.
    """
    record = _record_for_db_id(db_id)
    if record is None or not record.resolved_path:
        return None
    allowed = _media_path_key(record.resolved_path, os.getcwd())
    if not _catalogue_names(allowed):
        return None
    resolved = Path(allowed)
    if not resolved.is_file():
        return None
    user = _current_user()
    if _ai_from_member_worker(db_id):
        # Computed on a member's own computer: that member's claim, which must
        # not shape what the other members of a space find (ADR 0002). The
        # item enters without it; its file name is still searchable.
        metadata = space_catalog.ItemMetadata()
    else:
        words = (
            record.descricao_ia,
            record.tags,
            record.objects,
            record.texto_extraido,
            record.source_work,
            record.context,
        )
        metadata = space_catalog.ItemMetadata(
            description=" ".join(w for w in words if w).strip(),
            embedding=_vector_bytes(getattr(record, "embedding", None)),
            embedding_model=user.model_name if user is not None else None,
        )
    return PrivateOriginal(path=resolved, name=record.arquivo or resolved.name, metadata=metadata)


def _ai_from_member_worker(db_id: int) -> bool:
    try:
        with _import_db() as conn:
            return ai_jobs.produced_by_member(conn, db_id)
    except sqlite3.Error:
        return False


def _vector_bytes(embedding: object) -> bytes | None:
    if embedding is None or np.size(embedding) <= 1:
        return None
    return np.asarray(embedding, dtype=np.float32).tobytes()


@dataclass(frozen=True)
class PrivateOriginal:
    path: Path
    name: str
    metadata: space_catalog.ItemMetadata


def _original_for_user(user: IrisUser, db_id: int) -> PrivateOriginal | None:
    """Another account's original, for an administrator's processing computer.

    The lookup is the one shared spaces use, run as that account: the item must
    be in its catalogue and pass its /media/ allow-list. Callers check first
    that the account lets its photos be processed (routers/ai_jobs.py).
    """
    backend = app.state.backend_registry.get(user.id)
    user_token = _request_user.set(user)
    backend_token = _request_backend.set(backend)
    try:
        return _private_original_for(db_id)
    finally:
        _request_backend.reset(backend_token)
        _request_user.reset(user_token)


def _thumbnails_for_user(user: IrisUser, db_ids: list[int]) -> dict[int, str]:
    """Thumbnail URLs of these items of ``user``'s catalogue; missing items left out."""
    if not db_ids:
        return {}
    backend = app.state.backend_registry.get(user.id)
    user_token = _request_user.set(user)
    backend_token = _request_backend.set(backend)
    try:
        found = records_by_ids(_catalogue(backend), db_ids)
        return {db_id: url for db_id, record in found.items() if (url := _thumbnail_url(record))}
    finally:
        _request_backend.reset(backend_token)
        _request_user.reset(user_token)


# Seams for routers/spaces.py and routers/ai_jobs.py, which must not import this module.
app.state.private_original_for = _private_original_for
app.state.original_for_user = _original_for_user
app.state.thumbnail_generator = _generate_thumbnail
app.state.thumbnails_for_user = _thumbnails_for_user


# The routers' view of this server; set once everything above is defined.
app.state.record_route_operations = RecordRouteOperations(
    get_backend=_get_backend,
    options_from_params=_options_from_params,
    sorted_records=_sorted_records,
    extension_counts=_extension_counts,
    filter_records=_filter_records,
    record_to_json=_record_to_json,
    attach_persons=_attach_persons,
    backend_connection=_backend_connection,
    refresh_backend_metadata=_refresh_backend_metadata,
    read_ahead_list=_read_ahead_list,
    read_ahead_open=_read_ahead_open,
)
app.state.collection_route_operations = CollectionRouteOperations(
    get_backend=_get_backend,
    record_for_db_id=_record_for_db_id,
    record_to_json=_record_to_json,
    thumbnail_url=_thumbnail_url,
    read_ahead_list=_read_ahead_list,
)
app.state.concept_route_operations = ConceptRouteOperations(
    get_backend=_get_backend,
    record_for_db_id=_record_for_db_id,
    record_to_json=_record_to_json,
    open_uploaded_image=_open_uploaded_image,
    max_search_top_k=_MAX_SEARCH_TOP_K,
)
app.state.person_route_operations = PersonRouteOperations(
    get_backend=_get_backend,
    face_thumbnail=_face_thumbnail,
    thumbnail_url=_thumbnail_url,
    results_to_json=_results_to_json,
    import_db=_import_db,
)
app.state.trash_route_operations = TrashRouteOperations(
    active_config=_active_config,
    backend_registry=lambda: app.state.backend_registry,
    backend_connection=_backend_connection,
    current_user=_current_user,
    generate_thumbnail=_generate_thumbnail,
    get_backend=_get_backend,
    library_trash_days=_library_trash_days,
    mark_removed_in_graph=_mark_removed_in_graph,
    maybe_auto_snapshot=maybe_auto_snapshot,
    record_for_db_id=_record_for_db_id,
    reload_backend=_reload_backend,
    remember_before_removal=_remember_before_removal,
    forget_favorites=favorites.forget,
)
app.state.duplicates_route_operations = DuplicatesRouteOperations(
    get_backend=_get_backend,
    thumbnail_url_from_path=_thumbnail_url_from_path,
    thumbnail_url_for_item=_thumbnail_url_for_item,
)
app.state.enrichment_route_operations = EnrichmentRouteOperations(
    backend_connection=_backend_connection,
    multiuser_enabled=_multiuser_enabled,
    record_for_db_id=_record_for_db_id,
    refresh_backend_metadata=_refresh_backend_metadata,
)
app.state.search_route_operations = SearchRouteOperations(
    get_backend=_get_backend,
    load_model=_LOAD_MODEL,
    max_search_top_k=_MAX_SEARCH_TOP_K,
    open_uploaded_image=_open_uploaded_image,
    options_from_params=_options_from_params,
    results_to_json=_results_to_json,
    filter_ids=_filter_ids,
    search_executor=_search_executor,
    word_search_executor=_word_search_executor,
    search_model_off=lambda: model_host.policy().mode == "off",
    phrase_encoder=_query_phrase_encoder,
    warm_search_vectors=_warm_search_vectors,
    warm_search_model=lambda backend: getattr(backend, "warm_text_search", lambda: False)(),
)
# What Settings › AI shows and frees of the search model (routers/ai_settings.py).
app.state.search_models = model_host


# An AMD GPU's runtime, downloaded on demand into the data folder
# (core/ai/gpu_runtime): the model processes and the GPU probe import its torch.
model_process.add_child_environment(gpu_runtime.child_environment)
compute_device.use_gpu_runtime(gpu_runtime.installed, model_process._child_environment)


def _start_gpu_runtime() -> bool:
    """Download and check the GPU runtime this machine needs, if any, then move the models onto it."""

    def ready() -> None:
        compute_device.forget_probe()
        # The models and the template process ran on the CPU torch until now.
        model_host.unload_all()
        registry = getattr(app.state, "backend_registry", None)
        if registry is not None:
            registry.clear()

    # Checked with the deployment's search model: the one the GPU will load.
    return gpu_runtime.ensure_in_background(ready, "core.ai.embedding_models:load_tower", resolve_embedding_model())


# Started at startup and when an administrator turns the GPU on (routers/admin.py).
app.state.gpu_runtime = SimpleNamespace(start=_start_gpu_runtime, status=gpu_runtime.status)
