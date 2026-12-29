"""The duplicates list names each item by its lasting id, not only its position."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers.duplicates import DuplicatesRouteOperations, router

IDS = [7, 9]


class _Records(list):
    pass


@pytest.mark.parametrize("columnar", [True, False])
def test_each_duplicate_carries_its_database_id(columnar: bool) -> None:
    items = [
        SimpleNamespace(index=i, arquivo=f"IMG_{i}.jpg", resolved_path="", score_to_anchor=1.0, db_id=IDS[i])
        for i in range(2)
    ]
    records = _Records(SimpleNamespace(db_id=db_id) for db_id in IDS)
    if columnar:
        records.columns = SimpleNamespace(db_id=IDS)
    backend = SimpleNamespace(
        find_duplicate_groups=lambda *_: [
            SimpleNamespace(group_id=1, kind="exact", score=1.0, items=items)
        ],
        get_all_records=lambda: records,
    )
    app = FastAPI()
    app.include_router(router)
    app.state.duplicates_route_operations = DuplicatesRouteOperations(
        get_backend=lambda: backend, thumbnail_url_from_path=lambda path: ""
    )

    [group] = TestClient(app).get("/api/duplicates").json()["groups"]
    assert [item["db_id"] for item in group["items"]] == IDS


def test_a_photo_leaving_while_groups_are_worked_out_does_not_rename_the_items() -> None:
    """The positions of the groups then belong to other photos; the ids do not."""
    items = [
        SimpleNamespace(index=i, arquivo=f"IMG_{db_id}.jpg", resolved_path="", score_to_anchor=1.0, db_id=db_id)
        for i, db_id in enumerate(IDS)
    ]
    now = _Records(SimpleNamespace(db_id=db_id) for db_id in (9, 12, 15))
    now.columns = SimpleNamespace(db_id=[9, 12, 15], file_mtime=[90.0, 120.0, 150.0])
    backend = SimpleNamespace(
        find_duplicate_groups=lambda *_: [
            SimpleNamespace(group_id=1, kind="exact", score=1.0, items=items)
        ],
        get_all_records=lambda: now,
    )
    app = FastAPI()
    app.include_router(router)
    app.state.duplicates_route_operations = DuplicatesRouteOperations(
        get_backend=lambda: backend,
        thumbnail_url_from_path=lambda path: "of-the-file",
        thumbnail_url_for_item=lambda index, path, name: f"of-position-{index}",
    )

    [group] = TestClient(app).get("/api/duplicates").json()["groups"]
    assert [item["db_id"] for item in group["items"]] == IDS
    assert {item["thumbnail_url"] for item in group["items"]} == {"of-the-file"}
    assert not {item["file_mtime"] for item in group["items"]} & {90.0, 120.0}
