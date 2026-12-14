"""Face grouping has its own consent per account, on by default (ADR 0002, decision 5).

Faces are biometric data. Off, nothing of that account's is looked for or
grouped -- not on the server, not by a processing computer -- and the faces
and people found so far may be erased. On again, photos are looked at anew.
"""
from __future__ import annotations

import base64
import sqlite3
from pathlib import Path

import pytest

from core.ai import ai_jobs, ai_steps
from core.catalog.indexer_db import init_db
from core.features import faces
from tests.catalog import insert_media
from tests.test_ai_jobs import MODEL, _result, _vec, iris_ai_worker
from tests.test_ai_result_producers import _client, instance  # noqa: F401

FACE = _result()["faces"][0]


@pytest.fixture
def library(tmp_path: Path) -> sqlite3.Connection:
    conn = init_db(tmp_path / "library.db")
    for i, name in enumerate(["a.jpg", "b.jpg"]):
        insert_media(conn,
            "INSERT INTO media (arquivo, caminho, file_mtime, content_hash, embedding, embedding_dim, model_name)"
            " VALUES (?, ?, ?, ?, ?, 768, ?)",
            (name, f"/media/{name}", 1.7e9 + i, f"{i:064x}", base64.b64decode(_vec(i)), MODEL),
        )
    conn.commit()
    faces.create_face_tables(conn)
    return conn


def _person_with_face(conn) -> None:
    person = conn.execute("INSERT INTO persons (name, created_at, updated_at) VALUES ('Ana', '', '')").lastrowid
    conn.execute("INSERT INTO faces (meme_id, person_id, bbox, det_score, embedding, created_at)"
                 " VALUES (1, ?, '[0,0,9,9]', 0.9, ?, '')", (person, base64.b64decode(_vec(7, 512))))
    conn.commit()


def test_face_grouping_is_on_by_default_and_can_be_turned_off(library):
    assert faces.faces_allowed(library)

    faces.set_faces_allowed(library, False)
    assert not faces.faces_allowed(library)
    faces.set_faces_allowed(library, True)
    assert faces.faces_allowed(library)


def test_off_nothing_is_looked_for_on_the_server(library, monkeypatch):
    from PIL import Image

    from core.indexing import indexer

    ai_jobs.ensure_table(library)
    faces.set_faces_allowed(library, False)
    monkeypatch.setattr(faces, "extract_faces_for_record",
                        lambda *a, **k: pytest.fail("faces must not be looked for"))

    indexer._extract_faces_safe(library, 1, {"face_image": Image.new("RGB", (8, 8)), "path": "/a.jpg"}, "cpu")

    assert library.execute("SELECT COUNT(*) FROM ai_steps WHERE step = 'faces'").fetchone()[0] == 0


def test_off_nothing_is_grouped(library):
    library.execute("INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at)"
                    " VALUES (1, '[0,0,90,90]', 0.9, ?, '')", (base64.b64decode(_vec(7, 512)),))
    library.commit()
    faces.set_faces_allowed(library, False)

    faces.cluster_faces(library)

    assert library.execute("SELECT COUNT(*) FROM persons").fetchone()[0] == 0


def test_off_no_face_work_goes_to_processing_computers(library):
    assert len(ai_jobs.claim(library, "pc", 10, faces=True)) == 2
    library.execute("DELETE FROM ai_jobs")
    library.commit()

    faces.set_faces_allowed(library, False)

    assert ai_jobs.claim(library, "pc", 10, faces=True) == []
    assert ai_jobs.pending_count(library, faces=True) == 0


def test_off_a_whole_item_tells_the_computer_to_skip_faces(library):
    library.execute("UPDATE media_vectors SET embedding = NULL WHERE media_id = 2")
    library.commit()
    faces.set_faces_allowed(library, False)

    job = ai_jobs.claim(library, "pc", 10, faces=True)[0]

    assert job.faces is False


def test_off_faces_a_computer_sends_are_not_kept(library):
    library.execute("UPDATE media_vectors SET embedding = NULL WHERE media_id = 2")
    library.commit()
    job = ai_jobs.claim(library, "pc", 10, faces=True)[0]
    faces.set_faces_allowed(library, False)

    ai_jobs.store_result(library, job.media_id, "pc", MODEL, _result(faces=[FACE], faces_done=True))

    assert library.execute("SELECT COUNT(*) FROM faces").fetchone()[0] == 0
    assert library.execute("SELECT COUNT(*) FROM ai_steps WHERE step = 'faces'").fetchone()[0] == 0


def test_off_a_face_job_already_out_comes_back_with_nothing_kept(library):
    job = ai_jobs.claim(library, "pc", 10, faces=True)[0]
    faces.set_faces_allowed(library, False)

    ai_jobs.store_faces_result(library, job.media_id, "pc", {"steps": ["faces"], "faces_done": True, "faces": [FACE]})

    assert library.execute("SELECT COUNT(*) FROM faces").fetchone()[0] == 0
    assert library.execute("SELECT COUNT(*) FROM ai_jobs WHERE meme_id = ?", (job.media_id,)).fetchone()[0] == 0


def test_erasing_faces_takes_people_and_names_and_on_again_looks_anew(library):
    _person_with_face(library)
    ai_jobs.ensure_table(library)
    ai_steps.record(library, 1, ai_steps.FACES, ai_steps.DONE, found=1)
    ai_steps.record(library, 2, ai_steps.FACES, ai_steps.DONE)

    assert faces.erase_faces(library) == 1

    assert library.execute("SELECT COUNT(*) FROM persons").fetchone()[0] == 0
    faces.set_faces_allowed(library, True)
    assert len(ai_jobs.claim(library, "pc", 10, faces=True)) == 2


# ── End to end ──────────────────────────────────────────────────────────────

def test_a_member_turns_face_grouping_off(instance, tmp_path, monkeypatch):  # noqa: F811
    base, data = instance
    bia = _client(base, "bia", tmp_path / "bia", monkeypatch)
    status, state = bia.request("GET", "/api/me/ai")
    assert state["faces"] is True
    with sqlite3.connect(data / "users" / "2" / "iris.db") as conn:
        faces.create_face_tables(conn)
        _person_with_face(conn)

    status, state = bia.request("PUT", "/api/me/ai/faces", json_body={"enabled": False, "erase": True})
    assert (status, state["faces"], state["erased"]) == (200, False, 1)
    status, people = bia.request("GET", "/api/persons")
    assert (people["persons"], people["faces_enabled"]) == ([], False)

    # Her computer runs her photos without the face detector.
    calls: list[dict] = []

    def pipeline(files, _model, _workdir, **kwargs):
        calls.append(kwargs)
        return {path.name: _result(faces=[]) for path in files}

    iris_ai_worker.work_once(bia, process=pipeline, log=lambda _m: None)
    assert calls == [{"faces": False}]
