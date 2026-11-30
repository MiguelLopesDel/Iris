"""HTTP adapter for albums (collections): listing, members, cover."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from core.api_models import (
    CollectionMembersAddedOut,
    CollectionMembersOut,
    CollectionsOut,
    DbIdsOut,
    OkOut,
)
from core.perf import trace

router = APIRouter(tags=["collections"])


@dataclass(frozen=True)
class CollectionRouteOperations:
    """What the album endpoints need from the running server."""

    get_backend: Callable[[], Any]
    record_for_db_id: Callable[[int], Any]
    record_to_json: Callable[[Any], dict[str, Any]]
    thumbnail_url: Callable[[Any], str]


def _ops(request: Request) -> CollectionRouteOperations:
    return request.app.state.collection_route_operations


_OPS = Depends(_ops)


@router.get("/api/collections", response_model=CollectionsOut)
async def list_collections(ops: CollectionRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.collections.list"):
        collections = backend.list_collections()
        for collection in collections:
            record = ops.record_for_db_id(collection.pop("cover_db_id", None) or 0)
            collection["cover_url"] = ops.thumbnail_url(record) if record is not None else ""
        return {"collections": collections}


@router.post("/api/collections", response_model=OkOut)
async def create_collection(name: str = Form(...), ops: CollectionRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.collections.create"):
        collection_id = backend.create_collection(name)
        if not isinstance(collection_id, int):
            collection_id = None
        return {"ok": True, "collection_id": collection_id}


@router.post("/api/collections/{col_id}/rename", response_model=OkOut)
async def rename_collection(col_id: int, name: str = Form(...), ops: CollectionRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.collections.rename"):
        backend.rename_collection(col_id, name)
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
        backend.delete_collection(col_id)
        return {"ok": True}


@router.get("/api/collections/{col_id}/members", response_model=CollectionMembersOut)
async def get_collection_members(col_id: int, ops: CollectionRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.collections.members"):
        db_ids = backend.get_collection_members(col_id)

        def _build() -> list[dict[str, Any]]:
            records_by_id = {
                record.db_id: record
                for record in backend.get_all_records()
                if record.db_id is not None
            }
            return [
                ops.record_to_json(records_by_id[db_id]) for db_id in db_ids if db_id in records_by_id
            ]

        records = await run_in_threadpool(_build)
        return {"db_ids": db_ids, "records": records}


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


@router.get("/api/collections/filter", response_model=DbIdsOut)
async def get_collection_filter(ids: str = Query(""), ops: CollectionRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.collections.filter"):
        if not ids.strip():
            return {"db_ids": []}
        parsed = frozenset(int(x) for x in ids.split(",") if x.strip().isdigit())
        return {"db_ids": sorted(backend.get_collection_db_ids(parsed))}
