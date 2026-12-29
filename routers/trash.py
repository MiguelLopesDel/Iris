"""HTTP adapter for the trash: moving media there, listing and restoring it."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    Form,
    HTTPException,
    Query,
    Request,
)
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from core.catalog import equivalence_graph
from core.catalog.api_models import (
    TrashOut,
)
from core.imaging.http_cache import PER_ACCOUNT, cached_file_response
from core.instance.perf import trace
from core.library import library_trash
from core.search.search_types import IndexRecord

router = APIRouter(tags=["trash"])
logger = logging.getLogger("iris")


@dataclass(frozen=True)
class TrashRouteOperations:
    """What the trash endpoints need from the running server."""

    active_config: Any
    backend_registry: Any
    backend_connection: Any
    current_user: Any
    generate_thumbnail: Any
    get_backend: Any
    library_trash_days: Any
    mark_removed_in_graph: Any
    maybe_auto_snapshot: Any
    record_for_db_id: Any
    reload_backend: Any
    remember_before_removal: Any
    # The hearts kept in memory: a restored photo may bring one back.
    forget_favorites: Any = lambda _db_path: None


def _ops(request: Request) -> TrashRouteOperations:
    return request.app.state.trash_route_operations


_OPS = Depends(_ops)


def _library_db_path(ops: TrashRouteOperations) -> Path:
    """The catalogue this request's backend serves -- never a global default.

    Taking it from configuration instead would let a request whose backend is
    a different (or a test's fake) catalogue act on whatever database the
    install points at.
    """
    db_path = getattr(getattr(ops.get_backend(), "engine", None), "db_path", None)
    if not db_path:
        raise HTTPException(503, "Catálogo indisponível para a lixeira")
    return Path(db_path)


def _trash_items(ops: TrashRouteOperations, originals: dict[int, Path | None]) -> list[int]:
    """Seam for tests: the catalogue rows and files leave together."""
    return library_trash.move_to_trash(_library_db_path(ops), originals)


def _catalog_changed(ops: TrashRouteOperations) -> None:
    """Items left or came back: the backend applies exactly those, now.

    The person expects the gallery to show it on the next request, and it
    costs the items moved, not the library: the catalogue says which items
    changed and the vector sidecars are updated in place
    (IrisEngine.catch_up). This used to drop the backend, so the next request
    read the whole library again, and then rebuild it a second time.
    """
    user = ops.current_user()
    if user is not None:
        ops.backend_registry().catch_up(user.id)
        return
    engine = getattr(ops.get_backend(), "engine", None)
    if engine is not None and getattr(engine, "_loaded_version", None) is not None:
        engine.catch_up()
        return
    ops.reload_backend()


@router.post("/api/trash", response_model=TrashOut)
async def trash_records(db_ids: str = Form(...), ops: TrashRouteOperations = _OPS):
    """Move items to the Iris trash: gone from the library, restorable for a while."""
    await run_in_threadpool(ops.maybe_auto_snapshot, "pre-trash")
    with trace("api.trash"):
        ids = [int(x) for x in db_ids.split(",") if x.strip().isdigit()]
        records: dict[int, IndexRecord] = {}
        originals: dict[int, Path | None] = {}
        for db_id in ids:
            record = ops.record_for_db_id(db_id)
            if record is None:
                continue
            records[db_id] = record
            path = record.resolved_path
            originals[db_id] = Path(path) if path and os.path.exists(path) else None

        # Fingerprints can only be read while the file is on disk, and a later
        # detector cannot link what it can never fingerprint. A failure to
        # record refuses the removal instead of proceeding: not freeing space
        # is recoverable, destroying the evidence is not.
        doomed = [r for i, r in records.items() if r.content_hash and originals[i] is not None]
        try:
            await run_in_threadpool(ops.remember_before_removal, doomed)
        except Exception as exc:
            logger.error("equivalence graph: recusando remover sem registrar: %s", exc)
            raise HTTPException(
                503, "Não foi possível registrar as evidências antes de remover"
            ) from exc

        moved = await run_in_threadpool(_trash_items, ops, originals)
        await run_in_threadpool(
            ops.mark_removed_in_graph,
            [records[i].content_hash for i in moved if records[i].content_hash],
        )
        if moved:
            await run_in_threadpool(_catalog_changed, ops)
        return {"moved": len(moved), "failed": len(ids) - len(moved)}


def _trash_item_json(item: library_trash.TrashedItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "name": item.name,
        "size_bytes": item.size_bytes,
        "trashed_at": item.trashed_at,
        "purge_after": item.purge_after,
        "thumbnail_url": f"/api/trash/items/{item.id}/thumbnail" if item.has_file else None,
    }


@router.get("/api/trash/items")
async def list_trashed(limit: int = Query(60, ge=1, le=200), before: int | None = Query(None), ops: TrashRouteOperations = _OPS):
    days = ops.library_trash_days()
    db_path = _library_db_path(ops)

    def _load() -> list[library_trash.TrashedItem]:
        # Lazily finish what the hourly sweep would, so the list never shows
        # an item past its date.
        library_trash.purge_expired(db_path, days)
        return library_trash.list_trash(db_path, days, limit, before)

    items = await run_in_threadpool(_load)
    return {
        "items": [_trash_item_json(item) for item in items],
        "next_before": items[-1].id if len(items) == limit else None,
        "trash_days": days,
    }


@router.get("/api/trash/items/{item_id}/thumbnail")
async def trashed_thumbnail(request: Request, item_id: int, ops: TrashRouteOperations = _OPS):
    try:
        held = library_trash.trashed_file(_library_db_path(ops), item_id)
    except library_trash.TrashItemNotFound as exc:
        raise HTTPException(404, "Item não encontrado na lixeira") from exc
    thumb = held.parent / library_trash.PREVIEW_NAME
    if not thumb.exists():
        await run_in_threadpool(ops.generate_thumbnail, str(held), thumb)
    if not thumb.exists():
        raise HTTPException(404, "Sem miniatura")
    return cached_file_response(
        request, thumb, media_type="image/jpeg", cache_control=PER_ACCOUNT
    )


class RestoreTrashIn(BaseModel):
    ids: list[int]


@router.post("/api/trash/restore")
async def restore_trashed(payload: RestoreTrashIn, ops: TrashRouteOperations = _OPS):
    db_path = _library_db_path(ops)
    restored: list[tuple[int, str | None]] = []
    conflicts: list[int] = []
    missing: list[int] = []
    skipped = 0
    for item_id in payload.ids:
        try:
            done, lost = await run_in_threadpool(library_trash.restore, db_path, [item_id])
        except library_trash.TrashRestoreConflict:
            conflicts.append(item_id)
            continue
        except library_trash.TrashItemNotFound:
            missing.append(item_id)
            continue
        restored += done
        skipped += lost
    if restored:
        ops.forget_favorites(db_path)
        await run_in_threadpool(_mark_restored_in_graph, ops, restored)
        await run_in_threadpool(_catalog_changed, ops)
    return {
        "restored": [item_id for item_id, _ in restored],
        "conflicts": conflicts,
        "missing": missing,
        "links_not_restored": skipped,
    }


def _mark_restored_in_graph(ops: TrashRouteOperations, restored: list[tuple[int, str | None]]) -> None:
    try:
        conn = ops.backend_connection()
        equivalence_graph.mark_restored(
            conn, [(content_hash, item_id) for item_id, content_hash in restored if content_hash]
        )
        conn.commit()
    except Exception as exc:
        logger.warning("equivalence graph: falha ao desfazer remoção: %s", exc)
