"""A search scores the candidates' words from the word index, not from their text.

The text comes from the catalogue, one row per candidate. On a hard disk
reading a few thousand of them, in random places, was most of a search's
time. The word index says which candidates hold each word of the query, and
in which columns, which is all the word score needs; the ranking must not
move. Only the results returned have their text read, for their details.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from core.catalog.indexer_db import init_db
from core.search.search_engine import IrisEngine, SearchOptions
from tests.catalog import insert_media

DIM = 8


@pytest.fixture
def engine(tmp_path: Path) -> IrisEngine:
    db_path = tmp_path / "media.db"
    conn = init_db(db_path)
    rng = np.random.default_rng(3)
    # The query word in each column the word score reads, and in none.
    worded = {
        "descricao_ia": "a dog running on the beach",
        "texto_extraido": "BEACH PARTY tonight",
        "tags": "beach, sand",
        "objects": "beach umbrella",
        "style": "beachwear photo",
        "source_work": "Beach Movie",
        "humor": "beach joke",
        "context": "beach holiday",
    }
    for i in range(120):
        column = list(worded)[i % len(worded)] if i < 24 else None
        values = {name: "a quiet street at night" for name in worded}
        if column:
            values[column] = worded[column]
        vector = rng.normal(0, 1, DIM).astype(np.float32)
        insert_media(
            conn,
            "INSERT INTO media (arquivo, caminho, texto_extraido, descricao_ia, tags, objects, style,"
            " source_work, humor, context, embedding) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"IMG_{i:04d}.jpg", f"IMG_{i:04d}.jpg", values["texto_extraido"], values["descricao_ia"],
             values["tags"], values["objects"], values["style"], values["source_work"], values["humor"],
             values["context"], (vector / np.linalg.norm(vector)).tobytes()),
        )
    conn.commit()
    conn.close()
    return IrisEngine(db_path=db_path, load_model=False)


def _search(engine: IrisEngine, text: str, negative: tuple[str, ...] = ()):
    query = np.ones((1, DIM), dtype=np.float32)
    options = SearchOptions(top_k=120, threshold=-2.0, candidate_pool=120)
    results = engine.search_by_embedding(query, options, text_query=text, negative_terms=negative)
    return {result.arquivo: (round(result.score, 6), result.score_details) for result in results}


def _reads(engine: IrisEngine, monkeypatch) -> list[int]:
    read: list[int] = []
    group = engine._text_store._scoring
    original = group.read

    def spy(db_ids):
        read.extend(db_ids)
        return original(db_ids)

    monkeypatch.setattr(group, "read", spy)
    return read


def test_the_ranking_is_the_one_of_reading_every_candidate(engine, monkeypatch):
    for text in ("beach", "dog beach", "beach party", "quiet street", "street", "nothing here"):
        found = _search(engine, text)
        with monkeypatch.context() as patch:
            patch.setattr(engine, "_word_hits", lambda *_args: None)
            assert _search(engine, text) == found, text


def test_only_the_results_are_read(engine, monkeypatch):
    read = _reads(engine, monkeypatch)
    options = SearchOptions(top_k=5, threshold=-2.0, candidate_pool=120)
    engine.search_by_embedding(np.ones((1, DIM), dtype=np.float32), options, text_query="beach")

    # Not the 24 holding the word: only the 5 returned, for their details.
    assert 0 < len(set(read)) <= 5


def test_an_excluded_word_still_reads_every_candidate(engine, monkeypatch):
    # "-each" must drop "beach": the word index finds words, not parts of them.
    read = _reads(engine, monkeypatch)
    found = _search(engine, "street", negative=("each",))
    assert len(set(read)) == 120
    assert all(not name.startswith("IMG_000") for name in found)
    assert len(found) == 120 - 24
