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

from core.catalog.api_models import (
    DuplicatesOut,
)
from core.instance.perf import trace
from core.search.search_backend import SearchBackend

router = APIRouter(tags=["duplicates"])
logger = logging.getLogger("iris")


@dataclass(frozen=True)
class DuplicatesRouteOperations:
    """What the duplicate endpoints need from the running server."""

    get_backend: Callable[[], Any]
    thumbnail_url_from_path: Callable[..., str]
    thumbnail_url_for_item: Callable[[int, str, str], str] | None = None


def _ops(request: Request) -> DuplicatesRouteOperations:
    return request.app.state.duplicates_route_operations


_OPS = Depends(_ops)


def _similar_pairs(backend: SearchBackend, threshold: float, max_neighbors: int):
    """Embedding-close pairs, or nothing when there is no local engine."""
    engine = getattr(backend, "engine", None)
    if engine is None:
        return []
    from core.features.duplicates import find_similar_pairs

    return find_similar_pairs(engine, threshold=threshold, max_neighbors=max_neighbors)


@router.get("/api/duplicates", response_model=DuplicatesOut)
async def get_duplicates(
    threshold: float = Query(0.985, ge=0.0, le=1.0),
    max_neighbors: int = Query(12, ge=2, le=50),
    min_group_size: int = Query(2, ge=2, le=500),
    ops: DuplicatesRouteOperations = _OPS,
):
    backend = ops.get_backend()

    def _build() -> dict[str, Any]:
        with trace("api.duplicates"):
            # Off the event loop: grouping, similarity, thumbnail keys and
            # mtime lookups must never stall concurrent requests.
            groups = backend.find_duplicate_groups(threshold, max_neighbors)
            groups = [group for group in groups if len(group.items) >= min_group_size]
            similar = _similar_pairs(backend, threshold, max_neighbors)
            records = backend.get_all_records()
            columns = getattr(records, "columns", None)
            mtimes = getattr(columns, "file_mtime", None) if columns is not None else None

            ids = getattr(columns, "db_id", None) if columns is not None else None

            def _still_there(item: Any) -> bool:
                """Whether the item's position is still its own.

                The groups were worked out on an earlier state of the
                catalogue; when another photo left meanwhile, the position now
                belongs to a different one.
                """
                index = item.index
                if not 0 <= index < len(records):
                    return False
                held = ids[index] if ids is not None else getattr(records[index], "db_id", None)
                return int(held or 0) == int(item.db_id or 0)

            def _item_mtime(item: Any) -> float:
                index, path = item.index, item.resolved_path
                if mtimes is not None and _still_there(item):
                    value = mtimes[index]
                    if value == value:  # not NaN
                        return float(value)
                if path:
                    try:
                        return os.path.getmtime(path)
                    except OSError:
                        return 0
                return 0

            def _thumb_url(item: Any) -> str:
                if ops.thumbnail_url_for_item is not None and _still_there(item):
                    return ops.thumbnail_url_for_item(item.index, item.resolved_path, item.arquivo)
                return ops.thumbnail_url_from_path(item.resolved_path)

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
                                "db_id": it.db_id,
                                "arquivo": it.arquivo,
                                "resolved_path": it.resolved_path,
                                "score_to_anchor": it.score_to_anchor,
                                "thumbnail_url": _thumb_url(it),
                                "file_mtime": _item_mtime(it),
                            }
                            for it in g.items
                        ],
                    }
                    for g in groups
                ],
            }

    return await run_in_threadpool(_build)
