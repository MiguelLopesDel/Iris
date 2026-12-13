"""The search by meaning in Iris's annotations: its index, the engine, the route, the runner.

A fake encoder that knows a few meanings stands in for the model, so none of
these download one; scripts/phrase_quality.py measures the real one.
"""
from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest

from core import annotation_translation as annotations
from core import catalog_changes, phrase_index
from core.indexer_db import init_db
from core.search_engine import SearchOptions
from tests.test_search_quality import build_quality_engine

MODEL = "fake@1"
MEANINGS = [("smiley", "sorrindo"), ("ocean", "mar"), ("dog", "cachorro")]


def encode(texts) -> np.ndarray:
    """One axis per meaning, plus one for a text that has none of them."""
    out = np.zeros((len(texts), len(MEANINGS) + 1), dtype=np.float32)
    for row, text in enumerate(texts):
        for axis, words in enumerate(MEANINGS):
            out[row, axis] = float(any(word in text for word in words))
        if not out[row].any():
            out[row, -1] = 1.0
    return out / np.linalg.norm(out, axis=1, keepdims=True)


def _fill(conn: sqlite3.Connection, encoder=encode) -> None:
    phrase_index.ensure(conn, MODEL)
    while phrase_index.index_batch(conn, encoder, annotations.annotation_text):
        pass


def _add(conn: sqlite3.Connection, name: str, descricao: str) -> int:
    cursor = conn.execute("INSERT INTO media (arquivo, descricao_ia) VALUES (?, ?)", (name, descricao))
    conn.commit()
    return int(cursor.lastrowid)


def _found(conn: sqlite3.Connection, query: str) -> list[int]:
    return [item for item, _ in phrase_index.search(conn, encode([query])[0], phrase_index.CLOSE)]


@pytest.fixture
def conn(tmp_path: Path):
    opened = init_db(tmp_path / "iris.db")
    yield opened
    opened.close()


def test_a_catalogue_has_nothing_of_it_until_it_is_indexed(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert not tables & {phrase_index.TABLE, phrase_index.QUEUE, phrase_index.STATE}
    assert _found(conn, "sorrindo") == []
    assert not phrase_index.ready(conn, MODEL)
    assert phrase_index.progress(conn) == (0, 0)


def test_an_annotation_is_found_by_its_meaning(conn):
    face = _add(conn, "IMG_0001.png", "Tags: x. Visual: a smiley on white")
    _add(conn, "IMG_0002.png", "Visual: the ocean at night")
    _add(conn, "IMG_0003.png", "Tags: smiley")  # tags only: the word search's
    _fill(conn)

    assert _found(conn, "carinha sorrindo") == [face]
    assert phrase_index.ready(conn, MODEL)
    assert phrase_index.progress(conn) == (2, 0)


def test_only_a_new_or_changed_annotation_is_encoded_again(conn):
    item = _add(conn, "IMG_0001.png", "Visual: a smiley on white")
    _fill(conn)
    calls: list[str] = []

    def counting(texts):
        calls.extend(texts)
        return encode(texts)

    conn.execute("UPDATE media SET arquivo = 'renamed.png', tags = 'x' WHERE id = ?", (item,))
    conn.commit()
    _fill(conn, counting)
    assert calls == []

    conn.execute("UPDATE media SET descricao_ia = 'Visual: a dog' WHERE id = ?", (item,))
    conn.commit()
    _fill(conn, counting)
    assert calls == ["a dog"]
    assert _found(conn, "sorrindo") == []
    assert _found(conn, "cachorro") == [item]

    conn.execute("UPDATE media SET descricao_ia = NULL WHERE id = ?", (item,))
    conn.commit()
    _fill(conn, counting)
    assert phrase_index.progress(conn) == (0, 0)


def test_a_deleted_item_leaves_the_index(conn):
    item = _add(conn, "IMG_0001.png", "Visual: a smiley on white")
    _fill(conn)
    conn.execute("DELETE FROM media WHERE id = ?", (item,))
    conn.commit()
    assert phrase_index.progress(conn) == (0, 0)


def test_an_annotation_changed_while_it_is_encoded_stays_queued(conn, tmp_path):
    item = _add(conn, "IMG_0001.png", "Visual: a smiley on white")
    phrase_index.ensure(conn, MODEL)

    def slow(texts):
        with sqlite3.connect(tmp_path / "iris.db") as other:
            other.execute("UPDATE media SET descricao_ia = 'Visual: a dog' WHERE id = ?", (item,))
        return encode(texts)

    phrase_index.index_batch(conn, slow, annotations.annotation_text)
    assert phrase_index.progress(conn) == (0, 1)
    _fill(conn)
    assert _found(conn, "cachorro") == [item]


def test_another_model_or_a_lost_trigger_starts_over(conn):
    _add(conn, "IMG_0001.png", "Visual: a smiley on white")
    _fill(conn)
    phrase_index.ensure(conn, MODEL)
    assert phrase_index.progress(conn) == (1, 0)

    phrase_index.ensure(conn, "fake@2")
    assert phrase_index.progress(conn) == (0, 1)
    assert not phrase_index.ready(conn, "fake@2")

    _fill(conn)
    conn.execute(f"DROP TRIGGER {phrase_index.QUEUE}_annotation")
    conn.commit()
    phrase_index.ensure(conn, MODEL)
    assert phrase_index.progress(conn) == (0, 1)


def test_indexing_does_not_mark_the_items_as_changed(conn):
    _add(conn, "IMG_0001.png", "Visual: a smiley on white")
    before = catalog_changes.current(conn)
    _fill(conn)
    assert catalog_changes.current(conn) == before


def test_stored_vectors_keep_the_order_of_the_exact_ones():
    rng = np.random.default_rng(0)
    vectors = rng.standard_normal((400, 384)).astype(np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, descricao_ia TEXT)")
    phrase_index.ensure(conn, MODEL)
    conn.executemany(f"INSERT INTO {phrase_index.TABLE} VALUES (?, ?)",
                     [(i, phrase_index.to_bytes(v)) for i, v in enumerate(vectors)])
    found = phrase_index.search(conn, vectors[7], -1.0)
    exact = vectors @ vectors[7]
    assert found[0][0] == 7
    assert len(found) == 400
    assert max(abs(score - exact[item]) for item, score in found) < 0.01


@pytest.fixture
def engine(tmp_path: Path):
    vector = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    built = build_quality_engine(tmp_path, [
        {"arquivo": "IMG_0001.png", "image": vector, "descricao": "Visual: a smiley on white"},
        {"arquivo": "IMG_0002.mp4", "image": vector, "descricao": "Visual: a smiley dog"},
        {"arquivo": "IMG_0003.png", "image": vector, "descricao": "Visual: the ocean"},
    ])
    _fill(built.db.get_connection())
    return built


def test_the_engine_ranks_filters_and_excludes(engine):
    def names(query: str, **options) -> list[str]:
        found = engine.search_phrases(query, encode([query.split(" -")[0]])[0], SearchOptions(**options))
        return [result.arquivo for result in found]

    assert names("sorrindo") == ["IMG_0001.png", "IMG_0002.mp4"]
    assert names("sorrindo", top_k=1) == ["IMG_0001.png"]
    assert names("sorrindo", media_type="video") == ["IMG_0002.mp4"]
    assert names("sorrindo -dog") == ["IMG_0001.png"]
    assert names("foguete") == []


def test_the_route_answers_only_when_the_library_is_ready(engine):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routers import search

    async def as_json(results, light=False):
        return [{"index": r.index, "arquivo": r.arquivo, "score": r.score} for r in results]

    async def no_filter(*_args):
        return None

    ready = [False]
    app = FastAPI()
    app.include_router(search.router)
    with ThreadPoolExecutor(1) as pool:
        app.state.search_route_operations = search.SearchRouteOperations(
            get_backend=lambda: engine, load_model=True, max_search_top_k=500, open_uploaded_image=None,
            options_from_params=lambda **p: SearchOptions(top_k=p["top_k"], media_type=p["media_type"]),
            results_to_json=as_json, filter_ids=no_filter, search_executor=pool,
            search_model_off=lambda: True,
            phrase_encoder=lambda _backend: (lambda query: encode([query])[0]) if ready[0] else None,
        )
        client = TestClient(app)
        assert client.get("/api/search/meaning", params={"q": "sorrindo"}).status_code == 409
        ready[0] = True
        answer = client.get("/api/search/meaning", params={"q": "sorrindo -dog"})
        assert answer.status_code == 200, answer.text
        assert [r["arquivo"] for r in answer.json()["results"]] == ["IMG_0001.png"]
        assert client.get("/api/search/meaning", params={"q": "-dog"}).json()["total"] == 0


def test_the_runner_encodes_every_account_whatever_its_language_while_it_is_on(tmp_path: Path):
    db = tmp_path / "iris.db"
    conn = init_db(db)
    _add(conn, "IMG_0001.png", "Visual: a smiley on white")
    on = [False]
    tidied: list[bool] = []

    def batch(opened: sqlite3.Connection) -> int:
        phrase_index.ensure(opened, MODEL)
        return phrase_index.index_batch(opened, encode, annotations.annotation_text)

    def no_translator():
        raise AssertionError("an account that keeps English needs no translator")

    runner = annotations.TranslationRunner(
        libraries=lambda: [annotations.Library("alice", lambda: sqlite3.connect(db), "off")],
        translator=no_translator, phrases=lambda: batch if on[0] else None, tidy=lambda: tidied.append(True),
    )
    runner.run_once()
    assert phrase_index.progress(conn) == (0, 0)
    on[0] = True
    runner.run_once()
    assert phrase_index.ready(conn, MODEL)
    conn.close()


def test_the_invented_searches_name_real_annotations():
    from tests.quality import phrases

    for search in phrases.searches():
        assert set(search.expected) <= set(phrases.ANNOTATIONS), search.text
        assert bool(search.expected) != (search.kind == phrases.NOTHING), search.text
