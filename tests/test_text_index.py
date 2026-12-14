"""The word search: an FTS5 index over the items' text, with no model.

The engine is built with ``load_model=False`` and searched by words only, so
these run without CLIP or SigLIP, as the default search will on a server with
the search model off.
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np

from core.catalog import catalog_changes
from core.catalog.indexer_db import init_db
from core.search import text_index
from core.search.search_engine import SearchOptions
from tests.test_search_quality import build_quality_engine


def _vec() -> np.ndarray:
    return np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)


class WordSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = build_quality_engine(Path(self.tmp.name), [
            {"arquivo": "meme.png", "image": _vec(), "ocr": "quando o homem fumando olha o mar",
             "descricao": "Visual: a cartoon"},
            {"arquivo": "sea.jpg", "image": _vec(), "descricao": "Visual: a man looking at the ocean",
             "tags": "man, ocean"},
            {"arquivo": "humano.jpg", "image": _vec(), "ocr": "humano no programa", "tags": "human face"},
            {"arquivo": "cafe.jpg", "image": _vec(), "ocr": "Café da manhã"},
            {"arquivo": "praia_2024.mp4", "image": _vec(), "descricao": "Visual: waves"},
        ])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _names(self, query: str, fields: str = "all", **options) -> list[str]:
        results = self.engine.search_words(query, SearchOptions(top_k=50, **options), fields)
        return [result.arquivo for result in results]

    def test_finds_words_in_each_kind_of_text(self) -> None:
        self.assertEqual(self._names("homem"), ["meme.png"])          # written on the image
        self.assertEqual(self._names("ocean"), ["sea.jpg"])           # annotation and tags
        self.assertEqual(self._names("praia"), ["praia_2024.mp4"])    # file name

    def test_a_short_word_matches_whole_words_only(self) -> None:
        self.assertEqual(self._names("man"), ["sea.jpg"])  # not "human", not "humano"

    def test_a_longer_word_matches_the_start_of_words(self) -> None:
        self.assertEqual(self._names("fuma"), ["meme.png"])

    def test_accents_do_not_matter(self) -> None:
        self.assertEqual(self._names("cafe manha"), ["cafe.jpg"])

    def test_more_words_matched_rank_first(self) -> None:
        names = self._names("homem ocean mar")
        self.assertEqual(names[0], "meme.png")  # holds two of the three words
        self.assertIn("sea.jpg", names)

    def test_the_score_is_the_share_of_words_found(self) -> None:
        results = self.engine.search_words("homem mar ocean", SearchOptions())
        self.assertAlmostEqual(results[0].score, 2 / 3)

    def test_the_share_counts_the_words_as_the_index_has_them(self) -> None:
        """Every word the search matched an item by counts, though no text is read for it."""
        self.engine.search_words("mar")  # the first search creates the index
        conn = self.engine.db.get_connection()
        with conn:
            conn.execute("UPDATE media SET texto_extraido = 'guarda-chuva azul' WHERE arquivo = 'cafe.jpg'")
            item = conn.execute("SELECT id FROM media WHERE arquivo = 'praia_2024.mp4'").fetchone()[0]
            conn.execute(
                f"INSERT INTO {text_index.TRANSLATIONS} (media_id, language, descricao) VALUES (?, 'pt', 'ondas')",
                (item,),
            )
            text_index.reindex(conn, [item])

        def scores(query: str) -> dict[str, float]:
            return {r.arquivo: r.score for r in self.engine.search_words(query, SearchOptions())}

        self.assertEqual(scores("chuva"), {"cafe.jpg": 1.0})           # after a hyphen
        self.assertEqual(scores("ondas mar"), {"praia_2024.mp4": 0.5, "meme.png": 0.5})  # only translated

    def test_written_text_leaves_out_the_annotations(self) -> None:
        self.assertEqual(self._names("ocean", fields="written"), [])
        self.assertEqual(self._names("homem", fields="written"), ["meme.png"])

    def test_negative_terms_leave_items_out(self) -> None:
        self.assertEqual(self._names("man -ocean"), [])

    def test_filters_apply(self) -> None:
        self.assertEqual(self._names("praia waves", media_type="video"), ["praia_2024.mp4"])
        self.assertEqual(self._names("praia waves", media_type="image"), [])

    def test_stop_words_alone_find_nothing(self) -> None:
        self.assertEqual(self._names("pro de um"), [])


class IndexFollowsTheCatalogueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "iris.db"
        self.conn = init_db(self.db)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _ids(self, word: str) -> list[int]:
        self.conn.commit()
        text_index.follow(self.conn, catalog_changes.current, catalog_changes.since)
        return [item for item, _ in text_index.search(self.conn, [word])]

    def test_writes_reach_the_index(self) -> None:
        cursor = self.conn.execute(
            "INSERT INTO media (arquivo, caminho, texto_extraido) VALUES ('a.jpg', 'a.jpg', 'gato bravo')"
        )
        item = cursor.lastrowid
        self.assertEqual(self._ids("gato"), [item])

        self.conn.execute("UPDATE media SET texto_extraido = 'cachorro' WHERE id = ?", (item,))
        self.assertEqual(self._ids("gato"), [])
        self.assertEqual(self._ids("cachorro"), [item])

        self.conn.execute("UPDATE media SET descricao_ia = 'a dog' WHERE id = ?", (item,))
        self.assertEqual(self._ids("dog"), [item])

        self.conn.execute("DELETE FROM media WHERE id = ?", (item,))
        self.assertEqual(self._ids("cachorro"), [])

    def test_only_the_changed_items_are_read_again(self) -> None:
        for name in ("d.jpg", "e.jpg", "f.jpg"):
            self.conn.execute("INSERT INTO media (arquivo, caminho) VALUES (?, ?)", (name, name))
        self._ids("x")
        self.conn.execute("UPDATE media SET tags = 'lua' WHERE arquivo = 'e.jpg'")
        self.conn.commit()

        self.assertEqual(text_index.follow(self.conn, catalog_changes.current, catalog_changes.since), 1)
        self.assertEqual(text_index.follow(self.conn, catalog_changes.current, catalog_changes.since), 0)
        self.assertEqual(len(self._ids("lua")), 1)

    def test_a_catalogue_from_before_the_index_gets_it_filled(self) -> None:
        self.conn.execute(
            "INSERT INTO media (arquivo, caminho, texto_extraido) VALUES ('b.jpg', 'b.jpg', 'boleto vencido')"
        )
        self.conn.execute(f"DROP TABLE {text_index.TABLE}")
        self.conn.execute(f"DROP TABLE {text_index.STATE}")
        self.conn.commit()

        text_index.ensure(self.conn)

        self.assertEqual(len(self._ids("boleto")), 1)

    def test_an_index_kept_by_triggers_is_replaced(self) -> None:
        """An FTS5 write in a trigger broke deletes once another connection changed the schema."""
        self.conn.execute(f"DROP TABLE {text_index.TABLE}")
        self.conn.execute(f"DROP TABLE {text_index.STATE}")
        self.conn.execute(
            f"CREATE VIRTUAL TABLE {text_index.TABLE} USING fts5(arquivo, texto_extraido, descricao_ia, tags,"
            " content='memes', content_rowid='id')"
        )
        self.conn.execute(
            f"CREATE TRIGGER {text_index.TABLE}_delete AFTER DELETE ON media BEGIN"
            f" INSERT INTO {text_index.TABLE} ({text_index.TABLE}, rowid, arquivo, texto_extraido, descricao_ia, tags)"
            " VALUES ('delete', old.id, old.arquivo, old.texto_extraido, old.descricao_ia, old.tags); END"
        )
        self.conn.commit()
        self.conn.close()
        self.conn = init_db(self.db)
        item = self.conn.execute(
            "INSERT INTO media (arquivo, caminho, texto_extraido) VALUES ('g.jpg', 'g.jpg', 'nuvem')"
        ).lastrowid
        self.conn.commit()
        self.conn.execute("SELECT 1 FROM media").fetchall()  # this connection's schema, cached
        other = sqlite3.connect(self.db)
        other.execute("CREATE TABLE unrelated (x)")
        other.commit()
        other.close()

        self.conn.execute("DELETE FROM media WHERE id = ?", (item,))

        self.assertEqual(self._ids("nuvem"), [])

    def test_ensure_twice_changes_nothing(self) -> None:
        self.conn.execute(
            "INSERT INTO media (arquivo, caminho, texto_extraido) VALUES ('c.jpg', 'c.jpg', 'sol')"
        )
        text_index.ensure(self.conn)
        text_index.ensure(self.conn)
        self.assertEqual(len(self._ids("sol")), 1)


class MatchExpressionTests(unittest.TestCase):
    def test_quotes_are_escaped(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT, texto_extraido TEXT,"
                     " descricao_ia TEXT, tags TEXT)")
        text_index.ensure(conn)
        # A stray quote or FTS5 operator in a word must not break the query.
        self.assertEqual(list(text_index.search(conn, ['a"b', "near", "and"])), [])
