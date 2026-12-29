"""HTTP adapter for the legacy paginated gallery and timeline."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import numpy as np
from fastapi import APIRouter, BackgroundTasks, Form, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from core.catalog import catalog_changes, catalog_views
from core.catalog.api_models import (
    LIGHT_HELP,
    SUBJECT_HELP,
    DocumentKindsOut,
    LibraryVersionOut,
    OkOut,
    OnThisDayOut,
    RecordDetailOut,
    RecordMetadataOut,
    RecordsPageOut,
    SearchFacetsOut,
    SmartAlbumsOut,
    TimelineOut,
)
from core.features import favorites, smart_albums
from core.features.memories import on_this_day
from core.indexing import documents
from core.indexing.media_metadata import (
    extract_full_metadata,
    extract_metadata,
    merge_file_metadata,
    needs_file_metadata,
)
from core.instance.perf import trace
from core.search import search_filters
from core.search.search_engine import MEDIA_KIND_EXTENSIONS
from core.search.search_types import position_for_db_id

router = APIRouter(tags=["records"])
logger = logging.getLogger("iris")


@dataclass(frozen=True)
class RecordRouteOperations:
    """Existing catalog operations used by the record HTTP endpoints."""

    get_backend: Callable[[], Any]
    options_from_params: Callable[..., Any]
    sorted_records: Callable[[Any, str, int], Sequence[int]]
    extension_counts: Callable[[Any], dict[str, int]]
    filter_records: Callable[[list[int], Any, Any], list[int]]
    # light=True: the grid's fields only, no text read (server._record_to_json).
    record_to_json: Callable[..., dict[str, Any]]
    attach_persons: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]
    backend_connection: Callable[[], Any]
    refresh_backend_metadata: Callable[[], None]
    # Read-ahead (server._read_ahead_list / _read_ahead_open): a list served, an item opened.
    read_ahead_list: Callable[..., None] = lambda *args, **kwargs: None
    read_ahead_open: Callable[..., None] = lambda *args, **kwargs: None


def _operations(request: Request) -> RecordRouteOperations:
    return request.app.state.record_route_operations


# The routes here are not async: they read the catalogue and look for files, and
# on the event loop each wait for the disk would hold every other request.


def _page_of(backend, indices: Sequence[int], *, text: bool = True) -> list[Any]:
    """The records at these positions, what they need from disk read together (their text if ``text``)."""
    indices = list(indices)
    backend.prefetch_records(indices, text=text)
    return [record for index in indices if (record := backend.get_record(index)) is not None]


def _listed(operations, records: Sequence[Any], *, light: bool) -> list[dict[str, Any]]:
    """Records as a list answers them: with their persons, or only what a grid shows (``light``)."""
    shown = [operations.record_to_json(record, light=light) for record in records]
    return shown if light else operations.attach_persons(shown)


def _type_counts(operations, backend) -> dict[str, int]:
    """How many images, videos and audio files the library holds.

    Counted with the same extension sets the ``media_type`` filter uses, so a
    chip's count matches what choosing it shows. Summed from the counts by
    extension, which follow the catalogue: a new upload is counted, not the
    whole library again.
    """
    counts = dict.fromkeys(MEDIA_KIND_EXTENSIONS, 0)
    for extension, count in operations.extension_counts(backend).items():
        for kind, extensions in MEDIA_KIND_EXTENSIONS.items():
            if extension in extensions:
                counts[kind] += count
                break
    return counts


# -- Narrowing the gallery without a pass of Python over the library --------
# A filter is a mask over catalogue positions, made in numpy from what follows
# the catalogue (an extension code per position) or from id lookups (binary
# search); applying it to an order is one vectorised step. The filters this
# replaced asked a Python function about every item of the library per request.

def _columns_catalogue(backend):
    records = backend.get_all_records()
    if getattr(records, "columns", None) is None or not hasattr(records, "id_positions"):
        return None
    return records


def keep_mask(backend, *, extensions=None, id_sets=()) -> np.ndarray | None:
    """Positions kept by an extension set and every id set; None without resident columns."""
    records = _columns_catalogue(backend)
    if records is None:
        return None
    mask = np.ones(len(records), dtype=bool)
    if extensions is not None:
        mask &= catalog_views.extension_mask(getattr(backend, "engine", backend), records, extensions)
    for ids in id_sets:
        if ids is not None:
            mask &= catalog_views.id_mask(records, ids)
    return mask


def narrowed(indices: Sequence[int], mask: np.ndarray) -> Sequence[int]:
    """``indices`` (an order of positions) keeping only the positions ``mask`` keeps."""
    if isinstance(indices, range):
        order = np.arange(indices.start, indices.stop, indices.step, dtype=np.int64)
    else:
        order = np.asarray(indices, dtype=np.int64)
    return catalog_views.Positions(order[mask[order]]) if len(order) else []


def _album_mask(backend, key: str, sources=None, fav_ids=None) -> np.ndarray | None:
    """The smart album ``key`` as a mask (see :func:`_album_filter`); None without columns."""
    if key == "all":
        return keep_mask(backend)
    if key not in smart_albums.SMART_ALBUMS:
        raise HTTPException(status_code=404, detail="Álbum desconhecido")
    extensions = smart_albums.album_extensions(key)
    if extensions is not None:
        return keep_mask(backend, extensions=extensions)
    engine = getattr(backend, "engine", None)
    if engine is None:
        mask = keep_mask(backend)
        return None if mask is None else np.zeros_like(mask)
    if key == "favorites" and fav_ids is not None:
        allowed = fav_ids
    elif sources is not None and key in sources:
        allowed = sources[key]
    else:
        allowed = smart_albums.album_ids(engine.db.get_connection(), key) or frozenset()
    return keep_mask(backend, id_sets=(allowed,))


def _newest_in(backend, mask: np.ndarray, dates: np.ndarray | None = None) -> int | None:
    """The first position of ``mask`` in the gallery's date order (newest first), or None.

    The order's key is the date (none counts as 0), ties by position.
    """
    if not mask.any():
        return None
    if dates is None:
        dates = np.nan_to_num(np.asarray(backend.get_all_records().columns.file_mtime, dtype=np.float64), nan=0.0)
    best = dates[mask].max()
    return int(np.flatnonzero(mask & (dates == best))[0])


def _album_filter(backend, key: str, sources: dict[str, set[int]] | None = None) -> Callable[[int], bool]:
    """Whether a catalogue position belongs to the smart album ``key``.

    ``sources`` is :func:`smart_albums.source_album_ids` when the caller
    already read it: listing every album reads the origins once, not per album.
    """
    if key == "all":
        return lambda index: True
    if key not in smart_albums.SMART_ALBUMS:
        raise HTTPException(status_code=404, detail="Álbum desconhecido")
    records = backend.get_all_records()
    columns = getattr(records, "columns", None)

    def name(index: int) -> str:
        if columns is not None:
            return str(columns.arquivo[index])
        record = backend.get_record(index)
        return record.arquivo if record is not None else ""

    def db_id(index: int) -> int:
        if columns is not None:
            return int(columns.db_id[index])
        record = backend.get_record(index)
        return int(record.db_id or 0) if record is not None else 0

    extensions = smart_albums.album_extensions(key)
    if extensions is not None:
        return lambda index: os.path.splitext(name(index))[1].lower() in extensions
    engine = getattr(backend, "engine", None)
    if engine is None:
        return lambda index: False
    if sources is not None and key in sources:
        allowed = sources[key]
    else:
        allowed = smart_albums.album_ids(engine.db.get_connection(), key) or set()
    return lambda index: db_id(index) in allowed


def _album_ids(backend, key: str) -> frozenset[int]:
    """Media ids of the smart album ``key``."""
    mask = _album_mask(backend, key)
    if mask is not None:
        return frozenset(np.asarray(backend.get_all_records().columns.db_id)[mask].tolist())
    inside = _album_filter(backend, key)
    return frozenset(
        int(record.db_id or 0) for index, record in enumerate(backend.get_all_records()) if inside(index)
    )


def _filter_ids(
    backend, date_from: str, date_to: str, location: str, source: str, person_id: int,
    subject: str = "", album: str = "",
) -> frozenset[int] | None:
    """Media ids passing the search filters; None without any (see core/search/search_filters.py)."""
    try:
        filters = search_filters.parse_filters(date_from, date_to, location, source, person_id, subject)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # Asked before anything else, so that an unknown album is a 404 on any library.
    in_album = _album_ids(backend, album) if album and album != "all" else None
    if filters.empty:
        return in_album
    engine = getattr(backend, "engine", None)
    if engine is None:
        return frozenset()
    allowed = search_filters.allowed_ids(engine.db.get_connection(), backend.get_all_records(), filters)
    return allowed if in_album is None else allowed & in_album


async def filter_ids(
    backend, date_from: str, date_to: str, location: str, source: str, person_id: int,
    subject: str = "", album: str = "",
) -> frozenset[int] | None:
    """:func:`_filter_ids`, off the event loop."""
    return await run_in_threadpool(
        _filter_ids, backend, date_from, date_to, location, source, person_id, subject, album
    )


def _position_mtime(backend) -> Callable[[int], float | None]:
    """A position's file date, read from the resident column when there is one.

    Loops over the whole catalogue in gallery order used to build each item's
    record for its date alone; with paths and hashes read by id, that made
    every item of the loop a query.
    """
    columns = getattr(backend.get_all_records(), "columns", None)
    if columns is not None:

        def from_column(index: int) -> float | None:
            value = float(columns.file_mtime[index])
            return None if value != value else value  # NaN: no date

        return from_column

    def from_record(index: int) -> float | None:
        record = backend.get_record(index)
        return record.file_mtime if record is not None else None

    return from_record


def _position_db_ids(backend) -> Callable[[int], int]:
    columns = getattr(backend.get_all_records(), "columns", None)
    if columns is not None:
        return lambda index: int(columns.db_id[index])

    def db_id(index: int) -> int:
        record = backend.get_record(index)
        return int(record.db_id or 0) if record is not None else 0

    return db_id


@router.get("/api/search/facets", response_model=SearchFacetsOut)
async def get_search_facets(request: Request):
    """What the search filter panel offers: years, places and origins, each with its size."""
    backend = _operations(request).get_backend()
    engine = getattr(backend, "engine", None)
    if engine is None:
        return {}
    with trace("api.search.facets"):
        def build() -> dict[str, Any]:
            return search_filters.facets(
                engine.db.get_connection(), backend.get_all_records(), _day_numbers(backend)
            )

        return await run_in_threadpool(build)


_SMART_ALBUMS_LOCK = threading.Lock()
_SMART_ALBUMS_CACHE: dict[str, tuple[tuple[Any, ...], list[dict[str, Any]]]] = {}


def invalidate_smart_albums_cache() -> None:
    """Drop cached smart-album summaries (used when backends are swapped in tests)."""
    with _SMART_ALBUMS_LOCK:
        _SMART_ALBUMS_CACHE.clear()


@router.get("/api/albums/smart", response_model=SmartAlbumsOut)
async def get_smart_albums(request: Request):
    """The albums the library makes by itself, each with its size and newest item as cover."""
    operations = _operations(request)
    backend = operations.get_backend()

    def build() -> list[dict[str, Any]]:
        engine = getattr(backend, "engine", None)
        conn = engine.db.get_connection() if engine is not None else None
        db_path = str(getattr(engine, "db_path", "") or "")
        records = backend.get_all_records()
        fav_ids = favorites.favorite_ids(conn, db_path) if (conn is not None and db_path) else None
        cache_key = None
        if conn is not None and db_path:
            # The state of these records, which follows the database's a moment later.
            cat_ver = getattr(records, "version", None)
            if cat_ver is None:
                cat_ver = catalog_changes.current(conn)
            orig_ver = catalog_changes.origins_version(conn)
            if cat_ver is not None and orig_ver is not None:
                cache_key = (cat_ver, orig_ver, fav_ids)
                with _SMART_ALBUMS_LOCK:
                    cached = _SMART_ALBUMS_CACHE.get(db_path)
                if cached is not None and cached[0] == cache_key:
                    return [dict(item) for item in cached[1]]

        sources = smart_albums.source_album_ids(conn) if conn is not None else None
        columns = getattr(records, "columns", None)
        dates = (
            np.nan_to_num(np.asarray(columns.file_mtime, dtype=np.float64), nan=0.0)
            if columns is not None
            else None
        )
        newest_first = None
        pending: list[tuple[str, int, int | None]] = []
        # "all" first: the whole library, the card that leads back to the gallery.
        for key in ("all", *smart_albums.SMART_ALBUMS):
            mask = _album_mask(backend, key, sources, fav_ids=fav_ids)
            if mask is not None:
                count = int(mask.sum())
                newest = _newest_in(backend, mask, dates=dates)
            else:
                if newest_first is None:
                    newest_first = operations.sorted_records(backend, "data", 0)
                belongs = _album_filter(backend, key, sources)
                members = [index for index in newest_first if belongs(index)]
                count, newest = len(members), (members[0] if members else None)
            pending.append((key, count, newest))

        # Prefetch all cover rows in one batch instead of up to 9 separate SQLite reads.
        cover_positions = [pos for _, _, pos in pending if pos is not None]
        if cover_positions and hasattr(backend, "prefetch_records"):
            backend.prefetch_records(cover_positions, text=False)

        albums = []
        for key, count, newest in pending:
            cover = backend.get_record(newest) if newest is not None else None
            albums.append({
                "key": key,
                "count": count,
                "cover_url": (
                    operations.record_to_json(cover, light=True)["thumbnail_url"] if cover is not None else ""
                ),
            })

        if cache_key is not None and db_path:
            with _SMART_ALBUMS_LOCK:
                _SMART_ALBUMS_CACHE[db_path] = (cache_key, [dict(item) for item in albums])
        return albums

    with trace("api.albums.smart"):
        return {"albums": await run_in_threadpool(build)}


def _narrow_to_album_and_filters(backend, record_indices, album: str, allowed) -> list[int]:
    mask = keep_mask(backend, id_sets=(allowed,))
    if mask is not None:
        if album:
            mask &= _album_mask(backend, album)
        return narrowed(record_indices, mask)
    if album:
        belongs = _album_filter(backend, album)
        record_indices = [index for index in record_indices if belongs(index)]
    if allowed is not None:
        db_ids = _position_db_ids(backend)
        record_indices = [index for index in record_indices if db_ids(index) in allowed]
    return list(record_indices)


@router.get("/api/records", response_model=RecordsPageOut)
def get_records(
    request: Request,
    page: int = Query(1, ge=1),
    per_page: int = Query(24, ge=12, le=500),
    sort_by: str = Query("importacao"),
    sort_asc: int = Query(0),
    media_type: str = Query("all"),
    collection_ids: str = Query(""),
    concept_ids: str = Query(""),
    album: str = Query("", description="A smart album (see /api/albums/smart)"),
    date_from: str = Query("", description="YYYY-MM-DD, inclusive"),
    date_to: str = Query("", description="YYYY-MM-DD, inclusive"),
    location: str = Query(""),
    source: str = Query("", description="camera, screenshots, whatsapp or downloads"),
    person_id: int = Query(0),
    subject: str = Query("", description=SUBJECT_HELP),
    light: bool = Query(False, description=LIGHT_HELP),
):
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.records"):
        options = operations.options_from_params(
            media_type=media_type,
            collection_ids=collection_ids,
            concept_ids=concept_ids,
        )
        # Cached ordering is stable; memberships and filters remain live.
        record_indices = operations.sorted_records(backend, sort_by, sort_asc)
        record_indices = operations.filter_records(record_indices, backend, options)
        allowed = _filter_ids(backend, date_from, date_to, location, source, person_id, subject)
        if album or allowed is not None:
            record_indices = _narrow_to_album_and_filters(backend, record_indices, album, allowed)

        total = len(record_indices)
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        start = (page - 1) * per_page
        page_records = _page_of(backend, record_indices[start : start + per_page], text=not light)
        records = _listed(operations, page_records, light=light)
        operations.read_ahead_list(record_indices, start, start + per_page, paged=True, text=not light)
        return {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": total_pages,
            # A light page looks for no file (null): the library's count of
            # missing files is /api/info?check_missing=1, followed incrementally.
            "missing_count": None if light else sum(
                1
                for record in page_records
                if not record.resolved_path or not os.path.exists(record.resolved_path)
            ),
            "records": records,
            "type_counts": _type_counts(operations, backend),
            # Said back so an app can tell it was applied: an older server
            # ignores the parameter and lists the whole library.
            "subject": subject.strip(),
        }


@router.get("/api/records/timeline", response_model=TimelineOut, response_model_exclude_none=True)
def get_records_timeline(
    request: Request,
    media_type: str = Query("all"),
    collection_ids: str = Query(""),
    concept_ids: str = Query(""),
    granularity: str = Query("month"),
):
    """Return record counts and start offsets grouped by capture month (and optionally day)."""
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.records.timeline"):
        options = operations.options_from_params(
            media_type=media_type,
            collection_ids=collection_ids,
            concept_ids=concept_ids,
        )
        record_indices = operations.sorted_records(backend, "data", 0)
        record_indices = operations.filter_records(record_indices, backend, options)

        def build_buckets() -> list[dict[str, Any]]:
            unfiltered = options.media_type == "all" and not options.collection_ids and not options.concept_ids
            followed = _month_buckets(backend) if unfiltered else None
            if followed is not None:
                return followed
            days = _day_numbers(backend)
            if days is not None:
                return _month_runs(days, record_indices)
            buckets: list[dict[str, Any]] = []
            current: str | None = None
            visible_position = 0
            mtime_of = _position_mtime(backend)
            for index in record_indices:
                mtime = mtime_of(index) or 0.0
                month = (
                    dt.datetime.fromtimestamp(mtime).strftime("%Y-%m") if mtime else "desconhecido"
                )
                if month != current:
                    buckets.append({"month": month, "count": 0, "offset": visible_position})
                    current = month
                buckets[-1]["count"] += 1
                visible_position += 1
            return buckets

        buckets = build_buckets()
        result: dict[str, Any] = {
            "total": sum(bucket["count"] for bucket in buckets),
            "buckets": buckets,
        }
        if granularity == "day":
            result["days"] = _build_day_buckets(backend, record_indices)
        return result


def _day_runs(days: np.ndarray, record_indices: Sequence[int]) -> list[dict[str, Any]]:
    """Day buckets of an order of positions, from the followed local days."""
    if not len(record_indices):
        return []
    ordered_days = days[np.asarray(record_indices, dtype=np.int64)]
    starts = np.r_[0, np.flatnonzero(np.diff(ordered_days)) + 1]
    counts = np.diff(np.r_[starts, len(ordered_days)])
    return [
        {
            "day": (
                f"{int(day) // 10000:04d}-{(int(day) // 100) % 100:02d}-{int(day) % 100:02d}"
                if day
                else "desconhecido"
            ),
            "count": int(count),
            "offset": int(start),
        }
        for day, count, start in zip(ordered_days[starts].tolist(), counts.tolist(), starts.tolist(), strict=True)
    ]


def _build_day_buckets(backend, record_indices: Sequence[int]) -> list[dict[str, Any]]:
    """Build per-day timeline buckets matching ``record_indices`` order."""
    days = _day_numbers(backend)
    if days is not None:
        return _day_runs(days, record_indices)
    buckets: list[dict[str, Any]] = []
    current: str | None = None
    visible_position = 0
    mtime_of = _position_mtime(backend)
    for index in record_indices:
        mtime = mtime_of(index) or 0.0
        day = dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d") if mtime else "desconhecido"
        if day != current:
            buckets.append({"day": day, "count": 0, "offset": visible_position})
            current = day
        buckets[-1]["count"] += 1
        visible_position += 1
    return buckets


def _month_runs(days: np.ndarray, record_indices: Sequence[int]) -> list[dict[str, Any]]:
    """Month buckets of an order of positions, from the followed local days.

    Consecutive positions of the same month are one bucket, as the walk this
    replaces made them, without reading each item's date in Python.
    """
    if not len(record_indices):
        return []
    months = days[np.asarray(record_indices, dtype=np.int64)] // 100
    starts = np.r_[0, np.flatnonzero(np.diff(months)) + 1]
    counts = np.diff(np.r_[starts, len(months)])
    return [
        {
            "month": f"{int(month) // 100:04d}-{int(month) % 100:02d}" if month else "desconhecido",
            "count": int(count),
            "offset": int(start),
        }
        for month, count, start in zip(months[starts].tolist(), counts.tolist(), starts.tolist(), strict=True)
    ]


def _month_of(mtime: float | None) -> str:
    return dt.datetime.fromtimestamp(mtime).strftime("%Y-%m") if mtime else "desconhecido"


def _month_labels(records, positions: np.ndarray) -> list[str]:
    """Each position's month as the timeline shows it, from the same catalogue state."""
    columns = getattr(records, "columns", None)
    if columns is not None:
        values = np.asarray(columns.file_mtime, dtype=np.float64)[positions].tolist()
        return [_month_of(None if value != value else value) for value in values]
    return [_month_of(records[p].file_mtime) for p in positions.tolist()]


def _month_buckets(backend) -> list[dict[str, Any]] | None:
    """The whole library's timeline from month counts that follow the catalogue.

    The gallery's date order puts each month's items together, newest month
    first and undated ones last, so counting the items of each month gives
    the buckets without walking the library per request. None near the epoch,
    where a month can sit on both sides of the undated items: walked instead.
    """
    followed = getattr(backend, "_iris_months", None)
    if followed is None:
        followed = catalog_views.followed_labels(_month_labels)
        try:
            backend._iris_months = followed
        except AttributeError:
            return None
    counts = followed.get("months", backend.get_all_records()).counts
    months = sorted((m for m in counts if m != "desconhecido"), reverse=True)
    if months and months[-1] < "1970-02":
        return None
    buckets = []
    offset = 0
    for month in [*months, "desconhecido"]:
        count = int(counts.get(month, 0))
        if count:
            buckets.append({"month": month, "count": count, "offset": offset})
            offset += count
    return buckets


# ── Documents ────────────────────────────────────────────────────────────────

_PROMPTS: dict[str, documents.PromptMatrix] = {}
_DOCUMENT_DELTA_LIMIT = 16384


def _document_model_key(engine, prompts: documents.PromptMatrix | None) -> str:
    """Identifier of the classification mode persisted alongside document_kinds."""
    if prompts is None:
        return ""
    return f"visual:{getattr(engine, 'model_name', '') or ''}"


def _labels_from_id_map(records, id_kinds: dict[int, str]) -> catalog_views.PositionLabels:
    """Materialise ``PositionLabels`` from persisted ``media_id -> kind`` rows."""
    vocabulary = catalog_views.Vocabulary()
    codes = np.full(len(records), -1, dtype=np.int32)
    counts: Counter[str] = Counter()
    positions = getattr(records, "id_positions", None)
    if positions is None:
        positions = {
            int(record.db_id or 0): idx
            for idx, record in enumerate(records)
            if getattr(record, "db_id", 0)
        }
    matched_positions: list[int] = []
    matched_kinds: list[str] = []
    for media_id, kind in id_kinds.items():
        pos = positions.get(media_id)
        if pos is not None:
            matched_positions.append(pos)
            matched_kinds.append(kind)
            counts[kind] += 1
    if matched_positions:
        codes[np.asarray(matched_positions, dtype=np.int64)] = vocabulary.encode(matched_kinds)
    return catalog_views.PositionLabels(codes, vocabulary, counts)


def _id_map_from_labels(records, labels: catalog_views.PositionLabels) -> dict[int, str]:
    """Extract ``media_id -> kind`` for every labelled position in ``records``."""
    labelled = labels.labelled()
    if not len(labelled):
        return {}
    columns = getattr(records, "columns", None)
    out: dict[int, str] = {}
    for pos in labelled.tolist():
        db_id = int(columns.db_id[pos]) if columns is not None else int(getattr(records[pos], "db_id", 0) or 0)
        kind = labels.label_at(pos)
        if db_id and kind:
            out[db_id] = str(kind)
    return out


class _PositionSlice:
    """Lazy view of ``vectors`` at ``positions`` so ``documents.classify`` only gathers candidates."""

    def __init__(self, vectors: Any, positions: np.ndarray) -> None:
        self._vectors = vectors
        self._positions = np.asarray(positions, dtype=np.int64)

    def __len__(self) -> int:
        return len(self._positions)

    def gather(self, indices: np.ndarray) -> np.ndarray:
        wanted = self._positions[np.asarray(indices, dtype=np.int64)]
        if hasattr(self._vectors, "gather"):
            return self._vectors.gather(wanted)
        return np.asarray(self._vectors[wanted], dtype=np.float32)

    def norms(self) -> np.ndarray | None:
        norms_fn = getattr(self._vectors, "norms", None)
        if norms_fn is None:
            return None
        return np.asarray(norms_fn(), dtype=np.float32)[self._positions]


def _build_document_kinds(records, engine, prompts) -> catalog_views.PositionLabels:
    """Load persisted document kinds, catching up only what changed since the last run."""
    conn = engine.db.get_connection()
    version = getattr(records, "version", None)
    wanted_key = _document_model_key(engine, prompts)
    visual_key = f"visual:{getattr(engine, 'model_name', '') or ''}"

    if version is not None:
        state = documents.read_state(conn)
        compatible_model = state is not None and (
            state.model_key == wanted_key
            or (wanted_key == "" and state.model_key == visual_key)
        )
        if (
            state is not None
            and compatible_model
            and state.rules_version == documents.RULES_VERSION
            and state.seq <= version
            and catalog_changes.can_follow(conn, state.seq)
        ):
            stored = documents.load_all(conn)
            if state.seq == version:
                return _labels_from_id_map(records, stored)
            changes = catalog_changes.since(conn, state.seq, limit=_DOCUMENT_DELTA_LIMIT)
            if changes is not None:
                for removed_id in changes.removed:
                    stored.pop(removed_id, None)
                positions = getattr(records, "id_positions", None)
                if positions is None:
                    positions = {
                        int(record.db_id or 0): idx
                        for idx, record in enumerate(records)
                        if getattr(record, "db_id", 0)
                    }
                changed_pairs = [
                    (media_id, pos)
                    for media_id in changes.changed
                    if (pos := positions.get(media_id)) is not None
                ]
                updated: dict[int, str | None] = {}
                if changed_pairs:
                    pos_arr = np.asarray([pos for _, pos in changed_pairs], dtype=np.int64)
                    fresh = _kind_labels(records, pos_arr, engine, prompts)
                    for (media_id, _), kind in zip(changed_pairs, fresh, strict=True):
                        updated[media_id] = kind
                        if kind is None:
                            stored.pop(media_id, None)
                        else:
                            stored[media_id] = kind
                # Persist only when the persisted mode matches and the snapshot is exact;
                # never downgrade a visual classification to OCR-only on a lazy restart.
                if state.model_key == wanted_key and changes.seq == version:
                    try:
                        documents.apply_delta(
                            conn,
                            updated=updated,
                            removed=changes.removed,
                            seq=version,
                            model_key=wanted_key,
                        )
                    except sqlite3.OperationalError as exc:
                        logger.debug("document_kinds delta persist skipped: %s", exc)
                return _labels_from_id_map(records, stored)

    labels = catalog_views.PositionLabels.build(records, _kind_labels, engine, prompts, chunk=16384)
    if version is not None:
        try:
            documents.replace_all(
                conn,
                _id_map_from_labels(records, labels),
                seq=version,
                model_key=wanted_key,
            )
        except sqlite3.OperationalError as exc:
            logger.debug("document_kinds persist skipped: %s", exc)
    return labels


def _advance_document_kinds(
    previous: catalog_views.PositionLabels,
    step: catalog_views.CatalogStep,
    records,
    engine,
    prompts,
) -> catalog_views.PositionLabels:
    """Carry document kinds across an in-memory catalogue step and persist the delta."""
    labels = previous.advance(step, records, _kind_labels, engine, prompts)
    conn = engine.db.get_connection()
    wanted_key = _document_model_key(engine, prompts)
    state = documents.read_state(conn)
    if (
        state is not None
        and state.seq == step.base_version
        and state.model_key == wanted_key
        and state.rules_version == documents.RULES_VERSION
    ):
        columns = getattr(records, "columns", None)
        updated: dict[int, str | None] = {}
        for pos in step.entered.tolist():
            db_id = int(columns.db_id[pos]) if columns is not None else int(getattr(records[pos], "db_id", 0) or 0)
            if db_id:
                updated[db_id] = labels.label_at(pos)
        removed: list[int] = []
        if len(step.left):
            removed = [
                int(row[0])
                for row in conn.execute(
                    "SELECT r.media_id FROM catalog_removed r WHERE r.seq > ? AND r.seq <= ?"
                    " AND NOT EXISTS (SELECT 1 FROM media m WHERE m.id = r.media_id)",
                    (step.base_version, step.version),
                )
            ]
        try:
            documents.apply_delta(
                conn,
                updated=updated,
                removed=removed,
                seq=step.version,
                model_key=wanted_key,
            )
        except sqlite3.OperationalError as exc:
            logger.debug("document_kinds advance persist skipped: %s", exc)
    return labels


def _document_kinds(backend) -> catalog_views.PositionLabels | None:
    """Each catalogue position's document kind (None: not a document), following the catalogue.

    Results are persisted in SQLite (``document_kinds``) alongside the catalogue's
    change number so a server restart only reads the small table of documents and
    classifies items changed since the last run.
    """
    engine = getattr(backend, "engine", None)
    if engine is None:
        return None
    records = backend.get_all_records()
    prompts = _prompts(engine)
    followed = getattr(backend, "_iris_document_kinds", None)
    if followed is None:
        followed = catalog_views.FollowedValue(_build_document_kinds, _advance_document_kinds)
        try:
            backend._iris_document_kinds = followed
        except AttributeError:
            pass
    key = None if prompts is None else str(getattr(engine, "model_name", "") or id(prompts))
    return followed.get(key, records, engine, prompts)


def _prompts(engine) -> documents.PromptMatrix | None:
    known = _PROMPTS.get(str(getattr(engine, "model_name", "") or ""))
    if known is not None:
        return known  # built once per model: never loads the model again
    model = getattr(engine, "model", None)
    if model is None:
        return None
    key = str(getattr(engine, "model_name", "") or id(model))
    prompts = _PROMPTS.get(key)
    if prompts is None:
        prompts = documents.build_prompts(lambda text: engine.encode_text(text, translate=False)[0])
        _PROMPTS[key] = prompts
    return prompts


def _kind_labels(records, positions: np.ndarray, engine, prompts) -> list[str | None]:
    """The document kind of each of ``positions``, from its text and its picture."""
    whole = len(positions) == len(records)
    columns = getattr(records, "columns", None)
    if columns is not None:
        ids = [int(i) for i in np.asarray(columns.db_id)[positions].tolist()]
    else:
        ids = [int(records[p].db_id or 0) for p in positions.tolist()]
    offset = {db_id: n for n, db_id in enumerate(ids) if db_id}
    conn = engine.db.get_connection()
    texts: dict[int, str] = {}
    known = list(offset)
    low, high = (min(known), max(known)) if known else (0, -1)
    if whole or (known and high - low < 2 * len(known)):
        # One range read for a run of the catalogue (kept in id order), rather
        # than a statement per 500 ids.
        rows = conn.execute(
            "SELECT id, texto_extraido FROM media WHERE id BETWEEN ? AND ?"
            " AND COALESCE(texto_extraido, '') != ''",
            (low, high),
        )
        texts = {offset[int(i)]: text for i, text in rows if int(i) in offset}
    else:
        wanted = list(offset)
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            marks = ",".join("?" * len(chunk))
            for i, text in conn.execute(
                f"SELECT id, texto_extraido FROM media WHERE id IN ({marks})"  # noqa: S608
                " AND COALESCE(texto_extraido, '') != ''",
                chunk,
            ):
                texts[offset[int(i)]] = text
    present = getattr(columns, "image_present", None) if columns is not None else None
    # The vectors of the same catalogue state as ``records``: a catch-up may
    # have swapped the engine's meanwhile.
    vectors = getattr(records, "image_vectors", None)
    if vectors is None and not hasattr(records, "image_vectors"):
        vectors = engine.image_matrix
    if prompts is None:
        vectors = None  # no model to compare pictures with: the text decides alone
    if not whole:
        if vectors is not None:
            vectors = _PositionSlice(vectors, positions)
        if present is not None:
            present = np.asarray(present)[positions]
    kinds = documents.classify(vectors, present, prompts, texts)
    return [kinds.get(n) for n in range(len(positions))]


def _documents_newest_first(operations, backend, kind: str | None) -> list[int]:
    """The documents' positions (of ``kind``, or all), newest first as the gallery's date order."""
    labels = _document_kinds(backend)
    if labels is None or not len(labels.codes):
        return []
    found = labels.labelled() if kind is None else labels.positions_of(kind)
    if not len(found):
        return []
    mtime_of = _position_mtime(backend)
    dates = np.array([mtime_of(int(p)) or 0.0 for p in found.tolist()], dtype=np.float64)
    # Newest first, ties in catalogue order: what filtering the date order gives.
    return found[np.lexsort((found, -dates))].tolist()


@router.get("/api/documents", response_model=DocumentKindsOut)
async def get_document_kinds(
    request: Request,
    light: bool = Query(False, description=LIGHT_HELP),
):
    """How many photos of each kind of document there are, with a cover each."""
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.documents"):

        def build() -> dict[str, Any]:
            ordered = _documents_newest_first(operations, backend, None)
            kinds = _document_kinds(backend)
            counts: dict[str, int] = {}
            covers: dict[str, int] = {}
            for index in ordered:
                kind = kinds.label_at(index)
                counts[kind] = counts.get(kind, 0) + 1
                covers.setdefault(kind, index)
            if covers:
                backend.prefetch_records(list(covers.values()), text=not light)
            listed = []
            for key, title in documents.kind_titles():
                if not counts.get(key):
                    continue
                record = backend.get_record(covers[key])
                listed.append({
                    "key": key,
                    "title": title,
                    "count": counts[key],
                    "cover": operations.record_to_json(record, light=light) if record else None,
                })
            return {"total": len(ordered), "kinds": listed}

        return await run_in_threadpool(build)


@router.get("/api/documents/{kind}", response_model=RecordsPageOut)
async def get_documents_of_kind(
    request: Request,
    kind: str,
    page: int = Query(1, ge=1),
    per_page: int = Query(60, ge=12, le=500),
    light: bool = Query(False, description=LIGHT_HELP),
):
    if kind not in dict(documents.kind_titles()):
        raise HTTPException(404, "Tipo de documento desconhecido")
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.documents.kind"):

        def build() -> dict[str, Any]:
            ordered = _documents_newest_first(operations, backend, kind)
            total = len(ordered)
            total_pages = max(1, (total + per_page - 1) // per_page)
            current = min(page, total_pages)
            start = (current - 1) * per_page
            shown = _page_of(backend, ordered[start : start + per_page], text=not light)
            operations.read_ahead_list(ordered, start, start + per_page, paged=True, text=not light)
            return {
                "page": current,
                "per_page": per_page,
                "total": total,
                "total_pages": total_pages,
                "records": _listed(operations, shown, light=light),
            }

        return await run_in_threadpool(build)
@router.get("/api/records/version", response_model=LibraryVersionOut)
def get_records_version(request: Request):
    """A cheap token that changes when media is added or removed.

    An open gallery asks this every few seconds to notice a phone's uploads
    without reloading pages. It reads the catalogue already in memory: no
    query, no thumbnails. Added media raises the highest id; removed media
    lowers the count, so either changes the token.
    """
    backend = _operations(request).get_backend()
    records = backend.get_all_records()
    total = len(records)
    columns = getattr(records, "columns", None)
    if columns is not None:
        highest = int(columns.db_id.max()) if total else 0
    else:
        highest = max((int(getattr(r, "db_id", 0) or 0) for r in records), default=0)
    return {"version": f"{total}:{highest}", "total": total}


def _local_day_numbers(records, positions: np.ndarray) -> list[int]:
    """Each position's local capture day as YYYYMMDD; 0 without a usable date."""
    out = []
    for value in np.asarray(records.columns.file_mtime, dtype=np.float64)[positions].tolist():
        try:
            day = dt.datetime.fromtimestamp(value).date() if value and value == value else None
        except (OverflowError, OSError, ValueError):
            day = None
        out.append(day.year * 10000 + day.month * 100 + day.day if day else 0)
    return out


def _day_numbers(backend) -> np.ndarray | None:
    """Each position's local day (YYYYMMDD, 0: none), following the catalogue; None without columns."""
    records = backend.get_all_records()
    if getattr(records, "columns", None) is None:
        return None
    followed = getattr(backend, "_iris_local_days", None)
    if followed is None:
        followed = catalog_views.followed_array(
            lambda recs, positions: _local_day_numbers(recs, positions), np.int64, 0
        )
        try:
            backend._iris_local_days = followed
        except AttributeError:
            return None
    return followed.get(None, records)


def _same_day_positions(backend, today: dt.date) -> list[int] | None:
    """Positions taken on today's month and day in an earlier year; None without columns.

    Reading each item's date in local time on every visit cost the library's
    size; the day of each position follows the catalogue (core/catalog_views)
    and the visit compares integers. :func:`on_this_day` still checks each one.
    """
    days = _day_numbers(backend)
    if days is None:
        return None
    wanted = [today.month * 100 + today.day]
    if (today.month, today.day) == (2, 28):
        wanted.append(229)  # a leap day comes back on the 28th (core/memories)
    mask = (days > 0) & (days // 10000 < today.year) & np.isin(days % 10000, wanted)
    return np.flatnonzero(mask).tolist()


# How many photos the card of an earlier year shows.
MEMORY_COVERS = 3


def _memory_covers(backend, indices: Sequence[int], count: int) -> list[int]:
    """Which of a day's items stand for it: photos from the camera, screenshots only for want of others.

    Taken along the day rather than from its start, where a burst of the same
    scene would fill the card.
    """
    engine = getattr(backend, "engine", None)
    if engine is None or len(indices) <= 1:
        return list(indices[:count])
    sources = smart_albums.source_album_ids(engine.db.get_connection())
    db_id = _position_db_ids(backend)
    camera, others, screenshots = [], [], []
    for index in indices:
        item = db_id(index)
        kind = camera if item in sources["camera"] else screenshots if item in sources["screenshots"] else others
        kind.append(index)
    chosen: list[int] = []
    for kind in (camera, others, screenshots):
        wanted = min(count - len(chosen), len(kind))
        chosen += [kind[i * len(kind) // wanted] for i in range(wanted)]
    return chosen


@router.get("/api/records/on-this-day", response_model=OnThisDayOut)
async def get_records_on_this_day(
    request: Request,
    date: str = Query("", description="YYYY-MM-DD; o dia local de quem pede. Padrão: hoje no servidor."),
    per_year: int = Query(30, ge=1, le=200),
    light: bool = Query(False, description=LIGHT_HELP),
):
    """Media taken on this month and day in earlier years, newest year first."""
    if date:
        try:
            today = dt.date.fromisoformat(date)
        except ValueError as exc:
            raise HTTPException(400, "Data inválida; use AAAA-MM-DD") from exc
    else:
        today = dt.date.today()
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.records.on_this_day"):

        def build() -> list[dict[str, Any]]:
            mtime_of = _position_mtime(backend)
            candidates = _same_day_positions(backend, today)
            if candidates is None:
                candidates = operations.sorted_records(backend, "data", 0)
            dated = ((index, mtime_of(index)) for index in candidates)
            years = []
            for year, indices in on_this_day(dated, today):
                shown = _page_of(backend, indices[:per_year], text=not light)
                years.append({
                    "year": year,
                    "years_ago": today.year - year,
                    "total": len(indices),
                    "records": _listed(operations, shown, light=light),
                    "covers": _listed(operations, _page_of(
                        backend, _memory_covers(backend, indices, MEMORY_COVERS), text=not light
                    ), light=light),
                })
            return years

        years = await run_in_threadpool(build)
        return {"date": today.isoformat(), "years": years}


def _named_position(backend, idx: int, db_id: int | None) -> int:
    """Where the item is: the position a page knew, or the current one of its lasting id."""
    position = position_for_db_id(backend.get_all_records(), db_id) if db_id is not None else idx
    if position is None:
        raise HTTPException(404, "Record not found")
    return position


@router.get("/api/records/by-id/{db_id}", response_model=RecordDetailOut)
def get_record_detail_by_id(request: Request, db_id: int):
    """Fetch a record by its stable database id rather than a positional catalogue index."""
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.record_detail"):
        position = position_for_db_id(backend.get_all_records(), db_id)
        if position is None:
            raise HTTPException(404, "Record not found")
        result = _record_detail(operations, backend, position)
        if result is None:
            raise HTTPException(404, "Record not found")
        operations.read_ahead_open(position, lambda pos: _record_detail(operations, backend, pos))
        return result


@router.get("/api/records/{idx}", response_model=RecordDetailOut)
def get_record_detail(
    request: Request,
    idx: int,
    db_id: int | None = Query(
        None,
        ge=1,
        description="Resolve by stable database id instead of catalogue position when set.",
    ),
):
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.record_detail"):
        position = _named_position(backend, idx, db_id)
        result = _record_detail(operations, backend, position)
        if result is None:
            raise HTTPException(404, "Record not found")
        # The neighbours are warmed by building their answers the same way.
        operations.read_ahead_open(position, lambda pos: _record_detail(operations, backend, pos))
        return result


def _record_detail(operations, backend, idx: int) -> dict[str, Any] | None:
    """An item's detail answer, or None when there is no such item."""
    record = backend.get_record(idx)
    if record is None:
        return None
    result = operations.record_to_json(record)
    operations.attach_persons([result])
    result["caminho"] = record.caminho
    result["score_details"] = {}
    try:
        result["collections"] = (
            backend.get_record_collections(record.db_id) if record.db_id else []
        )
    except Exception:
        result["collections"] = []
    try:
        result["concepts"] = (
            backend.get_media_concepts(record.db_id)
            if backend.has_concept_tables() and record.db_id
            else []
        )
    except Exception:
        result["concepts"] = []
    return result


def _library_database(backend):
    engine = getattr(backend, "engine", None)
    db_path = getattr(engine, "db_path", None)
    if not db_path:
        raise HTTPException(503, "Biblioteca indisponível")
    return engine.db.get_connection(), db_path


@router.post("/api/records/{idx}/favorite", response_model=OkOut)
async def set_record_favorite(
    request: Request, idx: int, favorite: bool = Form(...), db_id: int | None = Form(None, ge=1)
):
    """Mark or unmark an item with a heart; the catalogue itself is untouched."""
    backend = _operations(request).get_backend()
    record = backend.get_record(_named_position(backend, idx, db_id))
    if record is None or not record.db_id:
        raise HTTPException(404, "Record not found")
    conn, db_path = _library_database(backend)
    await run_in_threadpool(favorites.set_favorite, conn, db_path, int(record.db_id), favorite)
    return {"ok": True, "favorite": favorite}


def _favorite_positions(operations, backend, hearts: frozenset[int]) -> list[int]:
    """The favourites' positions in the gallery's date order (newest first).

    Each favourite is found by id and only they are sorted: walking the whole
    library's order to keep a handful made every visit cost the library's size.
    The key is the gallery's own: the date (none counts as 0), ties by position.
    """
    records = backend.get_all_records()
    columns = getattr(records, "columns", None)
    positions = getattr(records, "id_positions", None)
    if columns is None or positions is None:
        db_id_of = _position_db_ids(backend)
        return [index for index in operations.sorted_records(backend, "data", 0) if db_id_of(index) in hearts]
    mask = catalog_views.id_mask(records, hearts)
    found = np.flatnonzero(mask).tolist()

    def newest_first(position: int) -> tuple[float, int]:
        value = float(columns.file_mtime[position])
        return (-(0.0 if value != value else value), position)

    return sorted(found, key=newest_first)


@router.get("/api/favorites", response_model=RecordsPageOut)
def get_favorites(
    request: Request,
    page: int = Query(1, ge=1),
    per_page: int = Query(60, ge=12, le=500),
    light: bool = Query(False, description=LIGHT_HELP),
):
    """The favourites, newest photo first, paged like the gallery."""
    operations = _operations(request)
    backend = operations.get_backend()
    conn, db_path = _library_database(backend)
    with trace("api.favorites"):
        hearts = favorites.favorite_ids(conn, db_path)
        record_indices = _favorite_positions(operations, backend, hearts)
        total = len(record_indices)
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        start = (page - 1) * per_page
        shown = _page_of(backend, record_indices[start : start + per_page], text=not light)
        records = _listed(operations, shown, light=light)
        operations.read_ahead_list(record_indices, start, start + per_page, paged=True, text=not light)
        return {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": total_pages,
            "records": records,
        }


def _keep_metadata(backend: Any, db_id: int, raw: str, curated: dict[str, Any]) -> None:
    try:
        backend.replace_record_metadata_json(db_id, raw, json.dumps(curated, ensure_ascii=False))
    except Exception:
        # Read from the file again the next time.
        logger.warning("record_metadata_store_failed db_id=%s", db_id, exc_info=True)


@router.get("/api/records/{idx}/metadata", response_model=RecordMetadataOut)
def get_record_metadata(
    request: Request, idx: int, background: BackgroundTasks, db_id: int | None = Query(None, ge=1)
):
    """Return stored metadata and full metadata read from the original."""
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.record_metadata"):
        record = backend.get_record(_named_position(backend, idx, db_id))
        if record is None:
            raise HTTPException(404, "Record not found")
        path = record.resolved_path or ""
        path_exists = bool(path) and os.path.exists(path)

        curated: dict[str, Any] = {}
        raw = ""
        try:
            raw = backend.get_record_metadata_json(record.db_id) if record.db_id else ""
            if raw:
                curated = json.loads(raw)
        except Exception:
            curated = {}
        if path_exists and (not curated or needs_file_metadata(curated)):
            # Legacy rows predate stored extraction, and device sync catalogs without
            # reading the file: read GPS, place and device now, once, and keep them.
            extracted = extract_metadata(path)
            curated = merge_file_metadata(curated, extracted) if curated else extracted
            if record.db_id:
                # Kept after the answer is sent: the write waits its turn behind
                # an import, and the person only asked to read.
                background.add_task(_keep_metadata, backend, record.db_id, raw, curated)

        full = extract_full_metadata(path) if path_exists else {}
        return {"curated": curated, "full": full, "path_exists": path_exists}


@router.post("/api/records/{idx}/rename", response_model=OkOut)
async def rename_record(
    request: Request, idx: int, name: str = Form(...), db_id: int | None = Form(None, ge=1)
):
    """Rename the source file while keeping all catalog path columns in sync."""
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.records.rename"):
        record = backend.get_record(_named_position(backend, idx, db_id))
        if record is None:
            raise HTTPException(404, "Record not found")

        requested = name.strip()
        if not requested:
            raise HTTPException(400, "Informe um nome")
        if any(separator in requested for separator in ("/", "\\", "\0")) or requested in (
            ".",
            "..",
        ):
            raise HTTPException(400, "O nome não pode conter caminho")

        current = Path(record.resolved_path or "")
        if not current.is_file():
            raise HTTPException(409, "Arquivo original indisponível")

        stem = Path(requested).stem or requested
        target = current.with_name(stem + current.suffix)
        if target == current:
            return {"ok": True, "arquivo": current.name}
        if target.exists():
            raise HTTPException(409, "Já existe um arquivo com esse nome")

        await run_in_threadpool(os.rename, current, target)

        def update_rows() -> None:
            # Reuse the engine connection; closing it would invalidate the backend.
            connection = operations.backend_connection()
            row = connection.execute(
                "SELECT arquivo, caminho, relative_path, storage_path FROM media WHERE id = ?",
                (record.db_id,),
            ).fetchone()
            if row is None:
                return

            def swap_name(value: str | None) -> str | None:
                return str(PurePosixPath(value).with_name(target.name)) if value else value

            connection.execute(
                "UPDATE media SET arquivo = ?, caminho = ?, relative_path = ?, "
                "storage_path = ? WHERE id = ?",
                (
                    target.name,
                    str(target),
                    swap_name(row["relative_path"]),
                    swap_name(row["storage_path"]),
                    record.db_id,
                ),
            )
            connection.commit()

        try:
            await run_in_threadpool(update_rows)
        except Exception:
            # Keep the database and filesystem consistent if the update fails.
            await run_in_threadpool(os.rename, target, current)
            raise

        await run_in_threadpool(operations.refresh_backend_metadata)
        return {"ok": True, "arquivo": target.name}
