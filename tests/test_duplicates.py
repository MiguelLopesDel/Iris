from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import faiss
import numpy as np

from core.features.duplicates import (
    DuplicateGroup,
    DuplicateItem,
    _merge_by_best_pair,
    find_duplicate_groups,
)
from core.search.search_engine import IrisEngine
from tests.catalog import insert_media, vectors_table


def make_duplicate_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE media (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            arquivo TEXT UNIQUE,
            caminho TEXT,
            texto_extraido TEXT,
            descricao_ia TEXT,
            tags TEXT,
            content_hash TEXT
        )
        """
    )
    vectors_table(conn)
    rows = [
        ("a.jpg", "hash-a", np.array([1.0, 0.0, 0.0], dtype=np.float32)),
        ("b.jpg", "hash-b", np.array([0.999, 0.02, 0.0], dtype=np.float32)),
        ("c.jpg", "hash-c", np.array([0.0, 1.0, 0.0], dtype=np.float32)),
        ("d.jpg", "hash-c", np.array([0.0, 0.95, 0.05], dtype=np.float32)),
    ]
    for name, content_hash, embedding in rows:
        insert_media(conn,
            """
            INSERT INTO media (
                arquivo, caminho, texto_extraido, descricao_ia, tags,
                content_hash, embedding, desc_embedding
            )
            VALUES (?, ?, '', '', '', ?, ?, ?)
            """,
            (name, name, content_hash, embedding.tobytes(), embedding.tobytes()),
        )
    conn.commit()
    conn.close()


class DuplicateTests(unittest.TestCase):
    def test_duplicates_are_grouped_by_identity_not_by_resemblance(self) -> None:
        """c/d share a content hash; a/b only have close embeddings.

        Embedding closeness is not identity: CLIP scores two photographs of the
        same kind of thing as high as two copies of one photograph, and
        union-find then spreads that along chains. Measured on the real
        catalogue, chaining embedding edges grew the largest group from 8
        members to 23 and left 22% of multi-item components holding a pair as
        far apart as 0.574.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "media.db"
            make_duplicate_db(db_path)
            engine = IrisEngine(db_path=db_path, load_model=False)

            groups = find_duplicate_groups(engine, threshold=0.98, max_neighbors=2, require_existing_files=False)
            grouped_files = [sorted(item.arquivo for item in group.items) for group in groups]

            self.assertIn(["c.jpg", "d.jpg"], grouped_files)
            self.assertNotIn(["a.jpg", "b.jpg"], grouped_files)

    def test_resemblance_is_reported_as_pairs_instead(self) -> None:
        """What the duplicate finder drops is still shown, as what it is."""
        from core.features.duplicates import find_similar_pairs

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "media.db"
            make_duplicate_db(db_path)
            engine = IrisEngine(db_path=db_path, load_model=False)

            pairs = find_similar_pairs(engine, threshold=0.98, require_existing_files=False)
            names = {tuple(sorted((pair.left_arquivo, pair.right_arquivo))) for pair in pairs}

            self.assertIn(("a.jpg", "b.jpg"), names)
            # Already explained by an identical content hash, so not repeated here.
            self.assertNotIn(("c.jpg", "d.jpg"), names)

    def test_embedding_grouping_remains_available_for_measurement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "media.db"
            make_duplicate_db(db_path)
            engine = IrisEngine(db_path=db_path, load_model=False)

            groups = find_duplicate_groups(
                engine, threshold=0.98, max_neighbors=2,
                require_existing_files=False, include_embedding_similarity=True,
            )
            grouped_files = [sorted(item.arquivo for item in group.items) for group in groups]

            self.assertIn(["a.jpg", "b.jpg"], grouped_files)


def _group(*items: DuplicateItem) -> DuplicateGroup:
    return DuplicateGroup(group_id=0, kind="exact_or_visual", score=1.0, items=list(items))


def _item(index: int, name: str) -> DuplicateItem:
    return DuplicateItem(index=index, arquivo=name, resolved_path=name, score_to_anchor=1.0)


class BestPairMergeTests(unittest.TestCase):
    """Two clusters whose centroids are far apart but which share a near-identical
    cross-cluster item pair must be merged — the case the top-k FAISS window misses."""

    def _matrix(self) -> np.ndarray:
        # A,C anchor opposite subspaces; B and D point the same way (a duplicate pair).
        m = np.array(
            [
                [1.0, 0.0, 0.0, 0.0],  # 0 A
                [0.0, 1.0, 0.0, 0.0],  # 1 B
                [0.0, 0.0, 0.0, 1.0],  # 2 C
                [0.0, 1.0, 0.0, 0.0],  # 3 D == B direction
            ],
            dtype=np.float32,
        )
        faiss.normalize_L2(m)
        return m

    def test_merges_groups_sharing_a_close_cross_pair(self) -> None:
        matrix = self._matrix()
        groups = [
            _group(_item(0, "a.jpg"), _item(1, "b.jpg")),
            _group(_item(2, "c.jpg"), _item(3, "d.jpg")),
        ]
        merged = _merge_by_best_pair(groups, matrix, threshold=0.98)
        self.assertEqual(len(merged), 1)
        names = sorted(it.arquivo for it in merged[0].items)
        self.assertEqual(names, ["a.jpg", "b.jpg", "c.jpg", "d.jpg"])

    def test_keeps_groups_without_a_close_cross_pair(self) -> None:
        matrix = self._matrix()
        # D now points away from B, so no cross-group pair clears the threshold.
        matrix[3] = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)
        faiss.normalize_L2(matrix)
        groups = [
            _group(_item(0, "a.jpg"), _item(1, "b.jpg")),
            _group(_item(2, "c.jpg"), _item(3, "d.jpg")),
        ]
        merged = _merge_by_best_pair(groups, matrix, threshold=0.98)
        self.assertEqual(len(merged), 2)

    def test_never_bridges_different_media_types(self) -> None:
        matrix = self._matrix()  # item 1 and item 3 are identical direction
        groups = [
            _group(_item(0, "a.jpg"), _item(1, "b.jpg")),
            _group(_item(2, "c.mp4"), _item(3, "d.mp4")),
        ]
        merged = _merge_by_best_pair(groups, matrix, threshold=0.98)
        self.assertEqual(len(merged), 2)


if __name__ == "__main__":
    unittest.main()


def _make_db(path: Path, rows: list[tuple[str, str, list[float]]]) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE media (id INTEGER PRIMARY KEY AUTOINCREMENT, arquivo TEXT UNIQUE,"
        " caminho TEXT, texto_extraido TEXT, descricao_ia TEXT, tags TEXT,"
        " content_hash TEXT)"
    )
    vectors_table(conn)
    for name, content_hash, vector in rows:
        blob = np.array(vector, dtype=np.float32).tobytes()
        insert_media(conn,
            "INSERT INTO media (arquivo, caminho, texto_extraido, descricao_ia, tags,"
            " content_hash, embedding, desc_embedding) VALUES (?, ?, '', '', '', ?, ?, ?)",
            (name, name, content_hash, blob, blob),
        )
    conn.commit()
    conn.close()


class IdentityOnlyMergeTests(unittest.TestCase):
    """Groups formed by identity are not joined afterwards by resemblance."""

    def _groups(self, rows):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "media.db"
            _make_db(db_path, rows)
            engine = IrisEngine(db_path=db_path, load_model=False)
            groups = find_duplicate_groups(engine, require_existing_files=False)
            return sorted(sorted(item.arquivo for item in group.items) for group in groups)

    def test_unrelated_audio_groups_stay_apart(self) -> None:
        """Every audio-only group used to be merged into one, whatever it held."""
        groups = self._groups([
            ("song1.mp3", "hash-1", [1.0, 0.0, 0.0]),
            ("song1-copy.mp3", "hash-1", [1.0, 0.0, 0.0]),
            ("song2.mp3", "hash-2", [0.0, 1.0, 0.0]),
            ("song2-copy.mp3", "hash-2", [0.0, 1.0, 0.0]),
        ])

        self.assertEqual(
            groups, [["song1-copy.mp3", "song1.mp3"], ["song2-copy.mp3", "song2.mp3"]]
        )

    def test_similar_looking_groups_are_not_joined_by_default(self) -> None:
        groups = self._groups([
            ("a.jpg", "hash-a", [1.0, 0.0, 0.0]),
            ("a-copy.jpg", "hash-a", [1.0, 0.0, 0.0]),
            ("b.jpg", "hash-b", [0.999, 0.02, 0.0]),
            ("b-copy.jpg", "hash-b", [0.999, 0.02, 0.0]),
        ])

        self.assertEqual(groups, [["a-copy.jpg", "a.jpg"], ["b-copy.jpg", "b.jpg"]])

    def test_each_member_of_a_group_carries_its_own_id(self) -> None:
        """Ids with gaps, as after photos left: a position does not give the id."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "media.db"
            _make_db(db_path, [
                ("gone.jpg", "hash-x", [0.0, 0.0, 1.0]),
                ("a.jpg", "hash-a", [1.0, 0.0, 0.0]),
                ("a-copy.jpg", "hash-a", [1.0, 0.0, 0.0]),
            ])
            conn = sqlite3.connect(db_path)
            conn.execute("DELETE FROM media WHERE arquivo = 'gone.jpg'")
            conn.commit()
            conn.close()
            engine = IrisEngine(db_path=db_path, load_model=False)
            [group] = find_duplicate_groups(engine, require_existing_files=False)
            self.assertEqual(
                {item.arquivo: item.db_id for item in group.items}, {"a.jpg": 2, "a-copy.jpg": 3}
            )
