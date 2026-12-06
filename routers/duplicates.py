"""HTTP adapter for the duplicate groups of the library."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    Query,
    Request,
)
from starlette.concurrency import run_in_threadpool

from core.api_models import (
    DuplicatesOut,
)
from core.perf import trace
from core.search_backend import SearchBackend

router = APIRouter(tags=["duplicates"])
logger = logging.getLogger("iris")


@dataclass(frozen=True)
class DuplicatesRouteOperations:
    """What the duplicate endpoints need from the running server."""

    get_backend: Callable[[], Any]
    thumbnail_url_from_path: Callable[..., str]


def _ops(request: Request) -> DuplicatesRouteOperations:
    return request.app.state.duplicates_route_operations


_OPS = Depends(_ops)


def _similar_pairs(backend: SearchBackend, threshold: float, max_neighbors: int):
    """Embedding-close pairs, or nothing when there is no local engine."""
    engine = getattr(backend, "engine", None)
    if engine is None:
        return []
    from core.duplicates import find_similar_pairs

    return find_similar_pairs(engine, threshold=threshold, max_neighbors=max_neighbors)


@router.get("/api/duplicates", response_model=DuplicatesOut)
async def get_duplicates(
    threshold: float = Query(0.985, ge=0.0, le=1.0),
    max_neighbors: int = Query(12, ge=2, le=50),
    min_group_size: int = Query(2, ge=2, le=500),
    ops: DuplicatesRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace("api.duplicates"):
        # Off the event loop: grouping reads the library's fingerprints, and
        # every other request waited for it.
        groups = await run_in_threadpool(backend.find_duplicate_groups, threshold, max_neighbors)
        groups = [group for group in groups if len(group.items) >= min_group_size]
        similar = await run_in_threadpool(_similar_pairs, backend, threshold, max_neighbors)
        return {
            "threshold": threshold,
            "max_neighbors": max_neighbors,
            "min_group_size": min_group_size,
            "total_groups": len(groups),
            "total_similar_pairs": len(similar),
            "similar_pairs": [
                {
                    "left_index": pair.left_index,
                    "right_index": pair.right_index,
                    "left_arquivo": pair.left_arquivo,
                    "right_arquivo": pair.right_arquivo,
                    "score": pair.score,
                }
                for pair in similar
            ],
            "groups": [
                {
                    "group_id": g.group_id,
                    "kind": g.kind,
                    "score": g.score,
                    "items": [
                        {
                            "index": it.index,
                            "arquivo": it.arquivo,
                            "resolved_path": it.resolved_path,
                            "score_to_anchor": it.score_to_anchor,
                            "thumbnail_url": ops.thumbnail_url_from_path(it.resolved_path),
                            "file_mtime": (
                                os.path.getmtime(it.resolved_path)
                                if it.resolved_path and os.path.exists(it.resolved_path)
                                else 0
                            ),
                        }
                        for it in g.items
                    ],
                }
                for g in groups
            ],
        }
