"""HTTP adapter for concepts: named ideas taught by reference images."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

import numpy as np
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from core.api_models import (
    ConceptAssociationsOut,
    ConceptCreatedOut,
    ConceptMatchesOut,
    ConceptReferencesOut,
    ConceptsOut,
    ConceptWithReferencesOut,
    DbIdsOut,
    OkOut,
)
from core.perf import trace

router = APIRouter(tags=["concepts"])


@dataclass(frozen=True)
class ConceptRouteOperations:
    """What the concept endpoints need from the running server."""

    get_backend: Callable[[], Any]
    record_for_db_id: Callable[[int], Any]
    record_to_json: Callable[[Any], dict[str, Any]]
    open_uploaded_image: Callable[[UploadFile], Any]
    max_search_top_k: int


def _ops(request: Request) -> ConceptRouteOperations:
    return request.app.state.concept_route_operations


_OPS = Depends(_ops)


def _concept_reference_to_json(reference: dict[str, Any]) -> dict[str, Any]:
    thumbnail = reference.get("thumbnail")
    return {
        "id": reference.get("id"),
        "label": reference.get("label", ""),
        "added_at": reference.get("added_at"),
        "thumbnail": base64.b64encode(thumbnail).decode("ascii") if thumbnail else "",
    }


def _store_concept_reference(
    ops: ConceptRouteOperations,
    backend: Any,
    concept_id: int,
    upload: UploadFile,
) -> None:
    from core.concepts import make_thumbnail

    image = ops.open_uploaded_image(upload)
    thumbnail = make_thumbnail(image)
    embedding = np.asarray(backend.encode_image(image), dtype=np.float32).reshape(-1).tobytes()
    backend.add_reference(concept_id, embedding, thumbnail, upload.filename or "")


@router.get("/api/concepts", response_model=ConceptsOut)
async def list_concepts(ops: ConceptRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.concepts.list"):
        if not backend.has_concept_tables():
            return {"concepts": []}
        return {"concepts": backend.list_concepts()}


@router.get("/api/concepts/filter", response_model=DbIdsOut)
async def get_concept_filter(ids: str = Query(""), ops: ConceptRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.concepts.filter"):
        if not ids.strip() or not backend.has_concept_tables():
            return {"db_ids": []}
        parsed = frozenset(int(x) for x in ids.split(",") if x.strip().isdigit())
        return {"db_ids": sorted(backend.get_concept_db_ids(parsed))}


@router.get("/api/concepts/{concept_id}/matches", response_model=ConceptMatchesOut)
async def find_concept_matches(
    concept_id: int,
    top_k: int = Query(80),
    min_score: float = Query(0.65),
    ops: ConceptRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace("api.concepts.matches"):
        matches = backend.find_concept_matches(
            concept_id,
            max(1, min(top_k, ops.max_search_top_k)),
            max(-1.0, min(min_score, 1.0)),
        )
        records = []
        for idx, score in matches:
            r = backend.get_record(idx)
            if r:
                d = ops.record_to_json(r)
                d["score"] = round(score, 4)
                records.append(d)
        return {"matches": records}


@router.get("/api/concepts/{concept_id}/references", response_model=ConceptReferencesOut)
async def get_concept_references(concept_id: int, ops: ConceptRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.concepts.references"):
        return {
            "references": [
                _concept_reference_to_json(reference)
                for reference in backend.get_references(concept_id)
            ]
        }


@router.get("/api/concepts/{concept_id}/associations", response_model=ConceptAssociationsOut)
async def get_concept_associations(
    concept_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(30, ge=1, le=100),
    ops: ConceptRouteOperations = _OPS,
):
    backend = ops.get_backend()
    confirmed_ids = sorted(backend.get_confirmed_meme_ids(concept_id))
    total = len(confirmed_ids)
    start = (page - 1) * per_page
    page_ids = confirmed_ids[start : start + per_page]
    records = [
        ops.record_to_json(record)
        for db_id in page_ids
        if (record := ops.record_for_db_id(db_id)) is not None
    ]
    return {
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": max(1, (total + per_page - 1) // per_page),
        "records": records,
    }


@router.post("/api/concepts", response_model=ConceptCreatedOut)
async def create_concept(
    name: str = Form(...),
    category: str = Form("outro"),
    description: str = Form(""),
    search_terms: str = Form(""),
    auto_threshold: float = Form(0.65),
    ops: ConceptRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace("api.concepts.create"):
        cid = backend.create_concept(
            name=name,
            category=category,
            description=description,
            search_terms=search_terms,
            auto_threshold=auto_threshold,
        )
        return {"id": cid}


@router.post("/api/concepts/with-references", response_model=ConceptWithReferencesOut)
async def create_concept_with_references(
    files: Annotated[list[UploadFile], File()],
    name: str = Form(...),
    category: str = Form("outro"),
    description: str = Form(""),
    search_terms: str = Form(""),
    auto_threshold: float = Form(0.65),
    ops: ConceptRouteOperations = _OPS,
):
    if not files:
        raise HTTPException(400, "Adicione pelo menos uma imagem de referência")
    backend = ops.get_backend()
    concept_id = backend.create_concept(
        name=name,
        category=category,
        description=description,
        search_terms=search_terms,
        auto_threshold=auto_threshold,
    )
    try:
        for upload in files:
            await run_in_threadpool(_store_concept_reference, ops, backend, concept_id, upload)
    except Exception:
        backend.delete_concept(concept_id)
        raise
    return {"id": concept_id, "references": len(files)}


@router.post("/api/concepts/{concept_id}/update", response_model=OkOut)
async def update_concept(
    concept_id: int,
    name: str | None = Form(None),
    category: str | None = Form(None),
    description: str | None = Form(None),
    search_terms: str | None = Form(None),
    auto_threshold: float | None = Form(None),
    ops: ConceptRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace("api.concepts.update"):
        kwargs = {}
        if name is not None:
            kwargs["name"] = name
        if category is not None:
            kwargs["category"] = category
        if description is not None:
            kwargs["description"] = description
        if search_terms is not None:
            kwargs["search_terms"] = search_terms
        if auto_threshold is not None:
            kwargs["auto_threshold"] = auto_threshold
        backend.update_concept(concept_id, **kwargs)
        return {"ok": True}


@router.post("/api/concepts/{concept_id}/delete", response_model=OkOut)
async def delete_concept(concept_id: int, ops: ConceptRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.concepts.delete"):
        backend.delete_concept(concept_id)
        return {"ok": True}


@router.post("/api/concepts/{concept_id}/references", response_model=OkOut)
async def add_concept_reference(
    concept_id: int,
    file: Annotated[UploadFile, File()],
    ops: ConceptRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace("api.concepts.add_reference"):
        await run_in_threadpool(_store_concept_reference, ops, backend, concept_id, file)
        return {"ok": True}


@router.post("/api/concepts/{concept_id}/references/batch", response_model=OkOut)
async def add_concept_references(
    concept_id: int,
    files: Annotated[list[UploadFile], File()],
    ops: ConceptRouteOperations = _OPS,
):
    backend = ops.get_backend()
    added = 0
    for file in files:
        await run_in_threadpool(_store_concept_reference, ops, backend, concept_id, file)
        added += 1
    return {"ok": True, "added": added}


@router.post("/api/concepts/{concept_id}/references/{ref_id}/delete", response_model=OkOut)
async def delete_concept_reference(concept_id: int, ref_id: int, ops: ConceptRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.concepts.delete_reference"):
        backend.delete_reference(ref_id)
        return {"ok": True}


@router.post("/api/concepts/{concept_id}/confirm", response_model=OkOut)
async def confirm_concept_media(concept_id: int, db_ids: str = Form(...), ops: ConceptRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.concepts.confirm"):
        ids = [int(x) for x in db_ids.split(",") if x.strip().isdigit()]
        backend.set_media_confirmed(concept_id, ids)
        return {"ok": True}


@router.post("/api/concepts/{concept_id}/reject", response_model=OkOut)
async def reject_concept_media(concept_id: int, db_ids: str = Form(...), ops: ConceptRouteOperations = _OPS):
    backend = ops.get_backend()
    with trace("api.concepts.reject"):
        ids = [int(x) for x in db_ids.split(",") if x.strip().isdigit()]
        backend.set_media_rejected(concept_id, ids)
        return {"ok": True}
