"""Grouping new faces does not reread every face of the library.

Each person keeps the sum of their face embeddings (``persons.embedding_sum``);
triggers clear it whenever one of their faces joins, leaves or changes, and the
next grouping recomputes only those people.
"""
from __future__ import annotations

import sqlite3

import numpy as np
import pytest

from core.catalog.indexer_db import init_db
from core.features import faces
from tests.catalog import insert_media


def _unit(vec: list[float]) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32)
    return arr / np.linalg.norm(arr)


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "faces.db")
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _face(conn, emb: np.ndarray) -> int:
    media_id = insert_media(
        conn,
        "INSERT INTO media (arquivo, caminho, embedding, model_name, schema_version) VALUES (?,?,?,?,?)",
        ("IMG_0001.jpg", "/IMG_0001.jpg", _unit([1, 0, 0, 0]).tobytes(), "m", 4),
    )
    cur = conn.execute(
        "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
        (media_id, "[0,0,80,80]", 0.9, emb.astype(np.float32).tobytes(), "now"),
    )
    conn.commit()
    return int(cur.lastrowid)


def _person_of(conn, face_id: int):
    return conn.execute("SELECT person_id FROM faces WHERE id = ?", (face_id,)).fetchone()[0]


def _stored_sums(conn) -> dict[int, np.ndarray]:
    return {
        int(pid): np.frombuffer(blob, dtype=np.float32)
        for pid, blob in conn.execute("SELECT id, embedding_sum FROM persons")
    }


def _sums_of_faces(conn) -> dict[int, np.ndarray]:
    out: dict[int, np.ndarray] = {}
    for pid, blob in conn.execute("SELECT person_id, embedding FROM faces WHERE person_id IS NOT NULL"):
        vec = np.frombuffer(blob, dtype=np.float32)
        out[pid] = out[pid] + vec if pid in out else vec.copy()
    return out


def test_each_person_keeps_the_sum_of_their_faces(conn):
    for vec in ([1, 0, 0], [0.95, 0.3, 0], [0, 1, 0], [0.1, 0.99, 0], [0, 0, 1]):
        _face(conn, _unit(vec))
    faces.cluster_faces(conn)

    stored, actual = _stored_sums(conn), _sums_of_faces(conn)
    assert stored.keys() == actual.keys() and len(stored) == 3
    for pid, vsum in actual.items():
        np.testing.assert_allclose(stored[pid], vsum, rtol=1e-6)


def test_a_library_grouped_before_the_sums_existed_gets_them(conn):
    for vec in ([1, 0, 0], [0.95, 0.3, 0], [0, 1, 0]):
        _face(conn, _unit(vec))
    faces.cluster_faces(conn)
    conn.execute("UPDATE persons SET embedding_sum = NULL")
    conn.commit()

    assert faces.cluster_faces(conn)["assigned"] == 0
    stored = _stored_sums(conn)
    for pid, vsum in _sums_of_faces(conn).items():
        np.testing.assert_allclose(stored[pid], vsum, rtol=1e-6)


def test_grouping_uses_the_stored_sum_instead_of_rereading_the_faces(conn):
    first = _face(conn, _unit([1, 0, 0]))
    faces.cluster_faces(conn)
    person = _person_of(conn, first)
    # A sum that disagrees with the person's faces: only grouping that trusts
    # it puts a face looking like the stored sum on this person.
    conn.execute(
        "UPDATE persons SET embedding_sum = ? WHERE id = ?", (_unit([0, 1, 0]).tobytes(), person)
    )
    conn.commit()

    new = _face(conn, _unit([0, 1, 0]))
    faces.cluster_faces(conn)
    assert _person_of(conn, new) == person


def test_a_face_removed_elsewhere_no_longer_counts_for_the_person(conn):
    kept = _face(conn, _unit([0.6, 0.8, 0]))
    gone = _face(conn, _unit([1, 0, 0]))
    faces.cluster_faces(conn)
    person = _person_of(conn, kept)
    assert _person_of(conn, gone) == person

    # Re-analysis and media deletion remove face rows without going through grouping.
    conn.execute("DELETE FROM faces WHERE id = ?", (gone,))
    conn.commit()

    # Close to the old average face, far from the face that is left.
    new = _face(conn, _unit([1, -0.3, 0]))
    faces.cluster_faces(conn)
    assert _person_of(conn, new) != person
    np.testing.assert_allclose(_stored_sums(conn)[person], _unit([0.6, 0.8, 0]), rtol=1e-6)


def test_a_face_moved_by_hand_moves_its_weight_too(conn):
    alice_face = _face(conn, _unit([1, 0, 0]))
    bob_face = _face(conn, _unit([0, 1, 0]))
    faces.cluster_faces(conn)
    alice, bob = _person_of(conn, alice_face), _person_of(conn, bob_face)
    stray = _face(conn, _unit([0.9, 0.44, 0]))
    faces.cluster_faces(conn)
    assert _person_of(conn, stray) == alice

    faces.set_face_person(conn, stray, bob)
    faces.cluster_faces(conn)

    stored = _stored_sums(conn)
    np.testing.assert_allclose(stored[alice], _unit([1, 0, 0]), rtol=1e-6)
    np.testing.assert_allclose(stored[bob], _unit([0, 1, 0]) + _unit([0.9, 0.44, 0]), rtol=1e-6)


def test_a_person_whose_faces_all_went_away_is_dropped_at_the_next_grouping(conn):
    lone = _face(conn, _unit([0, 0, 1]))
    _face(conn, _unit([1, 0, 0]))
    faces.cluster_faces(conn)
    person = _person_of(conn, lone)

    conn.execute("DELETE FROM faces WHERE id = ?", (lone,))
    conn.commit()
    faces.cluster_faces(conn)

    assert conn.execute("SELECT 1 FROM persons WHERE id = ?", (person,)).fetchone() is None
    assert faces._count_persons(conn) == 1
