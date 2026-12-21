"""The Scene search ranks by the image alone, and reads nothing else.

With the whole balance on the image and no word weight or bonus, an item's
score is its image score. Scanning the description vectors and reading each
candidate's words could not move the ranking, but on a large library they were
most of the search's time.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from core.catalog.indexer_db import init_db
from core.search.search_engine import IrisEngine, SearchOptions
from tests.catalog import insert_media

DIM = 8
SCENE = {"balance": 1.0, "lexical_weight": 0.0, "text_bonus": 0.0}


@pytest.fixture
def engine(tmp_path: Path) -> IrisEngine:
    db_path = tmp_path / "media.db"
    conn = init_db(db_path)
    rng = np.random.default_rng(5)

    def unit() -> bytes:
        vector = rng.normal(0, 1, DIM).astype(np.float32)
        return (vector / np.linalg.norm(vector)).tobytes()

    for i in range(200):
        # Some items have only a description vector, some only an image one.
        image = unit() if i % 7 else None
        desc = unit() if i % 5 else None
        insert_media(
            conn,
            "INSERT INTO media (arquivo, caminho, descricao_ia, embedding, desc_embedding)"
            " VALUES (?, ?, ?, ?, ?)",
            (f"IMG_{i:04d}.jpg", f"IMG_{i:04d}.jpg", f"Visual: a dog on the beach number {i}", image, desc),
        )
    conn.commit()
    conn.close()
    return IrisEngine(db_path=db_path, load_model=False)


def _ranking(engine: IrisEngine, text: str, negative: tuple[str, ...] = (), **weights):
    query = np.ones((1, DIM), dtype=np.float32)
    options = SearchOptions(top_k=30, threshold=-2.0, candidate_pool=40, **weights)
    results = engine.search_by_embedding(query, options, text_query=text, negative_terms=negative)
    return [(result.arquivo, round(result.score, 6)) for result in results]


def test_scene_ranks_as_before_without_the_descriptions_or_the_words(engine, monkeypatch):
    before = _ranking(engine, "dog beach", **SCENE)
    monkeypatch.setattr(IrisEngine, "_visual_only", staticmethod(lambda *args: False))
    assert _ranking(engine, "dog beach", **SCENE) == before
    monkeypatch.undo()

    scanned: list[str] = []
    original = engine._nearest
    monkeypatch.setattr(engine, "_nearest", lambda kind, *a, **k: scanned.append(kind) or original(kind, *a, **k))
    monkeypatch.setattr(engine, "_word_hits", lambda *a, **k: pytest.fail("a scene search read words"))
    monkeypatch.setattr(engine, "_prefetch_text", lambda *a, **k: pytest.fail("a scene search read text"))

    assert _ranking(engine, "dog beach", **SCENE) == before
    assert scanned == ["image"]


def test_scene_rereads_only_as_many_images_as_it_shows(engine, monkeypatch):
    asked: list[int] = []
    original = engine._nearest
    monkeypatch.setattr(engine, "_nearest", lambda kind, q, limit, *a, **k: asked.append(limit) or original(kind, q, limit, *a, **k))
    _ranking(engine, "dog beach", **SCENE)  # top_k 30 out of a pool of 40
    assert asked == [30]


def test_any_weight_on_text_or_an_excluded_word_keeps_the_full_search(engine):
    options = SearchOptions(**SCENE)
    assert IrisEngine._visual_only(options, "dog", ())
    assert not IrisEngine._visual_only(options, "dog", ("cat",))
    assert not IrisEngine._visual_only(SearchOptions(**{**SCENE, "balance": 0.9}), "dog", ())
    assert not IrisEngine._visual_only(SearchOptions(**{**SCENE, "lexical_weight": 0.1}), "dog", ())
    assert not IrisEngine._visual_only(SearchOptions(**{**SCENE, "text_bonus": 0.5}), "dog", ())
