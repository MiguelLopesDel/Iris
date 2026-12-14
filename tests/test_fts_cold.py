"""The word index followed a few items at a time can be merged back into one piece.

Each segment is read apart for every query word, and segments written at
different moments lie all over the file: on a hard disk a cold word search
then waits on a seek per page.
"""

from __future__ import annotations

import random
import sqlite3

from core.catalog.indexer_db import init_db
from core.search import text_index
from tests.catalog import insert_media

WORDS = [f"word{number}" for number in range(200)]


def _catalogue(tmp_path) -> sqlite3.Connection:
    conn = init_db(tmp_path / "catalog.db")
    rng = random.Random(5)
    for number in range(300):
        insert_media(
            conn,
            "INSERT INTO media (arquivo, caminho, texto_extraido, descricao_ia, tags)"
            " VALUES (?, ?, ?, ?, '')",
            (f"IMG_{number:04d}.jpg", f"/media/IMG_{number:04d}.jpg",
             " ".join(rng.choices(WORDS, k=20)), " ".join(rng.choices(WORDS, k=20))),
        )
    text_index.ensure(conn)
    conn.commit()
    # As the index follows the catalogue: a few items rewritten at a time.
    for _ in range(40):
        text_index.reindex(conn, rng.sample(range(1, 301), 5))
        conn.commit()
    return conn


def test_optimizing_merges_the_index_into_one_piece_with_the_same_answers(tmp_path):
    conn = _catalogue(tmp_path)
    assert text_index.pieces(conn) > 1
    before = {word: list(text_index.search(conn, [word])) for word in ("word1", "word17", "word199")}

    assert text_index.optimize(conn)
    conn.commit()

    assert text_index.pieces(conn) == 1
    after = {word: list(text_index.search(conn, [word])) for word in before}
    assert after == before


def test_a_catalogue_without_the_index_has_nothing_to_optimize(tmp_path):
    conn = sqlite3.connect(tmp_path / "empty.db")
    assert not text_index.optimize(conn)
    assert text_index.pieces(conn) == 0
