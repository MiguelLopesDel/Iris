"""A concept whose reference pictures were added under a model of another width."""

from __future__ import annotations

import numpy as np
import pytest

from core.catalog.indexer_db import init_db
from core.features import concepts
from core.search.search_engine import IrisEngine
from core.search.search_types import SearchOptions
from tests.catalog import insert_media

MODEL = "google/siglip2-so400m-patch14-384"
WIDTH = 1152


def _vector(axis: int, width: int = WIDTH) -> bytes:
    vector = np.zeros(width, dtype=np.float32)
    vector[axis] = 1
    return vector.tobytes()


@pytest.fixture
def library(tmp_path):
    db = tmp_path / "iris.db"
    conn = init_db(db)
    with conn:
        for number, axis in enumerate((0, 0, 5), start=1):
            insert_media(
                conn,
                "INSERT INTO media (id, arquivo, caminho, embedding, desc_embedding, embedding_dim, model_name)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (number, f"IMG_{number}.jpg", f"IMG_{number}.jpg", _vector(axis), _vector(axis), WIDTH, MODEL),
            )
    concept = concepts.create_concept(conn, "Conceito Teste")
    concepts.add_reference(conn, concept, _vector(0, 768), None)
    yield db, conn, concept
    conn.close()


def _engine(db) -> IrisEngine:
    return IrisEngine(db, model_name=MODEL, load_model=False)


def test_its_confirmed_photos_stand_for_it(library) -> None:
    db, conn, concept = library
    concepts.set_media_confirmed(conn, concept, [1])
    engine = _engine(db)

    assert [index for index, _ in engine.find_concept_matches(concept)] == [1]
    found = engine.search_text("conceito teste", SearchOptions(top_k=3, threshold=0.5))
    assert {result.arquivo for result in found} == {"IMG_1.jpg", "IMG_2.jpg"}


def test_without_any_it_suggests_nothing_instead_of_failing(library) -> None:
    db, _conn, concept = library
    assert _engine(db).find_concept_matches(concept) == []


def test_a_reference_added_after_the_change_is_used(library) -> None:
    db, conn, concept = library
    concepts.add_reference(conn, concept, _vector(5), None)
    assert [index for index, _ in _engine(db).find_concept_matches(concept)] == [2]
