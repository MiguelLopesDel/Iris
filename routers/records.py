"""HTTP adapter for the legacy paginated gallery and timeline."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from core import documents, favorites, search_filters, smart_albums
from core.api_models import (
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
from core.media_metadata import (
    extract_full_metadata,
    extract_metadata,
    merge_file_metadata,
    needs_file_metadata,
)
from core.memories import on_this_day
from core.perf import trace
from core.search_engine import MEDIA_KIND_EXTENSIONS

router = APIRouter(tags=["records"])
logger = logging.getLogger("iris")


@dataclass(frozen=True)
class RecordRouteOperations:
    """Existing catalog operations used by the record HTTP endpoints."""

    get_backend: Callable[[], Any]
    options_from_params: Callable[..., Any]
    sorted_records: Callable[[Any, str, int], list[int]]
    filter_records: Callable[[list[int], Any, Any], list[int]]
    record_to_json: Callable[[Any], dict[str, Any]]
    attach_persons: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]
    backend_connection: Callable[[], Any]
    invalidate_view_caches: Callable[[], None]
    refresh_backend_metadata: Callable[[], None]


def _operations(request: Request) -> RecordRouteOperations:
    return request.app.state.record_route_operations


def _type_counts(backend) -> dict[str, int]:
    """How many images, videos and audio files the library holds.

    Counted with the same extension sets the ``media_type`` filter uses, so a
    chip's count matches what choosing it shows. Kept on the backend object
    with the catalogue's size: a rebuilt catalogue or a new upload recounts.
    """
    records = backend.get_all_records()
    # The catalogue's state: a followed catalogue changes in place of being
    # rebuilt, and a rename keeps its size.
    size = (getattr(records, "version", None), len(records))
    cached = getattr(backend, "_iris_type_counts", None)
    if cached is not None and cached[0] == size:
        return cached[1]
    columns = getattr(records, "columns", None)
    names = columns.arquivo if columns is not None else [r.arquivo for r in records]
    counts = dict.fromkeys(MEDIA_KIND_EXTENSIONS, 0)
    for name in names:
        ext = os.path.splitext(str(name))[1].lower()
        for kind, extensions in MEDIA_KIND_EXTENSIONS.items():
            if ext in extensions:
                counts[kind] += 1
                break
    try:
        backend._iris_type_counts = (size, counts)
    except AttributeError:
        pass
    return counts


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


async def filter_ids(
    backend, date_from: str, date_to: str, location: str, source: str, person_id: int
) -> frozenset[int] | None:
    """Media ids passing the search filters; None without any (see core/search_filters.py)."""
    try:
        filters = search_filters.parse_filters(date_from, date_to, location, source, person_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if filters.empty:
        return None
    engine = getattr(backend, "engine", None)
    if engine is None:
        return frozenset()
    return await run_in_threadpool(
        search_filters.allowed_ids, engine.db.get_connection(), backend.get_all_records(), filters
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
        return await run_in_threadpool(
            search_filters.facets, engine.db.get_connection(), backend.get_all_records()
        )


@router.get("/api/albums/smart", response_model=SmartAlbumsOut)
async def get_smart_albums(request: Request):
    """The albums the library makes by itself, each with its size and newest item as cover."""
    operations = _operations(request)
    backend = operations.get_backend()

    def build() -> list[dict[str, Any]]:
        newest_first = operations.sorted_records(backend, "data", 0)
        engine = getattr(backend, "engine", None)
        sources = smart_albums.source_album_ids(engine.db.get_connection()) if engine is not None else None
        albums = []
        # "all" first: the whole library, the card that leads back to the gallery.
        for key in ("all", *smart_albums.SMART_ALBUMS):
            belongs = _album_filter(backend, key, sources)
            members = [index for index in newest_first if belongs(index)]
            cover = backend.get_record(members[0]) if members else None
            albums.append({
                "key": key,
                "count": len(members),
                "cover_url": operations.record_to_json(cover)["thumbnail_url"] if cover is not None else "",
            })
        return albums

    with trace("api.albums.smart"):
        return {"albums": await run_in_threadpool(build)}


@router.get("/api/records", response_model=RecordsPageOut)
async def get_records(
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
        if album:
            belongs = await run_in_threadpool(_album_filter, backend, album)
            record_indices = [index for index in record_indices if belongs(index)]
        allowed = await filter_ids(backend, date_from, date_to, location, source, person_id)
        if allowed is not None:
            db_ids = _position_db_ids(backend)
            record_indices = [index for index in record_indices if db_ids(index) in allowed]

        total = len(record_indices)
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        start = (page - 1) * per_page
        page_records = [
            record
            for index in record_indices[start : start + per_page]
            if (record := backend.get_record(index)) is not None
        ]

        # Thumbnail generation can decode source media on a cache miss. Keep
        # that CPU-bound work off the event loop so concurrent requests proceed.
        records = await run_in_threadpool(
            lambda: operations.attach_persons(
                [operations.record_to_json(record) for record in page_records]
            )
        )
        return {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": total_pages,
            "missing_count": sum(
                1
                for record in page_records
                if not record.resolved_path or not os.path.exists(record.resolved_path)
            ),
            "records": records,
            "type_counts": await run_in_threadpool(_type_counts, backend),
        }


@router.get("/api/records/timeline", response_model=TimelineOut)
async def get_records_timeline(
    request: Request,
    media_type: str = Query("all"),
    collection_ids: str = Query(""),
    concept_ids: str = Query(""),
):
    """Return record counts and start offsets grouped by capture month."""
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

        buckets = await run_in_threadpool(build_buckets)
        return {"total": sum(bucket["count"] for bucket in buckets), "buckets": buckets}


# ── Documents ────────────────────────────────────────────────────────────────

_PROMPTS: dict[str, documents.PromptMatrix] = {}


def _document_kinds(backend) -> dict[int, str]:
    """Catalogue position → document kind, computed once per loaded catalogue.

    Kept on the backend object with the catalogue state it was computed for,
    so it never outlives the records it describes.
    """
    records = backend.get_all_records()
    state = (getattr(records, "version", None), len(records))
    cached = getattr(backend, "_iris_document_kinds", None)
    if cached is not None and cached[0] == state:
        return cached[1]
    engine = getattr(backend, "engine", None)
    if engine is None:
        return {}
    columns = getattr(records, "columns", None)
    positions = (
        {int(db_id): i for i, db_id in enumerate(columns.db_id)} if columns is not None
        else {int(r.db_id): i for i, r in enumerate(records) if r.db_id}
    )
    conn = engine.db.get_connection()
    texts = {
        positions[int(db_id)]: text
        for db_id, text in conn.execute(
            "SELECT id, texto_extraido FROM memes WHERE COALESCE(texto_extraido, '') != ''"
        )
        if int(db_id) in positions
    }
    prompts = None
    model = getattr(engine, "model", None)
    if model is not None:
        key = str(getattr(engine, "model_name", "") or id(model))
        prompts = _PROMPTS.get(key)
        if prompts is None:
            prompts = documents.build_prompts(lambda text: engine.encode_text(text, translate=False)[0])
            _PROMPTS[key] = prompts
    present = getattr(columns, "image_present", None) if columns is not None else None
    # The vectors of the same catalogue state as ``records``: a catch-up may
    # have swapped the engine's meanwhile.
    vectors = getattr(records, "image_vectors", None)
    if vectors is None and not hasattr(records, "image_vectors"):
        vectors = engine.image_matrix
    kinds = documents.classify(vectors, present, prompts, texts)
    try:
        backend._iris_document_kinds = (state, kinds)
    except AttributeError:
        pass
    return kinds


def _documents_newest_first(operations, backend, kind: str | None) -> list[int]:
    kinds = _document_kinds(backend)
    return [
        index
        for index in operations.sorted_records(backend, "data", 0)
        if index in kinds and (kind is None or kinds[index] == kind)
    ]


@router.get("/api/documents", response_model=DocumentKindsOut)
async def get_document_kinds(request: Request):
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
                kind = kinds[index]
                counts[kind] = counts.get(kind, 0) + 1
                covers.setdefault(kind, index)
            listed = []
            for key, title in documents.kind_titles():
                if not counts.get(key):
                    continue
                record = backend.get_record(covers[key])
                listed.append({
                    "key": key,
                    "title": title,
                    "count": counts[key],
                    "cover": operations.record_to_json(record) if record else None,
                })
            return {"total": len(ordered), "kinds": listed}

        return await run_in_threadpool(build)


@router.get("/api/documents/{kind}", response_model=RecordsPageOut)
async def get_documents_of_kind(
    request: Request,
    kind: str,
    page: int = Query(1, ge=1),
    per_page: int = Query(60, ge=12, le=500),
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
            shown = [backend.get_record(i) for i in ordered[start : start + per_page]]
            return {
                "page": current,
                "per_page": per_page,
                "total": total,
                "total_pages": total_pages,
                "records": operations.attach_persons(
                    [operations.record_to_json(r) for r in shown if r]
                ),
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


@router.get("/api/records/on-this-day", response_model=OnThisDayOut)
async def get_records_on_this_day(
    request: Request,
    date: str = Query("", description="YYYY-MM-DD; o dia local de quem pede. Padrão: hoje no servidor."),
    per_year: int = Query(30, ge=1, le=200),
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
            dated = ((index, mtime_of(index)) for index in operations.sorted_records(backend, "data", 0))
            years = []
            for year, indices in on_this_day(dated, today):
                shown = [
                    record
                    for index in indices[:per_year]
                    if (record := backend.get_record(index)) is not None
                ]
                years.append({
                    "year": year,
                    "years_ago": today.year - year,
                    "total": len(indices),
                    "records": operations.attach_persons(
                        [operations.record_to_json(record) for record in shown]
                    ),
                })
            return years

        years = await run_in_threadpool(build)
        return {"date": today.isoformat(), "years": years}


@router.get("/api/records/{idx}", response_model=RecordDetailOut)
async def get_record_detail(request: Request, idx: int):
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.record_detail"):
        record = backend.get_record(idx)
        if record is None:
            raise HTTPException(404, "Record not found")
        result = await run_in_threadpool(operations.record_to_json, record)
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
async def set_record_favorite(request: Request, idx: int, favorite: bool = Form(...)):
    """Mark or unmark an item with a heart; the catalogue itself is untouched."""
    backend = _operations(request).get_backend()
    record = backend.get_record(idx)
    if record is None or not record.db_id:
        raise HTTPException(404, "Record not found")
    conn, db_path = _library_database(backend)
    await run_in_threadpool(favorites.set_favorite, conn, db_path, int(record.db_id), favorite)
    return {"ok": True, "favorite": favorite}


@router.get("/api/favorites", response_model=RecordsPageOut)
async def get_favorites(
    request: Request,
    page: int = Query(1, ge=1),
    per_page: int = Query(60, ge=12, le=500),
):
    """The favourites, newest photo first, paged like the gallery."""
    operations = _operations(request)
    backend = operations.get_backend()
    conn, db_path = _library_database(backend)
    with trace("api.favorites"):
        hearts = favorites.favorite_ids(conn, db_path)
        db_id_of = _position_db_ids(backend)
        record_indices = [
            index for index in operations.sorted_records(backend, "data", 0) if db_id_of(index) in hearts
        ]
        total = len(record_indices)
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        start = (page - 1) * per_page
        shown = [backend.get_record(index) for index in record_indices[start : start + per_page]]
        records = await run_in_threadpool(
            lambda: operations.attach_persons([operations.record_to_json(r) for r in shown if r])
        )
        return {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": total_pages,
            "records": records,
        }


@router.get("/api/records/{idx}/metadata", response_model=RecordMetadataOut)
async def get_record_metadata(request: Request, idx: int):
    """Return stored metadata and full metadata read from the original."""
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.record_metadata"):
        record = backend.get_record(idx)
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
            extracted = await run_in_threadpool(extract_metadata, path)
            curated = merge_file_metadata(curated, extracted) if curated else extracted
            if record.db_id:
                try:
                    await run_in_threadpool(
                        backend.replace_record_metadata_json,
                        record.db_id,
                        raw,
                        json.dumps(curated, ensure_ascii=False),
                    )
                except Exception:
                    logger.warning("record_metadata_store_failed db_id=%s", record.db_id, exc_info=True)

        full = await run_in_threadpool(extract_full_metadata, path) if path_exists else {}
        return {"curated": curated, "full": full, "path_exists": path_exists}


@router.post("/api/records/{idx}/rename", response_model=OkOut)
async def rename_record(request: Request, idx: int, name: str = Form(...)):
    """Rename the source file while keeping all catalog path columns in sync."""
    operations = _operations(request)
    backend = operations.get_backend()
    with trace("api.records.rename"):
        record = backend.get_record(idx)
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
                "SELECT arquivo, caminho, relative_path, storage_path FROM memes WHERE id = ?",
                (record.db_id,),
            ).fetchone()
            if row is None:
                return

            def swap_name(value: str | None) -> str | None:
                return str(PurePosixPath(value).with_name(target.name)) if value else value

            connection.execute(
                "UPDATE memes SET arquivo = ?, caminho = ?, relative_path = ?, "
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

        operations.invalidate_view_caches()
        await run_in_threadpool(operations.refresh_backend_metadata)
        return {"ok": True, "arquivo": target.name}
