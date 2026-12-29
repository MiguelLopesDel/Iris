"""HTTP adapter for people: faces grouped into persons, and the fixes to it."""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from core.catalog.api_models import LIGHT_HELP, OkOut, PersonMediaOut, PersonsOut, RecordFacesOut
from core.imaging.http_cache import PER_ACCOUNT, cached_bytes_response
from core.instance.perf import trace

router = APIRouter(tags=["persons"])


@dataclass(frozen=True)
class PersonRouteOperations:
    """What the person endpoints need from the running server."""

    get_backend: Callable[[], Any]
    # A face's thumbnail JPEG, or None (server: core.features.face_thumbnails).
    face_thumbnail: Callable[[int], bytes | None]
    thumbnail_url: Callable[[Any], str]
    # light=True: the grid's fields only, no text read (server._record_to_json).
    results_to_json: Callable[..., Awaitable[list[dict[str, Any]]]]
    import_db: Callable[[], AbstractContextManager[sqlite3.Connection]]


def _ops(request: Request) -> PersonRouteOperations:
    return request.app.state.person_route_operations


_OPS = Depends(_ops)


_NO_FACES = "Reconhecimento facial indisponível neste catálogo."


def _face_backend(ops: PersonRouteOperations) -> Any:
    """The backend, or 409 when this catalogue has no face tables."""
    backend = ops.get_backend()
    if not backend.has_face_tables():
        raise HTTPException(409, _NO_FACES)
    return backend


@router.get("/api/persons", response_model=PersonsOut)
async def list_persons(
    include_single: bool = False,
    named_only: bool = False,
    ops: PersonRouteOperations = _OPS,
):
    backend = ops.get_backend()

    def _build() -> dict[str, Any]:
        with trace("api.persons.list"):
            enabled = _faces_enabled(ops, backend)
            if not backend.has_face_tables():
                return {"persons": [], "faces_enabled": enabled}
            if named_only:
                named = backend.list_persons(include_single=True, named_only=True)
                return {"persons": _with_covers(ops, backend, named), "faces_enabled": enabled}
            everyone = backend.list_persons(include_single=True)
            if include_single:
                return {"persons": _with_covers(ops, backend, everyone), "faces_enabled": enabled}
            shown = [
                p for p in everyone
                if (p.get("media_count") or 0) >= 2 or (p.get("name") or "").strip()
            ]
            return {
                "persons": _with_covers(ops, backend, shown),
                "hidden_single": len(everyone) - len(shown),
                "faces_enabled": enabled,
            }

    return await run_in_threadpool(_build)


def _with_covers(ops: PersonRouteOperations, backend, persons: list[dict]) -> list[dict]:
    """A person marked only by hand has no face to show: use one of their media."""
    need_cover: list[tuple[dict, int | None]] = []
    indices: list[int] = []
    for person in persons:
        media_id = person.get("cover_media_id")
        if person.get("cover_face_id") is None and media_id is not None:
            index = backend.index_of_db_id(media_id)
            need_cover.append((person, index))
            if index is not None:
                indices.append(index)
    if indices and hasattr(backend, "prefetch_records"):
        backend.prefetch_records(indices, text=False)
    for person, index in need_cover:
        record = backend.get_record(index) if index is not None else None
        person["cover_thumbnail_url"] = ops.thumbnail_url(record) if record else ""
    return persons


def _faces_enabled(ops: PersonRouteOperations, backend: Any = None) -> bool:
    from core.features.faces import faces_allowed

    try:
        engine = getattr(backend, "engine", None)
        db = getattr(engine, "db", None)
        if db is not None and hasattr(db, "get_connection"):
            return faces_allowed(db.get_connection())
        with ops.import_db() as conn:
            return faces_allowed(conn)
    except sqlite3.Error:
        return True


@router.get("/api/persons/{person_id}/media", response_model=PersonMediaOut)
async def person_media(
    person_id: int,
    limit: int = Query(500, ge=1, le=5000, description="How many items to return at most, closest first"),
    light: bool = Query(False, description=LIGHT_HELP),
    ops: PersonRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace("api.persons.media"):
        results = await run_in_threadpool(backend.get_person_media, person_id, limit, light=light)
        try:
            name = await run_in_threadpool(backend.person_name, person_id)
        except Exception:
            name = None
        return {
            "person_id": person_id,
            "person_name": name or "",
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
        }


@router.post("/api/persons/{person_id}/rename", response_model=OkOut)
def rename_person(person_id: int, name: str = Form(""), ops: PersonRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.persons.rename"):
        backend.rename_person(person_id, name)
        return {"ok": True}


@router.post("/api/persons/merge", response_model=OkOut)
def merge_persons(source_id: int = Form(...), target_id: int = Form(...), ops: PersonRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.persons.merge"):
        try:
            backend.merge_persons(source_id, target_id)
        except ValueError as exc:
            raise HTTPException(404, "Pessoa não encontrada. Atualize a página e tente de novo.") from exc
        return {"ok": True}


@router.post("/api/persons/{person_id}/delete", response_model=OkOut)
def delete_person(person_id: int, ops: PersonRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.persons.delete"):
        backend.delete_person(person_id)
        return {"ok": True}


@router.post("/api/persons", response_model=OkOut)
def create_person(name: str = Form(""), ops: PersonRouteOperations = _OPS):
    backend = _face_backend(ops)
    with trace("api.persons.create"):
        person_id = backend.create_person(name)
        return {"ok": True, "person_id": person_id}


@router.post("/api/faces/{face_id}/person", response_model=OkOut)
def assign_face_person(
    face_id: int,
    person_id: int | None = Form(None),
    name: str = Form(""),
    ops: PersonRouteOperations = _OPS,
):
    """Assign a face to a person. ``name`` creates the person first; neither → unassign."""
    backend = _face_backend(ops)
    with trace("api.faces.assign"):
        try:
            if name.strip():
                person_id = backend.create_person(name)
            backend.set_face_person(face_id, person_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"ok": True, "person_id": person_id}


class PersonMediaIn(BaseModel):
    media_ids: list[int]


@router.post("/api/faces/{face_id}/reject", response_model=OkOut)
def reject_face(face_id: int, ops: PersonRouteOperations = _OPS):
    """"Not this person": the face leaves its person, and grouping never puts it back there."""
    backend = _face_backend(ops)
    with trace("api.faces.reject"):
        try:
            backend.set_face_person(face_id, None)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"ok": True}


@router.post("/api/persons/{person_id}/media/add", response_model=OkOut)
async def add_person_media(person_id: int, payload: PersonMediaIn, ops: PersonRouteOperations = _OPS):
    """Mark a person on media by hand, also where no face of theirs was detected."""
    backend = _face_backend(ops)
    with trace("api.persons.media.add"):
        try:
            added = await run_in_threadpool(backend.add_person_media, person_id, payload.media_ids)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"ok": True, "count": added}


@router.post("/api/persons/{person_id}/media/remove", response_model=OkOut)
async def remove_person_media(person_id: int, payload: PersonMediaIn, ops: PersonRouteOperations = _OPS):
    """"Not this person" for whole media: their faces leave the person for good, marks go."""
    backend = _face_backend(ops)
    with trace("api.persons.media.remove"):
        removed = await run_in_threadpool(backend.remove_person_media, person_id, payload.media_ids)
        return {"ok": True, "count": removed}


@router.post("/api/persons/cluster", response_model=OkOut)
async def cluster_persons(recluster: bool = Form(False), ops: PersonRouteOperations = _OPS):
    backend = _face_backend(ops)
    with trace("api.persons.cluster"):
        stats = await run_in_threadpool(backend.cluster_faces, recluster)
        return {"ok": True, **stats}


@router.get("/api/records/{idx}/faces", response_model=RecordFacesOut)
def record_faces(
    idx: int, db_id: int | None = Query(None, ge=1), ops: PersonRouteOperations = _OPS
):
    backend = ops.get_backend()
    with trace("api.records.faces"):
        if db_id is None:
            record = backend.get_record(idx)
            db_id = record.db_id if record is not None else None
        if not db_id or not backend.has_face_tables():
            return {"faces": []}
        return {"faces": backend.get_media_faces(db_id)}


@router.get("/api/faces/{face_id}/thumb")
def face_thumb(request: Request, face_id: int, ops: PersonRouteOperations = _OPS):
    with trace("api.faces.thumb"):
        blob = ops.face_thumbnail(face_id)
        if not blob:
            raise HTTPException(404, "Rosto não encontrado.")
        return cached_bytes_response(
            request, blob, media_type="image/jpeg", cache_control=PER_ACCOUNT
        )
