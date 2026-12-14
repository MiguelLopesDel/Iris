"""HTTP adapter for albums (collections): listing, members, cover."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request

from core.catalog.api_models import (
    LIGHT_HELP,
    CollectionMembersAddedOut,
    CollectionMembersOut,
    CollectionsOut,
    OkOut,
)
from core.instance.perf import trace

router = APIRouter(tags=["collections"])


@dataclass(frozen=True)
class CollectionRouteOperations:
    """What the album endpoints need from the running server."""

    get_backend: Callable[[], Any]
    record_for_db_id: Callable[[int], Any]
    # light=True: the grid's fields only, no text read (server._record_to_json).
    record_to_json: Callable[..., dict[str, Any]]
    thumbnail_url: Callable[[Any], str]
    # Read-ahead of a list served (server._read_ahead_list).
    read_ahead_list: Callable[..., None] = lambda *args, **kwargs: None


def _ops(request: Request) -> CollectionRouteOperations:
    return request.app.state.collection_route_operations


_OPS = Depends(_ops)


@router.get("/api/collections", response_model=CollectionsOut)
def list_collections(ops: CollectionRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.collections.list"):
        collections = backend.list_collections()
        cover_ids = [int(c.get("cover_db_id") or 0) for c in collections]
        non_zero = [cid for cid in cover_ids if cid > 0]
        if non_zero and hasattr(backend, "prefetch_records"):
            records = backend.get_all_records()
            id_positions = getattr(records, "id_positions", None)
            if id_positions is not None:
                positions = [pos for cid in non_zero if (pos := id_positions.get(cid)) is not None]
                if positions:
                    backend.prefetch_records(positions, text=False)
        for collection in collections:
            record = ops.record_for_db_id(collection.pop("cover_db_id", None) or 0)
            collection["cover_url"] = ops.thumbnail_url(record) if record is not None else ""
        return {"collections": collections}


@router.post("/api/collections", response_model=OkOut)
async def create_collection(name: str = Form(...), ops: CollectionRouteOperations = _OPS):
    clean = name.strip()
    if not clean:
        raise HTTPException(status_code=400, detail="O nome do álbum não pode ficar em branco")
    backend = ops.get_backend()
    with trace("api.collections.create"):
        collection_id = backend.create_collection(clean)
        if not isinstance(collection_id, int):
            collection_id = None
        return {"ok": True, "collection_id": collection_id}


@router.post("/api/collections/{col_id}/rename", response_model=OkOut)
async def rename_collection(col_id: int, name: str = Form(...), ops: CollectionRouteOperations = _OPS):
    clean = name.strip()
    if not clean:
        raise HTTPException(status_code=400, detail="O nome do álbum não pode ficar em branco")
    backend = ops.get_backend()
    with trace("api.collections.rename"):
        if backend.rename_collection(col_id, clean) is False:
            raise HTTPException(status_code=404, detail="Álbum não encontrado")
        return {"ok": True}


@router.post("/api/collections/{col_id}/cover", response_model=OkOut)
async def set_collection_cover(col_id: int, db_id: int = Form(0), ops: CollectionRouteOperations = _OPS):
    """Make an item of the album its cover; ``db_id=0`` goes back to the newest item."""
    backend = ops.get_backend()
    with trace("api.collections.cover"):
        if not backend.set_collection_cover(col_id, db_id or None):
            raise HTTPException(status_code=400, detail="O item não está neste álbum")
        return {"ok": True}


@router.post("/api/collections/{col_id}/delete", response_model=OkOut)
async def delete_collection(col_id: int, ops: CollectionRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.collections.delete"):
        if backend.delete_collection(col_id) is False:
            raise HTTPException(status_code=404, detail="Álbum não encontrado")
        return {"ok": True}


@router.get("/api/collections/{col_id}/members", response_model=CollectionMembersOut)
def get_collection_members(
    col_id: int,
    light: bool = Query(False, description=LIGHT_HELP),
    ops: CollectionRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace("api.collections.members"):
        db_ids = backend.get_collection_members(col_id)

        # Each member looked up by id, not a pass over the whole library.
        indices = [backend.index_of_db_id(db_id) for db_id in db_ids]
        backend.prefetch_records([index for index in indices if index is not None], text=not light)
        found = (ops.record_for_db_id(db_id) for db_id in db_ids)
        shown = [index for index in indices if index is not None]
        ops.read_ahead_list(shown, 0, len(shown), paged=False, text=not light)
        return {
            "db_ids": db_ids,
            "records": [ops.record_to_json(r, light=light) for r in found if r is not None],
        }


@router.post("/api/collections/{col_id}/members", response_model=CollectionMembersAddedOut)
async def add_collection_members(col_id: int, db_ids: str = Form(...), ops: CollectionRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.collections.add_members"):
        ids = [int(x) for x in db_ids.split(",") if x.strip().isdigit()]
        n = backend.add_records_to_collection(ids, col_id)
        return {"added": n}


@router.post("/api/collections/{col_id}/members/remove", response_model=OkOut)
async def remove_collection_members(col_id: int, db_ids: str = Form(...), ops: CollectionRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.collections.remove_members"):
        ids = [int(x) for x in db_ids.split(",") if x.strip().isdigit()]
        backend.remove_records_from_collection(ids, col_id)
        return {"ok": True}
