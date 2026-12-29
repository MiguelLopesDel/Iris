"""The owner corrects who is who, and grouping learns from it.

Hand-made choices outlive grouping: a face put on a person stays there, a face
refused for a person never goes back to them (even detected again), and a person
can be marked on a media where no face of theirs was detected.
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


def _meme(conn, name: str) -> int:
    media_id = insert_media(
        conn,
        "INSERT INTO media (arquivo, caminho, embedding, model_name, schema_version) VALUES (?,?,?,?,?)",
        (name, f"/{name}", _unit([1, 0, 0, 0]).tobytes(), "m", 4),
    )
    conn.commit()
    return media_id


def _face(conn, meme_id: int, emb: np.ndarray) -> int:
    cur = conn.execute(
        "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
        (meme_id, "[0,0,80,80]", 0.9, emb.astype(np.float32).tobytes(), "now"),
    )
    conn.commit()
    return int(cur.lastrowid)


def _person_of(conn, face_id: int):
    return conn.execute("SELECT person_id FROM faces WHERE id = ?", (face_id,)).fetchone()[0]


def test_a_refused_face_is_never_grouped_back_into_that_person(conn):
    alice = _unit([1, 0, 0])
    f1 = _face(conn, _meme(conn, "a.jpg"), alice)
    f2 = _face(conn, _meme(conn, "b.jpg"), _unit([0.95, 0.3, 0]))  # close enough to be grouped with her
    faces.cluster_faces(conn)
    person = _person_of(conn, f1)
    assert _person_of(conn, f2) == person

    faces.set_face_person(conn, f2, None)  # "não é essa pessoa"
    faces.cluster_faces(conn)
    assert _person_of(conn, f2) != person
    faces.cluster_faces(conn, recluster=True)
    assert _person_of(conn, f2) != _person_of(conn, f1)


def test_the_refusal_survives_the_face_being_detected_again(conn):
    meme = _meme(conn, "a.jpg")
    f1 = _face(conn, _meme(conn, "ref.jpg"), _unit([1, 0, 0]))
    f2 = _face(conn, meme, _unit([0.95, 0.3, 0]))
    faces.cluster_faces(conn)
    person = _person_of(conn, f1)
    faces.set_face_person(conn, f2, None)

    # "Analisar de novo" replaces the media's faces: a new row, same face.
    conn.execute("DELETE FROM faces WHERE id = ?", (f2,))
    again = _face(conn, meme, _unit([0.95, 0.3, 0]))
    faces.cluster_faces(conn)
    assert _person_of(conn, again) != person


def test_a_face_put_on_a_person_by_hand_survives_regrouping(conn):
    f1 = _face(conn, _meme(conn, "a.jpg"), _unit([1, 0, 0]))
    f2 = _face(conn, _meme(conn, "b.jpg"), _unit([0, 1, 0]))
    bia = faces.create_person(conn, "Bia")
    faces.set_face_person(conn, f1, bia)
    faces.set_face_person(conn, f2, bia)  # different-looking face, but the owner knows

    faces.cluster_faces(conn, recluster=True)

    assert _person_of(conn, f1) == bia and _person_of(conn, f2) == bia
    assert conn.execute("SELECT name FROM persons WHERE id = ?", (bia,)).fetchone()[0] == "Bia"
    confirmed = {r["id"]: r["confirmed"] for r in faces.get_media_faces(conn, 1)}
    assert confirmed == {f1: 1}


def test_moving_a_face_to_another_person_refuses_the_first(conn):
    _face(conn, _meme(conn, "a.jpg"), _unit([1, 0, 0]))
    f2 = _face(conn, _meme(conn, "b.jpg"), _unit([0.95, 0.3, 0]))
    faces.cluster_faces(conn)
    first = _person_of(conn, f2)
    other = faces.create_person(conn, "Carlos")
    faces.set_face_person(conn, f2, other)
    faces.set_face_person(conn, f2, None)  # and then: not Carlos either

    faces.cluster_faces(conn)
    assert _person_of(conn, f2) not in (first, other)


def test_a_person_can_be_marked_where_no_face_was_found(conn):
    seen = _meme(conn, "frente.jpg")
    behind = _meme(conn, "de-costas.jpg")
    bia = faces.create_person(conn, "Bia")
    faces.set_face_person(conn, _face(conn, seen, _unit([1, 0, 0])), bia)

    assert faces.add_person_media(conn, bia, [behind, seen, behind, 999]) == 1

    assert sorted(faces.get_person_meme_ids(conn, bia)) == [seen, behind]
    marked = faces.get_media_persons(conn, [behind])[behind]
    assert marked == [{"id": bia, "name": "Bia", "face_id": None, "marked": True}]
    listed = faces.list_persons(conn)[0]
    assert listed["media_count"] == 2


def test_someone_known_only_by_marks_is_a_person_too(conn):
    behind = _meme(conn, "de-costas.jpg")
    ana = faces.create_person(conn, "Ana")
    faces.add_person_media(conn, ana, [behind])
    faces.cluster_faces(conn, recluster=True)

    [person] = faces.list_persons(conn)
    assert person["id"] == ana and person["cover_face_id"] is None
    assert person["cover_media_id"] == behind


def test_removing_media_from_a_person_refuses_their_faces_and_drops_marks(conn):
    m1, m2, m3 = _meme(conn, "a.jpg"), _meme(conn, "b.jpg"), _meme(conn, "c.jpg")
    f1 = _face(conn, m1, _unit([1, 0, 0]))
    f2 = _face(conn, m2, _unit([0.95, 0.3, 0]))
    faces.cluster_faces(conn)
    person = _person_of(conn, f1)
    faces.add_person_media(conn, person, [m3])

    assert faces.remove_person_media(conn, person, [m2, m3]) == 2

    assert faces.get_person_meme_ids(conn, person) == [m1]
    faces.cluster_faces(conn)
    assert _person_of(conn, f2) != person


def test_merging_keeps_marks_and_refusals(conn):
    m1, m2, m3 = _meme(conn, "a.jpg"), _meme(conn, "b.jpg"), _meme(conn, "c.jpg")
    a = faces.create_person(conn, "A")
    faces.set_face_person(conn, _face(conn, m1, _unit([1, 0, 0])), a)
    b = faces.create_person(conn, "B")
    faces.add_person_media(conn, b, [m2])
    stranger = _face(conn, m3, _unit([0.95, 0.3, 0]))
    faces.set_face_person(conn, stranger, b)
    faces.set_face_person(conn, stranger, None)  # not B

    faces.merge_persons(conn, b, a)

    assert sorted(faces.get_person_meme_ids(conn, a)) == [m1, m2]
    faces.cluster_faces(conn)
    assert _person_of(conn, stranger) != a


def test_merging_into_a_person_who_is_gone_changes_nothing(conn):
    media = _meme(conn, "a.jpg")
    a = faces.create_person(conn, "A")
    face = _face(conn, media, _unit([1, 0, 0]))
    faces.set_face_person(conn, face, a)

    with pytest.raises(ValueError):
        faces.merge_persons(conn, a, 999)

    assert _person_of(conn, face) == a
    assert [(p["id"], p["name"]) for p in faces.list_persons(conn)] == [(a, "A")]


@pytest.mark.parametrize(("source", "target", "kept"), [("A", "", "A"), ("A", "B", "B"), ("", "B", "B")])
def test_merging_never_loses_the_only_name(conn, source: str, target: str, kept: str):
    people = []
    for number, name in enumerate((source, target)):
        person = faces.create_person(conn, name)
        faces.set_face_person(conn, _face(conn, _meme(conn, f"{number}.jpg"), _unit([1, number, 0])), person)
        people.append(person)
    faces.merge_persons(conn, *people)
    assert [(p["id"], p["name"]) for p in faces.list_persons(conn)] == [(people[1], kept)]


def test_deleting_a_person_forgets_their_marks(conn):
    m1 = _meme(conn, "a.jpg")
    ana = faces.create_person(conn, "Ana")
    faces.add_person_media(conn, ana, [m1])
    faces.delete_person(conn, ana)
    assert conn.execute("SELECT COUNT(*) FROM person_media").fetchone()[0] == 0
    assert faces.get_media_persons(conn, [m1]) == {}
