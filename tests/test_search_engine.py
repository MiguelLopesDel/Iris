from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from core.search.search_engine import (
    IrisEngine,
    SearchOptions,
    normalize_text,
    parse_query_terms,
)
from tests.catalog import insert_media, vectors_table


def make_db(path: Path, media_root: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE media_libraries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE,
            root_path TEXT,
            created_at TEXT
        )
        """
    )
    conn.execute(
        """
        INSERT INTO media_libraries (name, root_path, created_at)
        VALUES ('default', ?, '2026-01-01T00:00:00Z')
        """,
        (str(media_root),),
    )
    conn.execute(
        """
        CREATE TABLE media (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            arquivo TEXT UNIQUE,
            caminho TEXT,
            relative_path TEXT,
            storage_path TEXT,
            library_id INTEGER,
            texto_extraido TEXT,
            descricao_ia TEXT,
            tags TEXT
        )
        """
    )
    vectors_table(conn)
    rows = [
        (
            "cat.jpg",
            str(media_root / "cat.jpg"),
            "cat.jpg",
            "cat.jpg",
            1,
            "gato bravo",
            "angry cat reaction",
            "cat, angry, reaction",
            np.array([1.0, 0.0, 0.0], dtype=np.float32),
            np.array([1.0, 0.0, 0.0], dtype=np.float32),
        ),
        (
            "dog.jpg",
            str(media_root / "dog.jpg"),
            "dog.jpg",
            "dog.jpg",
            1,
            "cachorro feliz",
            "happy dog meme",
            "dog, happy",
            np.array([0.0, 1.0, 0.0], dtype=np.float32),
            np.array([0.0, 1.0, 0.0], dtype=np.float32),
        ),
    ]
    for row in rows:
        insert_media(conn,
            """
            INSERT INTO media (
                arquivo, caminho, relative_path, storage_path, library_id,
                texto_extraido, descricao_ia, tags, embedding, desc_embedding
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*row[:8], row[8].tobytes(), row[9].tobytes()),
        )
    conn.commit()
    conn.close()


class SearchEngineTests(unittest.TestCase):
    def test_device_detection_is_cached_for_multiple_library_engines(self) -> None:
        from core.ai import compute_device

        compute_device.gpu_status.cache_clear()
        compute_device._probe.cache_clear()
        try:
            with patch("torch.cuda.is_available", return_value=True) as available, \
                    patch("torch.version.cuda", "13.0"), \
                    patch("torch.cuda.get_device_name", return_value="Fake GPU"):
                self.assertEqual(IrisEngine._detect_device(), "cuda")
                self.assertEqual(IrisEngine._detect_device(), "cuda")
                available.assert_called_once_with()
                # The hardware probe is cached; the administrator's choice is not.
                compute_device.set_gpu_allowed(False)
                self.assertEqual(IrisEngine._detect_device(), "cpu")
                available.assert_called_once_with()
        finally:
            compute_device.set_gpu_allowed(True)
            compute_device.gpu_status.cache_clear()
            compute_device._probe.cache_clear()

    def test_normalize_text_removes_accents_and_punctuation(self) -> None:
        self.assertEqual(normalize_text("Cachorro, NÃO!"), "cachorro nao")

    def test_normalize_text_preserves_existing_nonspacing_mark_behaviour(self) -> None:
        self.assertEqual(normalize_text("Café が 🤓☝️"), "cafe か 🤓☝")

    def test_parse_query_terms_splits_negative_terms(self) -> None:
        positive, negative = parse_query_terms("gato bravo -preto -ruim")
        self.assertEqual(positive, "gato bravo")
        self.assertEqual(negative, ["preto", "ruim"])

    def test_embedding_search_ranks_and_filters_negative_terms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "media"
            media.mkdir()
            (media / "cat.jpg").write_bytes(b"fake")
            db_path = root / "media.db"
            make_db(db_path, media)

            engine = IrisEngine(db_path=db_path, media_root=media, load_model=False)
            options = SearchOptions(top_k=5, threshold=-1.0, balance=0.5, text_bonus=2.0)
            query = np.array([1.0, 0.0, 0.0], dtype=np.float32)
            results = engine.search_by_embedding(
                query,
                options,
                text_query="gato bravo",
                translated_query="angry cat",
                negative_terms=[],
            )
            self.assertEqual(results[0].arquivo, "cat.jpg")
            self.assertTrue(results[0].resolved_path.endswith("cat.jpg"))
            self.assertIn("lexical", results[0].score_details)

            filtered = engine.search_by_embedding(
                query,
                options,
                text_query="gato bravo",
                translated_query="angry cat",
                negative_terms=["gato"],
            )
            self.assertNotEqual(filtered[0].arquivo, "cat.jpg")

    def test_resolve_prefers_library_storage_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "library_default"
            media.mkdir()
            (media / "cat.jpg").write_bytes(b"fake")
            db_path = root / "media.db"
            make_db(db_path, media)

            engine = IrisEngine(db_path=db_path, media_root=root / "other", load_model=False)
            cat = next(record for record in engine.records if record.arquivo == "cat.jpg")
            self.assertEqual(Path(cat.resolved_path).resolve(), (media / "cat.jpg").resolve())


if __name__ == "__main__":
    unittest.main()


class DescriptionMatrixGapTests(unittest.TestCase):
    """One missing description embedding must not disable the whole catalogue."""

    def _engine(self, with_gap: bool):
        import numpy as np

        from core.search.search_engine import IrisEngine

        tmp = tempfile.mkdtemp()
        db_path = Path(tmp) / "media.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT, caminho TEXT,"
            " texto_extraido TEXT, descricao_ia TEXT)"
        )
        vectors_table(conn)
        vector = np.ones(8, dtype=np.float32).tobytes()
        rows = [
            ("a.jpg", vector, vector),
            ("b.jpg", vector, None if with_gap else vector),
            ("c.jpg", vector, vector),
        ]
        for name, emb, desc in rows:
            insert_media(conn,
                "INSERT INTO media (arquivo, caminho, texto_extraido, descricao_ia,"
                " embedding, desc_embedding) VALUES (?, ?, '', 'Visual: a cat on a sofa', ?, ?)",
                (name, name, emb, desc),
            )
        conn.commit()
        conn.close()
        return IrisEngine(db_path=db_path, load_model=False)

    def test_a_gap_leaves_the_matrix_usable(self) -> None:
        """It used to return None for the matrix, switching off search entirely."""
        engine = self._engine(with_gap=True)

        self.assertIsNotNone(engine.desc_matrix)
        self.assertEqual(engine.desc_matrix.shape[0], 3)
        # The item without a description simply never matches.
        self.assertEqual(float(engine.desc_matrix[1].sum()), 0.0)

    def test_records_share_memory_with_the_matrix(self) -> None:
        """A second copy per record doubled what an open catalogue costs."""
        from core.catalog.record_catalog import RecordCatalog

        engine = self._engine(with_gap=False)

        self.assertIsInstance(engine.records, RecordCatalog)
        self.assertIsNot(engine.records[0], engine.records[0])
        for position, record in enumerate(engine.records):
            self.assertTrue(np.shares_memory(record.embedding, engine.image_matrix.extra))
            self.assertTrue((record.embedding == engine.image_matrix[position]).all())

    def test_an_item_without_a_description_is_judged_on_its_image_alone(self) -> None:
        """Never blended against a stand-in value.

        A zero row keeps the matrix aligned with the records, but it is not a
        neutral score: cosine is signed, so zero outranks anything genuinely
        dissimilar. Measured before the fix, an item with no description ranked
        second against a query opposed to the catalogue, beating two real items
        whose scores were negative.

        A sentinel score does not solve it either, because the value survives
        the blend: -2.0 at a balance of 0.5 subtracts a full point from the
        item, and at a balance of 1.0 subtracts nothing. The decision belongs
        where the score is combined, not inside the numbers.
        """
        engine = self._engine(with_gap=True)

        self.assertTrue(engine._has_description(0))
        self.assertFalse(engine._has_description(1))
        self.assertTrue(engine._has_description(2))

    def test_a_catalogue_without_any_gap_needs_no_check(self) -> None:
        engine = self._engine(with_gap=False)

        self.assertTrue(all(engine._has_description(i) for i in range(len(engine.records))))


class EmptyDescriptionTests(unittest.TestCase):
    """A description vector made from no text is not a description.

    Items processed without a caption model hold "Tags: N/A. Visual: N/A" or
    nothing, and the vector of that near-empty text sits about as close to every
    short query. On a real library it scored 0.79 for "pombo" on thousands of
    items, so a photo that matched by image (0.26) fell out of the results.
    """

    ROWS = (
        # name, descricao_ia, texto_extraido, image vector, description vector
        ("placeholder.jpg", "Tags: N/A. Visual: N/A", "", (1, 0), (0, 1)),
        ("taxonomy-only.jpg", "Tags: N/A, anime/manga", "x", (1, 0), (0, 1)),
        ("empty.jpg", "", "", (1, 0), (0, 1)),
        ("caption.jpg", "Tags: cat. Visual: a cat on a sofa", "", (1, 0), (0, 1)),
        ("leaked-prompt.jpg", "Tags: VQA><loc_0>. Visual: a dog in the park", "", (1, 0), (0, 1)),
        ("ocr-only.jpg", "Tags: N/A. Visual: N/A", "Bom dia a todos os grupos", (1, 0), (0, 1)),
    )

    def _engine(self):
        from core.search.search_engine import IrisEngine

        db_path = Path(tempfile.mkdtemp()) / "media.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT, caminho TEXT,"
            " texto_extraido TEXT, descricao_ia TEXT)"
        )
        vectors_table(conn)
        for name, description, text, image, desc in self.ROWS:
            insert_media(conn,
                "INSERT INTO media (arquivo, caminho, texto_extraido, descricao_ia, embedding,"
                " desc_embedding) VALUES (?, ?, ?, ?, ?, ?)",
                (name, name, text, description, np.asarray(image, dtype=np.float32).tobytes(),
                 np.asarray(desc, dtype=np.float32).tobytes()),
            )
        conn.commit()
        conn.close()
        return IrisEngine(db_path=db_path, load_model=False)

    def test_only_descriptions_made_from_text_count(self) -> None:
        engine = self._engine()
        present = {record.arquivo: engine._has_description(i) for i, record in enumerate(engine.records)}

        self.assertEqual(present, {
            "placeholder.jpg": False,
            "taxonomy-only.jpg": False,
            "empty.jpg": False,
            "caption.jpg": True,
            # The tags are garbage but the caption after them is real.
            "leaked-prompt.jpg": True,
            "ocr-only.jpg": True,
        })

    def test_an_empty_description_does_not_outrank_an_image_match(self) -> None:
        """The query matches every image and no description.

        A placeholder used to be averaged in like any description; now the item
        is judged on its image alone and ranks with the items that match.
        """
        from core.search.search_engine import SearchOptions

        engine = self._engine()
        query = np.asarray([[0.6, 0.8]], dtype=np.float32)
        options = SearchOptions(top_k=10, threshold=-2.0, balance=0.5, text_bonus=1.0, lexical_weight=0.0)

        scores, _ = engine._score_candidates(
            query, list(range(len(engine.records))), options,
            text_query="", translated_query="", negative_terms=[],
        )
        by_name = {engine.records[i].arquivo: score for i, score in scores.items()}

        self.assertAlmostEqual(by_name["placeholder.jpg"], 0.6, places=5)
        self.assertAlmostEqual(by_name["caption.jpg"], 0.7, places=5)


class DescriptionScaleTests(unittest.TestCase):
    """Text-to-text scores sit far above text-to-image ones and must not be blended raw.

    On a real library CLIP put unrelated captions at 0.6-0.8 and a photo of
    exactly what was asked at 0.26, so every described item outranked every
    undescribed one and the top 50 of any query held only described items.
    """

    def _engine(self, rows):
        from core.search.search_engine import IrisEngine

        db_path = Path(tempfile.mkdtemp()) / "media.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT, caminho TEXT,"
            " texto_extraido TEXT, descricao_ia TEXT)"
        )
        vectors_table(conn)
        for name, description, image, desc in rows:
            insert_media(conn,
                "INSERT INTO media (arquivo, caminho, texto_extraido, descricao_ia, embedding,"
                " desc_embedding) VALUES (?, ?, '', ?, ?, ?)",
                (name, name, description, np.asarray(image, dtype=np.float32).tobytes(),
                 np.asarray(desc, dtype=np.float32).tobytes()),
            )
        conn.commit()
        conn.close()
        return IrisEngine(db_path=db_path, load_model=False)

    def _catalogue(self, count: int):
        """Images score about 0.2 against the query, descriptions about 0.7."""
        rng = np.random.default_rng(7)
        rows = []
        for i in range(count):
            image = (0.2 + rng.normal(0, 0.02), 1.0, 0.0)
            desc = (0.7 + rng.normal(0, 0.05), 0.0, 1.0)
            rows.append((f"described-{i}.jpg", "Visual: something unrelated", image, desc))
        # Matches the query by image, has no description at all.
        rows.append(("match.jpg", "", (1.0, 0.25, 0.0), (0.0, 0.0, 1.0)))
        return rows

    def _ranking(self, engine):
        from core.search.search_engine import SearchOptions

        query = np.asarray([[1.0, 0.0, 0.0]], dtype=np.float32)
        options = SearchOptions(top_k=10, threshold=-2.0, balance=0.5, text_bonus=1.0, lexical_weight=0.0)
        scores, _ = engine._score_candidates(
            query, list(range(len(engine.records))), options,
            text_query="", translated_query="", negative_terms=[],
        )
        return [engine.records[i].arquivo for i in sorted(scores, key=scores.get, reverse=True)]

    def test_an_image_match_outranks_unrelated_descriptions(self) -> None:
        ranking = self._ranking(self._engine(self._catalogue(60)))

        self.assertEqual(ranking[0], "match.jpg")

    def test_description_scores_land_on_the_image_scale(self) -> None:
        engine = self._engine(self._catalogue(60))
        query = np.asarray([[1.0, 0.0, 0.0]], dtype=np.float32)
        unit = lambda m: m / np.linalg.norm(m, axis=1, keepdims=True)  # noqa: E731
        desc_mean = float((unit(engine.desc_matrix[:60]) @ query[0]).mean())
        image_mean = float((unit(engine.image_matrix) @ query[0]).mean())

        moved = engine._on_image_scale(np.full(3, desc_mean, dtype=np.float32), query)

        # An average description lands on the average image score, not 0.4 above it.
        self.assertGreater(desc_mean - image_mean, 0.3)
        self.assertAlmostEqual(float(moved[0]), image_mean, places=4)

    def test_a_small_catalogue_keeps_the_raw_scores(self) -> None:
        """Statistics over a handful of items would move scores at random."""
        engine = self._engine(self._catalogue(10))
        raw = np.asarray([0.7, 0.1], dtype=np.float32)

        moved = engine._on_image_scale(raw, np.asarray([[1.0, 0.0, 0.0]], dtype=np.float32))

        self.assertTrue(np.array_equal(moved, raw))


class ModelIndependentScoreTests(unittest.TestCase):
    """A text search scores the same whatever level the model puts similarities at.

    The thresholds were set on CLIP's scale; SigLIP 2 puts a close match where
    CLIP puts an unrelated item, and the balanced 0.15 cut kept almost nothing.
    Two models that rank alike must give the same scores and results.
    """

    def _rows(self, offset: float):
        """Images of one catalogue as two models see them.

        ``offset`` mixes a direction shared by every image (and the query) into
        each vector: cosines become offset² + (1 - offset²) · the plain cosine,
        the same ranking on another level and spread.
        """
        rng = np.random.default_rng(11)
        spread = np.array([0.1, 1.0, 1.0])  # most items far from the query, as in a library
        keep = np.sqrt(1.0 - offset * offset)
        rows = []
        for i in range(80):
            plain = rng.normal(0, 1, 3) * spread
            if i < 3:
                plain = np.array([1.0, 0.1 * i, 0.0])  # close to the query
            plain /= np.linalg.norm(plain)
            image = np.concatenate([[offset], keep * plain])
            rows.append((f"item-{i}.jpg", "", image, np.zeros(4)))
        query = np.concatenate([[offset], keep * np.array([1.0, 0.0, 0.0])])
        return rows, np.asarray([query], dtype=np.float32)

    _engine = DescriptionScaleTests._engine

    def _scores(self, offset: float, threshold: float = -2.0):
        from core.search.search_engine import SearchOptions

        rows, query = self._rows(offset)
        engine = self._engine(rows)
        options = SearchOptions(top_k=80, threshold=threshold, lexical_weight=0.0)
        results = engine.search_by_embedding(query, options, text_query="sea")
        return {result.arquivo: result.score for result in results}

    def test_two_models_on_different_scales_score_alike(self) -> None:
        low, high = self._scores(0.0), self._scores(0.6)

        self.assertEqual(set(low), set(high))
        for name, score in low.items():
            self.assertAlmostEqual(score, high[name], places=3)

    def test_the_threshold_keeps_the_same_results_under_both(self) -> None:
        low, high = self._scores(0.0, threshold=0.15), self._scores(0.6, threshold=0.15)

        self.assertTrue(3 <= len(low) < 80)  # the cut keeps the matches and drops the rest
        self.assertEqual(set(low), set(high))

    def test_a_close_match_scores_well_above_the_average(self) -> None:
        scores = self._scores(0.6)

        self.assertGreater(scores["item-0.jpg"], 0.2)
        self.assertLess(float(np.median(list(scores.values()))), 0.15)


class WeightedSignalMeanTests(unittest.TestCase):
    """Ranking averages the signals an item has, never a stand-in for one it lacks.

    The rule arrived through three wrong answers: None, then zero, then a
    sentinel below the cosine domain. Each was an attempt to pick a value that
    represents absence, and the problem was that absence should not be in the
    arithmetic at all.
    """

    def test_both_signals_present_is_the_ordinary_blend(self) -> None:
        from core.search.search_engine import _weighted_mean

        result = _weighted_mean([(0.5, True, 1.0), (0.5, True, 0.0)])

        self.assertAlmostEqual(result, 0.5)

    def test_a_missing_signal_does_not_drag_the_score_down(self) -> None:
        """The item is judged on what it has, not penalised for what it lacks."""
        from core.search.search_engine import _weighted_mean

        with_desc = _weighted_mean([(0.5, True, 0.8), (0.5, True, 0.8)])
        without_desc = _weighted_mean([(0.5, True, 0.8), (0.5, False, 0.0)])

        self.assertAlmostEqual(with_desc, without_desc)

    def test_a_zero_weight_signal_is_not_averaged_in(self) -> None:
        from core.search.search_engine import _weighted_mean

        result = _weighted_mean([(1.0, True, 0.9), (0.0, True, -0.9)])

        self.assertAlmostEqual(result, 0.9)

    def test_no_available_signal_carries_weight_means_no_score(self) -> None:
        """balance=0 on an item with no description.

        Falling back to the image would answer a question the user did not ask:
        they set the image weight to zero.
        """
        from core.search.search_engine import _weighted_mean

        self.assertIsNone(_weighted_mean([(0.0, True, 0.9), (1.0, False, 0.0)]))

    def test_the_mirror_case_is_also_refused(self) -> None:
        """balance=1 on an item that only has a description."""
        from core.search.search_engine import _weighted_mean

        self.assertIsNone(_weighted_mean([(1.0, False, 0.0), (0.0, True, 0.9)]))

    def test_an_item_with_no_description_is_dropped_when_balance_is_zero(self) -> None:
        """End to end, not just the helper."""
        import numpy as np

        from core.search.search_engine import SearchOptions

        engine = DescriptionMatrixGapTests._engine(DescriptionMatrixGapTests(), with_gap=True)
        query = np.ones((1, 8), dtype=np.float32)
        options = SearchOptions(top_k=10, threshold=-2.0, balance=0.0, text_bonus=1.0, lexical_weight=0.0)

        scores, _ = engine._score_candidates(
            query, [0, 1, 2], options, text_query="", translated_query="", negative_terms=[]
        )

        self.assertNotIn(1, scores, "item sem descrição pontuou com peso de imagem zero")
        self.assertIn(0, scores)
        self.assertIn(2, scores)


class VectorSidecarTests(unittest.TestCase):
    """Embeddings are read through a map the kernel owns, not into the process.

    They were the largest thing the server held: 6.3 KB per item across both
    modalities, 3.4 GB at the size an 8 GB machine already struggled with. The
    bytes still exist; the page cache owns them now, keeps what is used and
    drops the rest under pressure.
    """

    def _catalogue(self, with_gap: bool = False):
        import numpy as np

        tmp = Path(tempfile.mkdtemp())
        db_path = tmp / "media.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT, caminho TEXT,"
            " texto_extraido TEXT, descricao_ia TEXT)"
        )
        vectors_table(conn)
        # What init_db adds: the change numbers the sidecars follow.
        from core.catalog import catalog_changes

        catalog_changes.ensure(conn)
        for position in range(6):
            vector = np.full(8, position + 1, dtype=np.float32).tobytes()
            desc = None if (with_gap and position == 2) else vector
            insert_media(conn,
                "INSERT INTO media (arquivo, caminho, texto_extraido, descricao_ia,"
                " embedding, desc_embedding) VALUES (?, ?, '', 'Visual: a cat on a sofa', ?, ?)",
                (f"{position}.jpg", f"{position}.jpg", vector, desc),
            )
        conn.commit()
        conn.close()
        return db_path

    def test_vectors_read_through_the_map_match_the_catalogue(self) -> None:
        from core.search.search_engine import IrisEngine

        engine = IrisEngine(db_path=self._catalogue(), load_model=False)

        for position, record in enumerate(engine.records):
            self.assertEqual(float(record.embedding[0]), position + 1)

    def test_every_sidecar_covers_the_same_rows(self) -> None:
        """One position has to mean one item across all of them.

        Selecting rows per column produced files of different lengths that were
        then indexed as if they were parallel: the description column is missing
        on rows the image column has. A shorter file raised; a longer one would
        have silently served another item's vector.
        """
        from core.search.search_engine import IrisEngine

        engine = IrisEngine(db_path=self._catalogue(with_gap=True), load_model=False)

        self.assertEqual(engine.image_matrix.shape[0], len(engine.records))
        self.assertEqual(engine.desc_matrix.shape[0], len(engine.records))
        self.assertFalse(engine._has_description(2))
        self.assertTrue(engine._has_description(3))
        # The row is still the right one for the items that do have a vector.
        self.assertEqual(float(engine.desc_matrix[3][0]), 4)

    def test_a_sidecar_from_another_catalogue_is_rebuilt(self) -> None:
        """Derived data: a disagreement costs a rebuild, never a wrong vector."""
        from core.search import vector_sidecar
        from core.search.search_engine import IrisEngine

        db_path = self._catalogue()
        IrisEngine(db_path=db_path, load_model=False)
        path = vector_sidecar.sidecar_path(db_path, "embedding")
        self.assertTrue(path.is_file())

        conn = sqlite3.connect(db_path)
        import numpy as np

        insert_media(conn,
            "INSERT INTO media (arquivo, caminho, texto_extraido, descricao_ia,"
            " embedding, desc_embedding) VALUES ('new.jpg', 'new.jpg', '', '', ?, ?)",
            (np.full(8, 99, dtype=np.float32).tobytes(),) * 2,
        )
        conn.commit()
        conn.close()

        engine = IrisEngine(db_path=db_path, load_model=False)

        self.assertEqual(len(engine.records), 7)
        self.assertEqual(float(engine.records[6].embedding[0]), 99)

    def test_a_corrupt_sidecar_does_not_serve_vectors(self) -> None:
        from core.search import vector_sidecar
        from core.search.search_engine import IrisEngine

        db_path = self._catalogue()
        IrisEngine(db_path=db_path, load_model=False)
        vector_sidecar.sidecar_path(db_path, "embedding").write_bytes(b"lixo")

        engine = IrisEngine(db_path=db_path, load_model=False)

        self.assertEqual(len(engine.records), 6)
        self.assertEqual(float(engine.records[0].embedding[0]), 1)


class FilteredSearchTests(unittest.TestCase):
    """A filter narrows the whole catalogue, not just the nearest neighbours."""

    def _engine(self):
        import numpy as np

        from core.search.search_engine import IrisEngine

        tmp = tempfile.mkdtemp()
        db_path = Path(tmp) / "media.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT, caminho TEXT,"
            " texto_extraido TEXT, descricao_ia TEXT)"
        )
        vectors_table(conn)
        near = np.ones(8, dtype=np.float32)
        far = -near
        rows = [(f"img{i}.jpg", near) for i in range(5)] + [("clip.mp4", far)]
        for name, vector in rows:
            insert_media(conn,
                "INSERT INTO media (arquivo, caminho, texto_extraido, descricao_ia, embedding)"
                " VALUES (?, ?, '', '', ?)",
                (name, name, vector.tobytes()),
            )
        conn.commit()
        conn.close()
        # The candidate pool comes from the matrices themselves: the five near
        # items fill a pool of two, leaving the far video outside it.
        return IrisEngine(db_path=db_path, load_model=False)

    def test_media_type_filter_reaches_items_outside_the_candidate_pool(self) -> None:
        import numpy as np

        engine = self._engine()
        query = np.ones((1, 8), dtype=np.float32)
        options = SearchOptions(candidate_pool=2, media_type="video", threshold=-10.0)

        results = engine.search_by_embedding(query, options)

        self.assertEqual([r.arquivo for r in results], ["clip.mp4"])

    def test_search_filters_reach_items_outside_the_candidate_pool(self) -> None:
        import numpy as np

        engine = self._engine()
        query = np.ones((1, 8), dtype=np.float32)
        far_id = engine._record_db_id(5)
        options = SearchOptions(candidate_pool=2, allowed_db_ids=frozenset({far_id}), threshold=-10.0)

        results = engine.search_by_embedding(query, options)

        self.assertEqual([r.arquivo for r in results], ["clip.mp4"])

    def test_exclusions_do_not_shrink_the_result_list(self) -> None:
        import numpy as np

        engine = self._engine()
        query = np.ones((1, 8), dtype=np.float32)
        excluded = {engine._record_db_id(0), engine._record_db_id(1)}
        options = SearchOptions(candidate_pool=2, excluded_db_ids=frozenset(excluded), threshold=-10.0)

        results = engine.search_by_embedding(query, options)

        self.assertTrue(results)
        self.assertFalse({0, 1} & {r.index for r in results})

    def test_a_filter_scores_the_nearest_within_it_not_all_it_keeps(self) -> None:
        import numpy as np

        engine = self._engine()
        scored: list[int] = []
        original = engine._score_candidates

        def counting(**kwargs):
            scored.append(len(kwargs["candidate_indices"]))
            return original(**kwargs)

        engine._score_candidates = counting
        query = np.ones((1, 8), dtype=np.float32)
        options = SearchOptions(candidate_pool=2, media_type="image", threshold=-10.0)

        results = engine.search_by_embedding(query, options)

        self.assertEqual(len(results), 2)
        self.assertEqual(scored, [2])


class ExactCandidateTests(unittest.TestCase):
    """Candidates come from the mapped matrices, not from a private FAISS copy."""

    def _engine(self, root: Path, described: bool = True):
        from core.search.search_engine import IrisEngine

        db_path = root / "catalogue.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE media (id INTEGER PRIMARY KEY, arquivo TEXT, caminho TEXT,"
            " texto_extraido TEXT, descricao_ia TEXT)"
        )
        vectors_table(conn)
        rng = np.random.default_rng(3)
        for i in range(60):
            image = rng.standard_normal(8).astype(np.float32)
            desc = rng.standard_normal(8).astype(np.float32)
            insert_media(conn,
                "INSERT INTO media (arquivo, caminho, texto_extraido, descricao_ia, embedding,"
                " desc_embedding) VALUES (?, ?, '', ?, ?, ?)",
                (
                    f"item{i}.jpg",
                    f"item{i}.jpg",
                    "Visual: a red bicycle by a wall" if described else "",
                    image.tobytes(),
                    desc.tobytes(),
                ),
            )
        conn.commit()
        conn.close()
        return IrisEngine(db_path=db_path, load_model=False)

    @staticmethod
    def _nearest(matrix: np.ndarray, query: np.ndarray, limit: int) -> set[int]:
        cosine = (matrix @ query) / (np.linalg.norm(matrix, axis=1) * np.linalg.norm(query))
        return set(np.argsort(-cosine)[:limit].tolist())

    def test_candidates_are_the_exact_nearest_by_image_and_by_description(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = self._engine(Path(tmp))
            query = np.random.default_rng(9).standard_normal((1, 8)).astype(np.float32)

            candidates = set(engine._candidate_indices(query, 5))

            image = np.asarray(engine.image_matrix, dtype=np.float32)
            desc = np.asarray(engine.desc_matrix, dtype=np.float32)
            expected = self._nearest(image, query[0], 5) | self._nearest(desc, query[0], 5)
            self.assertEqual(candidates, expected)

    def test_a_description_made_from_no_text_brings_no_candidate(self) -> None:
        # Its vector was computed from nothing, and scoring already ignores it.
        with tempfile.TemporaryDirectory() as tmp:
            engine = self._engine(Path(tmp), described=False)
            query = np.random.default_rng(9).standard_normal((1, 8)).astype(np.float32)

            candidates = set(engine._candidate_indices(query, 5))

            image = np.asarray(engine.image_matrix, dtype=np.float32)
            self.assertEqual(candidates, self._nearest(image, query[0], 5))

    def test_faiss_files_beside_the_catalogue_are_not_loaded(self) -> None:
        import faiss

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = faiss.IndexFlatIP(8)
            index.add(np.ones((60, 8), dtype=np.float32))
            faiss.write_index(index, str(root / "catalogue_image.faiss"))
            faiss.write_index(index, str(root / "catalogue_desc.faiss"))

            engine = self._engine(root)

            self.assertFalse(hasattr(engine, "image_index"))
            self.assertFalse(hasattr(engine.vector_store, "image_index"))
