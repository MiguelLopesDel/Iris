"""Testes do pipeline facial — detecção/extração, agrupamento e busca por pessoa.

O detector InsightFace é substituído por um fake injetado via ``faces.set_detector``,
então nada baixa modelos nem precisa de onnxruntime no CI.
"""
from __future__ import annotations

import sqlite3

import numpy as np
import pytest
from PIL import Image

from core.catalog.indexer_db import init_db
from core.features import faces
from tests.catalog import insert_media


def _unit(vec: list[float]) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32)
    return arr / np.linalg.norm(arr)


class FakeDetector:
    """Detector determinístico: mapeia ``id(image)`` → lista de (embedding, bbox, score)."""

    def __init__(self, mapping: dict):
        self.mapping = mapping

    def detect(self, image: Image.Image) -> list[faces.DetectedFace]:
        out = []
        for emb, bbox, score in self.mapping.get(id(image), []):
            out.append(
                faces.DetectedFace(
                    bbox=list(bbox),
                    det_score=score,
                    embedding=faces._normalize(np.asarray(emb, dtype=np.float32)),
                    thumbnail=b"\xff\xd8\xff",  # JPEG mágico mínimo (suficiente p/ testes)
                )
            )
        return out


@pytest.fixture(autouse=True)
def _reset_detector():
    yield
    faces.set_detector(None)


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "faces.db")
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def _add_meme(conn: sqlite3.Connection, arquivo: str) -> int:
    emb = _unit([1.0, 0.0, 0.0, 0.0]).tobytes()
    media_id = insert_media(
        conn,
        "INSERT INTO media (arquivo, caminho, embedding, model_name, schema_version)"
        " VALUES (?,?,?,?,?)",
        (arquivo, f"/{arquivo}", emb, "m", 4),
    )
    conn.commit()
    return media_id


def test_schema_tables_created(conn):
    assert faces.has_face_tables(conn)


def test_extract_dedups_same_face_across_frames(conn):
    meme_id = _add_meme(conn, "video.mp4")
    a = _unit([1.0, 0.0, 0.0])
    b = _unit([0.0, 1.0, 0.0])
    img1, img2, img3 = Image.new("RGB", (10, 10)), Image.new("RGB", (10, 10)), Image.new("RGB", (10, 10))
    # img1/img2 trazem o MESMO rosto (a); img3 traz outro rosto (b).
    faces.set_detector(
        FakeDetector(
            {
                id(img1): [(a, (0, 0, 80, 80), 0.99)],
                id(img2): [(a, (1, 1, 80, 80), 0.95)],
                id(img3): [(b, (0, 0, 80, 80), 0.90)],
            }
        )
    )
    n = faces.extract_faces_for_record(
        conn, meme_id, [img1, img2, img3], frame_times=[0.0, 1.0, 2.0]
    )
    assert n == 2  # o rosto repetido foi deduplicado
    rows = conn.execute("SELECT COUNT(*) FROM faces WHERE meme_id = ?", (meme_id,)).fetchone()[0]
    assert rows == 2


def test_cluster_groups_into_persons(conn):
    # Dois clusters bem separados → duas pessoas.
    p1a, p1b = _unit([1.0, 0.0, 0.0]), _unit([0.97, 0.05, 0.0])
    p2a, p2b = _unit([0.0, 1.0, 0.0]), _unit([0.02, 0.99, 0.0])
    for emb in (p1a, p1b, p2a, p2b):
        mid = _add_meme(conn, "x.jpg")
        conn.execute(
            "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at)"
            " VALUES (?,?,?,?,?)",
            (mid, "[0,0,80,80]", 0.9, emb.astype(np.float32).tobytes(), "now"),
        )
    conn.commit()

    stats = faces.cluster_faces(conn, threshold=0.5)
    assert stats["persons"] == 2
    assert stats["assigned"] == 4
    persons = faces.list_persons(conn)
    assert len(persons) == 2
    assert all(p["face_count"] == 2 for p in persons)


def test_cluster_is_incremental(conn):
    base = _unit([1.0, 0.0, 0.0])
    mid = _add_meme(conn, "a.jpg")
    conn.execute(
        "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
        (mid, "[0,0,80,80]", 0.9, base.astype(np.float32).tobytes(), "now"),
    )
    conn.commit()
    faces.cluster_faces(conn, threshold=0.5)
    assert faces._count_persons(conn) == 1

    # Novo rosto parecido entra na MESMA pessoa (sem criar outra).
    near = _unit([0.96, 0.08, 0.0])
    mid2 = _add_meme(conn, "b.jpg")
    conn.execute(
        "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
        (mid2, "[0,0,80,80]", 0.9, near.astype(np.float32).tobytes(), "now"),
    )
    conn.commit()
    faces.cluster_faces(conn, threshold=0.5)
    assert faces._count_persons(conn) == 1


def test_rename_merge_delete_person(conn):
    for emb in (_unit([1, 0, 0]), _unit([0, 1, 0])):
        mid = _add_meme(conn, "x.jpg")
        conn.execute(
            "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
            (mid, "[0,0,80,80]", 0.9, emb.astype(np.float32).tobytes(), "now"),
        )
    conn.commit()
    faces.cluster_faces(conn, threshold=0.5)
    persons = faces.list_persons(conn)
    assert len(persons) == 2

    faces.rename_person(conn, persons[0]["id"], "Alice")
    assert any(p["name"] == "Alice" for p in faces.list_persons(conn))

    faces.merge_persons(conn, persons[1]["id"], persons[0]["id"])
    assert faces._count_persons(conn) == 1

    faces.delete_person(conn, persons[0]["id"])
    assert faces._count_persons(conn) == 0
    # Os rostos continuam no catálogo, apenas sem pessoa.
    assert conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0] == 2


def test_embed_query_face_picks_largest(conn):
    big = _unit([1.0, 0.0, 0.0])
    small = _unit([0.0, 1.0, 0.0])
    img = Image.new("RGB", (10, 10))
    faces.set_detector(
        FakeDetector(
            {
                id(img): [
                    (small, (0, 0, 50, 50), 0.99),  # área 2500
                    (big, (0, 0, 90, 90), 0.80),    # área 8100 (maior)
                ]
            }
        )
    )
    emb = faces.embed_query_face(img)
    assert emb is not None
    assert float(np.dot(emb, big)) > 0.99


def test_embed_query_face_none_when_no_face(conn):
    img = Image.new("RGB", (10, 10))
    faces.set_detector(FakeDetector({}))
    assert faces.embed_query_face(img) is None


def test_search_face_aggregates_by_media(tmp_path):
    from core.search.search_engine import IrisEngine

    db = tmp_path / "search.db"
    conn = init_db(db)
    target = _unit([1.0, 0.0, 0.0])
    other = _unit([0.0, 1.0, 0.0])
    # meme 1: contém o alvo (2 rostos); meme 2: só outra pessoa.
    m1 = _add_meme(conn, "alvo.jpg")
    m2 = _add_meme(conn, "outro.jpg")
    for mid, emb in [(m1, target), (m1, other), (m2, other)]:
        conn.execute(
            "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
            (mid, "[0,0,80,80]", 0.9, emb.astype(np.float32).tobytes(), "now"),
        )
    conn.commit()
    conn.close()

    engine = IrisEngine(db_path=str(db), load_model=False)
    results = engine.search_face(target, top_k=10)
    assert results, "deveria encontrar a mídia com o alvo"
    assert results[0].index == 0  # meme 1 (primeiro registro) tem o melhor rosto
    assert results[0].score > 0.99


def test_search_face_by_record_uses_gallery_item(tmp_path):
    from core.search.search_engine import IrisEngine

    db = tmp_path / "byrecord.db"
    conn = init_db(db)
    target = _unit([1.0, 0.0, 0.0])
    other = _unit([0.0, 1.0, 0.0])
    m1 = _add_meme(conn, "ref.jpg")     # referência: contém o alvo
    m2 = _add_meme(conn, "match.jpg")   # outra mídia com o alvo
    m3 = _add_meme(conn, "nao.jpg")     # pessoa diferente
    for mid, emb in [(m1, target), (m2, target), (m3, other)]:
        conn.execute(
            "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
            (mid, "[0,0,80,80]", 0.9, emb.astype(np.float32).tobytes(), "now"),
        )
    conn.commit()
    conn.close()

    engine = IrisEngine(db_path=str(db), load_model=False)
    # Usa o item 0 (ref.jpg) da galeria como referência → acha ref + match (não "nao").
    results = engine.search_face_by_record(0, top_k=10)
    assert results is not None
    found = {r.index for r in results}
    assert {0, 1} <= found
    assert 2 not in found


def test_search_face_by_record_none_without_face(tmp_path):
    from core.search.search_engine import IrisEngine

    db = tmp_path / "noface.db"
    conn = init_db(db)
    _add_meme(conn, "sem_rosto.jpg")  # nenhum rosto inserido
    conn.commit()
    conn.close()

    engine = IrisEngine(db_path=str(db), load_model=False)
    assert engine.search_face_by_record(0) is None


def _add_face(conn: sqlite3.Connection, meme_id: int, emb: np.ndarray, det_score: float = 0.9) -> int:
    cur = conn.execute(
        "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
        (meme_id, "[0,0,80,80]", det_score, emb.astype(np.float32).tobytes(), "now"),
    )
    conn.commit()
    return int(cur.lastrowid)


def test_set_face_person_assign_and_unassign(conn):
    mid = _add_meme(conn, "x.jpg")
    fid = _add_face(conn, mid, _unit([1, 0, 0]))
    pid = faces.create_person(conn, "Alice")

    faces.set_face_person(conn, fid, pid)
    assert conn.execute("SELECT person_id FROM faces WHERE id = ?", (fid,)).fetchone()[0] == pid
    # Cover was refreshed to the assigned face.
    assert conn.execute("SELECT cover_face_id FROM persons WHERE id = ?", (pid,)).fetchone()[0] == fid

    # Unassign → the now-empty person is garbage-collected (same as merge/cluster).
    faces.set_face_person(conn, fid, None)
    assert conn.execute("SELECT person_id FROM faces WHERE id = ?", (fid,)).fetchone()[0] is None
    assert faces._count_persons(conn) == 0


def test_set_face_person_reassign_moves_between_persons(conn):
    m1, m2 = _add_meme(conn, "a.jpg"), _add_meme(conn, "b.jpg")
    f1 = _add_face(conn, m1, _unit([1, 0, 0]))
    f2 = _add_face(conn, m2, _unit([0, 1, 0]))
    faces.cluster_faces(conn, threshold=0.5)
    persons = faces.list_persons(conn)
    assert len(persons) == 2
    target = next(p["id"] for p in persons if p["cover_face_id"] == f1)

    faces.set_face_person(conn, f2, target)
    assert faces._count_persons(conn) == 1  # the emptied person was removed
    remaining = faces.list_persons(conn)[0]
    assert remaining["id"] == target
    assert remaining["face_count"] == 2


def test_set_face_person_validates_ids(conn):
    with pytest.raises(ValueError):
        faces.set_face_person(conn, 999, None)
    mid = _add_meme(conn, "x.jpg")
    fid = _add_face(conn, mid, _unit([1, 0, 0]))
    with pytest.raises(ValueError):
        faces.set_face_person(conn, fid, 999)


def test_create_person_trims_name(conn):
    pid = faces.create_person(conn, "  Bia  ")
    assert conn.execute("SELECT name FROM persons WHERE id = ?", (pid,)).fetchone()[0] == "Bia"
    anon = faces.create_person(conn, "   ")
    assert conn.execute("SELECT name FROM persons WHERE id = ?", (anon,)).fetchone()[0] is None


def test_get_media_persons_bulk(conn):
    m1, m2, m3 = _add_meme(conn, "a.jpg"), _add_meme(conn, "b.jpg"), _add_meme(conn, "c.jpg")
    # Assign right after creating: empty persons are GC'd on the next assignment.
    alice = faces.create_person(conn, "Alice")
    faces.set_face_person(conn, _add_face(conn, m1, _unit([1, 0, 0])), alice)
    bob = faces.create_person(conn, "Bob")
    faces.set_face_person(conn, _add_face(conn, m1, _unit([0, 1, 0])), bob)
    faces.set_face_person(conn, _add_face(conn, m2, _unit([0.9, 0.1, 0])), alice)
    _add_face(conn, m3, _unit([0, 0, 1]))  # face without person → not listed

    mapping = faces.get_media_persons(conn, [m1, m2, m3, 12345])
    assert [p["name"] for p in mapping[m1]] == ["Alice", "Bob"]
    assert [p["name"] for p in mapping[m2]] == ["Alice"]
    assert m3 not in mapping
    assert 12345 not in mapping
    assert faces.get_media_persons(conn, []) == {}


def test_each_person_in_a_media_comes_with_their_clearest_face_there(conn):
    # The viewer shows who appears with /api/faces/{face_id}/thumb.
    m1, m2 = _add_meme(conn, "a.jpg"), _add_meme(conn, "b.jpg")
    alice = faces.create_person(conn, "Alice")
    blurry = _add_face(conn, m1, _unit([1, 0, 0]), det_score=0.55)
    faces.set_face_person(conn, blurry, alice)
    clear = _add_face(conn, m1, _unit([0.95, 0.05, 0]), det_score=0.98)
    faces.set_face_person(conn, clear, alice)
    elsewhere = _add_face(conn, m2, _unit([0.9, 0.1, 0]), det_score=0.99)
    faces.set_face_person(conn, elsewhere, alice)

    mapping = faces.get_media_persons(conn, [m1, m2])

    assert mapping[m1] == [{"id": alice, "name": "Alice", "face_id": clear, "marked": False}]
    assert mapping[m2] == [{"id": alice, "name": "Alice", "face_id": elsewhere, "marked": False}]


def test_get_person_media(tmp_path):
    from core.search.search_engine import IrisEngine

    db = tmp_path / "person.db"
    conn = init_db(db)
    a = _unit([1.0, 0.0, 0.0])
    m1 = _add_meme(conn, "a.jpg")
    conn.execute(
        "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
        (m1, "[0,0,80,80]", 0.9, a.astype(np.float32).tobytes(), "now"),
    )
    conn.commit()
    faces.cluster_faces(conn, threshold=0.5)
    person_id = faces.list_persons(conn)[0]["id"]
    conn.close()

    engine = IrisEngine(db_path=str(db), load_model=False)
    results = engine.get_person_media(person_id)
    assert len(results) == 1
    assert results[0].index == 0


def test_a_person_in_hundreds_of_photos_is_listed_whole_when_asked(tmp_path):
    from core.search.search_engine import IrisEngine

    db = tmp_path / "person.db"
    conn = init_db(db)
    vec = _unit([1.0, 0.0, 0.0]).astype(np.float32).tobytes()
    for i in range(620):
        conn.execute(
            "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
            (_add_meme(conn, f"{i}.jpg"), "[0,0,80,80]", 0.9, vec, "now"),
        )
    conn.commit()
    faces.cluster_faces(conn, threshold=0.5)
    person_id = faces.list_persons(conn)[0]["id"]
    conn.close()

    engine = IrisEngine(db_path=str(db), load_model=False)
    assert len(engine.get_person_media(person_id)) == 500
    assert len({r.index for r in engine.get_person_media(person_id, 5000, light=True)}) == 620


def test_avatar_sized_and_doubtful_faces_are_not_kept(conn):
    """Chat and comment screenshots are full of 16-30 px avatars, each of which
    used to become a one-photo "person"."""
    meme_id = _add_meme(conn, "print.png")
    img = Image.new("RGB", (10, 10))
    faces.set_detector(FakeDetector({id(img): [
        (_unit([1.0, 0.0, 0.0]), (0, 0, 24, 24), 0.95),   # avatar
        (_unit([0.0, 1.0, 0.0]), (0, 0, 120, 120), 0.55),  # doubtful detection
        (_unit([0.0, 0.0, 1.0]), (0, 0, 120, 120), 0.90),  # a face
    ]}))

    assert faces.extract_faces_for_record(conn, meme_id, [img]) == 1


def test_small_faces_already_stored_do_not_become_new_people(conn):
    mid = _add_meme(conn, "old.png")
    conn.execute(
        "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?,?,?,?,?)",
        (mid, "[0,0,20,20]", 0.9, _unit([1.0, 0.0, 0.0]).astype(np.float32).tobytes(), "now"),
    )
    conn.commit()

    assert faces.cluster_faces(conn, threshold=0.5)["assigned"] == 0


def test_people_seen_once_and_unnamed_are_left_out_unless_asked_for(conn):
    once, twice, named = _unit([1, 0, 0]), _unit([0, 1, 0]), _unit([0, 0, 1])
    for emb, media in ((once, 1), (twice, 2), (named, 1)):
        for _ in range(media):
            _add_face(conn, _add_meme(conn, "x.jpg"), emb)
    faces.cluster_faces(conn, threshold=0.5)
    named_id = next(p["id"] for p in faces.list_persons(conn) if p["media_count"] == 1
                    and p["cover_face_id"] == conn.execute("SELECT MAX(id) FROM faces").fetchone()[0])
    faces.rename_person(conn, named_id, "Alice")

    shown = faces.list_persons(conn, include_single=False)

    assert sorted(p["media_count"] for p in shown) == [1, 2]
    assert any(p["name"] == "Alice" for p in shown)
    assert len(faces.list_persons(conn)) == 3


def test_the_face_index_reads_only_new_faces_and_drops_gone_ones(tmp_path):
    from core.search.search_engine import IrisEngine

    db = tmp_path / "search.db"
    conn = init_db(db)
    alice, bob, carol = _unit([1.0, 0.0, 0.0]), _unit([0.0, 1.0, 0.0]), _unit([0.0, 0.0, 1.0])
    m1, m2, m3 = (_add_meme(conn, name) for name in ("IMG_0001.jpg", "IMG_0002.jpg", "IMG_0003.jpg"))
    gone = _add_face(conn, m1, alice)
    _add_face(conn, m2, bob)
    engine = IrisEngine(db_path=str(db), load_model=False)
    assert [r.index for r in engine.search_face(alice, top_k=5)] == [0]

    # Grouping moves faces between people: the index stays as it is.
    faces.cluster_faces(conn, threshold=0.5)
    engine.catch_up()
    seen: list[str] = []
    engine.db.get_connection().set_trace_callback(seen.append)
    engine.search_face(bob, top_k=5)
    assert not [sql for sql in seen if "embedding FROM faces" in sql]

    # A face found again replaces its row; a new face comes in.
    conn.execute("DELETE FROM faces WHERE id = ?", (gone,))
    _add_face(conn, m3, carol)
    engine.catch_up()
    seen.clear()
    assert engine.search_face(alice, top_k=5) == []
    assert [r.index for r in engine.search_face(carol, top_k=5)] == [2]
    # One read, of the one new face.
    reads = [sql for sql in seen if "embedding FROM faces WHERE id IN" in sql]
    assert len(reads) == 1 and "," not in reads[0].split("IN (")[1].split(")")[0]
    assert engine._face_index.ntotal == 2
    fresh = IrisEngine(db_path=str(db), load_model=False)
    fresh.search_face(alice, top_k=5)
    assert sorted(fresh._face_meme_ids) == sorted(engine._face_meme_ids)
    conn.close()


def test_the_person_list_counts_media_from_the_index_without_reading_faces(conn):
    alice = faces.create_person(conn, "Alice")
    conn.execute("INSERT INTO persons (name, created_at, updated_at) VALUES (NULL, 'now', 'now')")
    stranger = conn.execute("SELECT MAX(id) FROM persons").fetchone()[0]
    first, second, third = (_add_meme(conn, f"{n}.jpg") for n in ("a", "b", "c"))
    for media_id, person in ((first, alice), (first, alice), (second, alice), (third, stranger)):
        conn.execute(
            "INSERT INTO faces (meme_id, person_id, bbox, det_score, embedding, created_at)"
            " VALUES (?, ?, '', 0.9, ?, 'now')",
            (media_id, person, _unit([1.0, 0.0, 0.0]).astype(np.float32).tobytes()),
        )
    conn.execute(
        "INSERT INTO person_media (person_id, meme_id, created_at) VALUES (?, ?, 'now'), (?, ?, 'now')",
        (alice, second, alice, third),
    )
    conn.commit()

    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    people = faces.list_persons(conn)
    conn.set_trace_callback(None)

    # Two faces in one photo count once; a photo marked by hand counts too.
    assert [(p["id"], p["media_count"], p["face_count"]) for p in people] == [(alice, 3, 3), (stranger, 1, 1)]
    assert [p["id"] for p in faces.list_persons(conn, include_single=False)] == [alice]
    query = next(s for s in statements if "media_count" in s)  # traced with its values
    plan = " | ".join(row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + query))
    assert "SCAN faces" not in plan
    assert "SEARCH faces USING COVERING INDEX idx_faces_person_media" in plan


def test_letting_the_ai_models_go_releases_the_face_detector_but_not_an_injected_one():
    from core.ai.ai_pipeline import Pipeline

    faces.set_detector(faces.InsightFaceDetector())  # lazy: nothing is loaded here
    Pipeline().unload()
    assert faces._detector is None

    fake = object()
    faces.set_detector(fake)
    try:
        Pipeline().unload()
        assert faces._detector is fake
    finally:
        faces.set_detector(None)
