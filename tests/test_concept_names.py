"""A concept name is taken once, and a refused one leaves no write lock behind."""

from __future__ import annotations

import sqlite3

import pytest

from core.catalog.indexer_db import init_db
from core.features.concepts import ConceptNameTaken, create_concept, update_concept


def test_a_taken_name_is_refused_and_other_writers_go_on(tmp_path) -> None:
    db = tmp_path / "catalog.db"
    lasting = init_db(db)
    other = sqlite3.connect(db, timeout=0)
    try:
        create_concept(lasting, "Beach")
        second = create_concept(lasting, "Forest")

        with pytest.raises(ConceptNameTaken):
            create_concept(lasting, " Beach ")
        create_concept(other, "Lake")
        with pytest.raises(ConceptNameTaken):
            update_concept(lasting, second, name="Beach")
        create_concept(other, "River")
        # Its own name again is no conflict.
        update_concept(lasting, second, name="Forest", description="Trees")
        assert [row[0] for row in other.execute("SELECT name FROM concepts ORDER BY name")] == [
            "Beach", "Forest", "Lake", "River",
        ]
    finally:
        lasting.close()
        other.close()


def test_the_api_answers_a_conflict() -> None:
    import asyncio
    import json

    import server

    handler = server.app.exception_handlers[ConceptNameTaken]
    answer = asyncio.run(handler(None, ConceptNameTaken("Beach")))
    assert answer.status_code == 409
    assert "Beach" in json.loads(answer.body)["detail"]
