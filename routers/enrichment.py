"""HTTP adapter for web enrichment: reverse-image lookups and the suggestions they produce."""

from __future__ import annotations

import contextvars
import logging
import os
import sqlite3
import threading
from collections.abc import Callable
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

from core.catalog.api_models import (
    EnrichmentJobStartedOut,
    EnrichmentSuggestionsOut,
    OkOut,
)
from core.features.web_enrichment import (
    EnrichmentSuggestion,
    WebEnrichmentService,
    apply_suggestion,
    count_cached_ids,
    create_job,
    find_existing_suggestion,
    gather_vocabulary,
    get_job,
    insert_suggestion,
    list_suggestions,
    load_existing_sources,
    reject_suggestion,
    update_job,
)

router = APIRouter(tags=["enrichment"])
logger = logging.getLogger("iris")


@dataclass(frozen=True)
class EnrichmentRouteOperations:
    """What the web enrichment endpoints need from the running server."""

    backend_connection: Callable[..., sqlite3.Connection]
    multiuser_enabled: Callable[[], bool]
    record_for_db_id: Callable[[int], Any]
    refresh_backend_metadata: Callable[[], None]


def _ops(request: Request) -> EnrichmentRouteOperations:
    return request.app.state.enrichment_route_operations


_OPS = Depends(_ops)


def _create_web_enrichment_service(
    backend_overrides: dict[str, str] | None = None,
) -> WebEnrichmentService:
    return WebEnrichmentService(backend_overrides=backend_overrides)


def _run_web_enrichment_job(
    ops: EnrichmentRouteOperations,
    job_id: str,
    db_ids: list[int],
    force: bool = False,
    backend_overrides: dict[str, str] | None = None,
    research: bool = False,
) -> None:
    conn = ops.backend_connection()
    try:
        service = _create_web_enrichment_service(backend_overrides)
        # Existing tags/categories, so the AI reuses them instead of inventing new ones.
        vocabulary = gather_vocabulary(conn)
        update_job(conn, job_id, status="running", message="Iniciando busca web")
        done = 0
        for db_id in db_ids:
            record = ops.record_for_db_id(db_id)
            label = record.arquivo if record else f"DB {db_id}"
            if not force and find_existing_suggestion(conn, db_id) is not None:
                done += 1
                update_job(conn, job_id, done=done, message=f"{label}: reaproveitado (cache)")
                continue
            # Reuse the previous Lens sources (just re-run the AI) unless the user
            # explicitly asked for a fresh search. Avoids re-opening the browser.
            cached_sources = [] if research else load_existing_sources(conn, db_id)
            try:
                if cached_sources:
                    update_job(conn, job_id, done=done, message=f"Re-enviando {label} para a IA")
                    suggestion = service.redistill(cached_sources, vocabulary)
                else:
                    update_job(conn, job_id, done=done, message=f"Pesquisando {label}")
                    if record is None or not record.resolved_path:
                        raise RuntimeError("Registro sem arquivo resolvido")
                    path = Path(record.resolved_path)
                    if not path.exists() or not path.is_file():
                        raise RuntimeError("Arquivo não encontrado")
                    suggestion = service.enrich_path(path, vocabulary)
            except Exception as exc:
                suggestion = EnrichmentSuggestion(
                    provider="web_enrichment",
                    summary="Falha ao enriquecer esta imagem.",
                    confidence=0,
                    error_message=str(exc),
                )
            insert_suggestion(conn, job_id, db_id, suggestion)
            done += 1
            update_job(conn, job_id, done=done, message=f"{done}/{len(db_ids)} concluído")
        update_job(conn, job_id, status="completed", done=done, message="Enriquecimento concluído")
    except Exception as exc:
        update_job(
            conn,
            job_id,
            status="failed",
            message="Falha no enriquecimento",
            error_message=str(exc),
        )


@router.post("/api/enrichment/jobs", response_model=EnrichmentJobStartedOut)
async def create_enrichment_job(
    db_ids: str = Form(...),
    force: str = Form(""),
    llm_backend: str = Form(""),
    llm_model: str = Form(""),
    webchat_target: str = Form(""),
    webchat_temporary: str = Form(""),
    research: str = Form(""),
    ops: EnrichmentRouteOperations = _OPS,
):
    conn = ops.backend_connection()
    ids = [int(x) for x in db_ids.split(",") if x.strip().isdigit()]
    if not ids:
        raise HTTPException(400, "Selecione pelo menos uma imagem")
    # Backend overrides from the UI selector (API keys stay in env for safety).
    overrides = {
        k: v
        for k, v in {
            "backend": llm_backend.strip(),
            "model": llm_model.strip(),
            "target": webchat_target.strip(),
            "temporary": webchat_temporary.strip(),
        }.items()
        if v
    }
    effective_llm_backend = llm_backend.strip() or os.environ.get("IRIS_LLM_BACKEND", "")
    if ops.multiuser_enabled() and effective_llm_backend.lower() in {"webchat", "web", "browser"}:
        raise HTTPException(403, "Web-chat é desativado em bibliotecas privadas")
    force_flag = force.strip().lower() in {"1", "true", "yes", "on"}
    research_flag = research.strip().lower() in {"1", "true", "yes", "on"}
    service = _create_web_enrichment_service(overrides)
    # The Lens provider config is only required when a fresh search will run; a
    # pure re-distill of already-found sources needs no provider config.
    needs_search = research_flag or any(not load_existing_sources(conn, i) for i in ids)
    if needs_search:
        missing = service.missing_config()
        if missing:
            raise HTTPException(400, "Configuração ausente: " + ", ".join(missing))
    cached = 0 if force_flag else count_cached_ids(conn, ids)
    job_id = create_job(conn, ids)
    context = contextvars.copy_context()
    thread = threading.Thread(
        target=context.run,
        args=(_run_web_enrichment_job, ops, job_id, ids, force_flag, overrides, research_flag),
        daemon=True,
    )
    thread.start()
    return {
        "job_id": job_id,
        "total": len(ids),
        "cached": cached,
        "force": force_flag,
        "research": research_flag,
    }


@router.get("/api/enrichment/jobs/{job_id}", response_model=dict[str, Any])
async def get_enrichment_job(job_id: str, ops: EnrichmentRouteOperations = _OPS):
    job = get_job(ops.backend_connection(), job_id)
    if not job:
        raise HTTPException(404, "Job não encontrado")
    return job


@router.get("/api/enrichment/suggestions", response_model=EnrichmentSuggestionsOut)
async def get_enrichment_suggestions(status: str = Query("pending"), ops: EnrichmentRouteOperations = _OPS):
    return {"suggestions": list_suggestions(ops.backend_connection(), status=status)}


@router.post("/api/enrichment/suggestions/{suggestion_id}/apply", response_model=dict[str, Any])
async def apply_enrichment_suggestion(
    suggestion_id: int,
    fields: str = Form(""),
    ops: EnrichmentRouteOperations = _OPS,
):
    selected = [field.strip() for field in fields.split(",") if field.strip()]
    try:
        result = apply_suggestion(ops.backend_connection(), suggestion_id, selected)
        ops.refresh_backend_metadata()
        return result
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/enrichment/suggestions/{suggestion_id}/reject", response_model=OkOut)
async def reject_enrichment_suggestion(suggestion_id: int, ops: EnrichmentRouteOperations = _OPS):
    reject_suggestion(ops.backend_connection(), suggestion_id)
    return {"ok": True}
