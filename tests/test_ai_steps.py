"""AI steps per item (ADR 0002, decisions 1, 2 and 4).

Face detection used to leave no trace: an item without faces was the same
whether nobody was in it or detection never ran, so items imported with a
description and no faces were never looked at again. These tests pin the
record of each step, the order work is handed out in, and redoing an item or
a library's faces without losing the people someone named.
"""
from __future__ import annotations

import base64
import hashlib
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from core.ai import ai_jobs, ai_steps
from core.catalog.indexer_db import init_db
from tests.catalog import set_vectors_where  # noqa: E402
from tests.test_ai_jobs import MODEL, _result, _vec, iris_ai_worker, iris_sync, server  # noqa: F401

FACE = _result()["faces"][0]


@pytest.fixture
def library(tmp_path: Path) -> sqlite3.Connection:
    conn = init_db(tmp_path / "library.db")
    for i, name in enumerate(["a.jpg", "b.jpg", "c.jpg", "song.mp3", "clip.mp4"]):
        conn.execute(
            "INSERT INTO media (arquivo, caminho, file_mtime, content_hash) VALUES (?, ?, ?, ?)",
            (name, f"/media/{name}", 1.7e9 + i, f"{i:064x}"),
        )
    conn.commit()
    return conn


def _id(conn, name: str) -> int:
    return conn.execute("SELECT id FROM media WHERE arquivo = ?", (name,)).fetchone()[0]


def _give_ai(conn, *names: str) -> None:
    """Items processed before steps were recorded: vectors and text, no faces."""
    for name in names:
        conn.execute(
            "UPDATE media SET embedding_dim = 768, model_name = ?, "
            "descricao_ia = 'Tags: x. Visual: uma foto de verdade' WHERE arquivo = ?",
            (MODEL, name),
        )
        set_vectors_where(conn, "arquivo = ?", (name,), embedding=base64.b64decode(_vec(1)))
    conn.commit()


def _faces_pending(conn) -> set[str]:
    ai_jobs.ensure_table(conn)
    return {row[0] for row in conn.execute(
        f"SELECT m.arquivo FROM media m WHERE {ai_steps.faces_pending_sql()}")}


def _claim(conn, device="pc", limit=10, **kwargs):
    return [(job.filename, job.steps) for job in ai_jobs.claim(conn, device, limit, **kwargs)]


def _named_face(conn, name: str, person: str, seed: int) -> None:
    from core.features.faces import create_face_tables

    create_face_tables(conn)
    person_id = conn.execute(
        "INSERT INTO persons (name, created_at, updated_at) VALUES (?, '', '')", (person,)
    ).lastrowid
    conn.execute(
        "INSERT INTO faces (meme_id, person_id, bbox, det_score, embedding, created_at) VALUES (?, ?, '[0,0,9,9]', 0.9, ?, '')",
        (_id(conn, name), person_id, base64.b64decode(_vec(seed, 512))),
    )
    conn.commit()


# ── What the record says is pending ─────────────────────────────────────────

def test_items_with_faces_are_recorded_as_looked_at_when_the_record_starts(library):
    _give_ai(library, "a.jpg", "b.jpg")
    _named_face(library, "a.jpg", "Ana", 7)

    # Nothing can tell whether detection ran on b.jpg: it is looked at again.
    assert _faces_pending(library) == {"b.jpg", "c.jpg", "clip.mp4"}


def test_audio_has_no_faces_to_look_for(library):
    assert "song.mp3" not in _faces_pending(library)


def test_a_step_that_ran_and_found_nobody_is_done(library):
    ai_jobs.ensure_table(library)
    ai_steps.record(library, _id(library, "b.jpg"), ai_steps.FACES, ai_steps.DONE, found=0)

    assert "b.jpg" not in _faces_pending(library)


def test_a_step_that_keeps_failing_stops_being_offered(library):
    ai_jobs.ensure_table(library)
    item = _id(library, "b.jpg")
    for _ in range(ai_steps.MAX_FAILURES - 1):
        ai_steps.record(library, item, ai_steps.FACES, ai_steps.FAILED, error="boom")
        assert "b.jpg" in _faces_pending(library)

    ai_steps.record(library, item, ai_steps.FACES, ai_steps.FAILED, error="boom")

    assert "b.jpg" not in _faces_pending(library)
    error = library.execute("SELECT error FROM ai_steps WHERE meme_id = ?", (item,)).fetchone()[0]
    assert error == "boom"


def test_a_better_detector_makes_every_item_pending_again(library, monkeypatch):
    ai_jobs.ensure_table(library)
    ai_steps.record(library, _id(library, "b.jpg"), ai_steps.FACES, ai_steps.DONE)

    monkeypatch.setitem(ai_steps.VERSIONS, ai_steps.FACES, 2)

    assert "b.jpg" in _faces_pending(library)


# ── The order work is handed out in ─────────────────────────────────────────

def test_a_worker_that_cannot_run_faces_alone_gets_only_whole_items(library):
    _give_ai(library, "a.jpg", "b.jpg", "c.jpg", "clip.mp4")

    assert _claim(library) == [("song.mp3", ai_jobs.STEPS_ALL)]


def test_new_items_then_items_asked_about_then_missing_faces(library):
    _give_ai(library, "a.jpg", "b.jpg", "c.jpg")
    ai_jobs.ensure_table(library)
    ai_steps.request(library, ai_steps.FULL, [_id(library, "a.jpg")])

    claimed = _claim(library, faces=True)

    assert claimed == [
        ("clip.mp4", ai_jobs.STEPS_ALL), ("song.mp3", ai_jobs.STEPS_ALL),  # no AI at all, newest first
        ("a.jpg", ai_jobs.STEPS_ALL),                                      # asked to analyse again
        ("c.jpg", ai_jobs.STEPS_FACES), ("b.jpg", ai_jobs.STEPS_FACES),    # faces never looked for
    ]


def test_a_library_asked_again_waits_behind_faces_never_looked_for(library):
    _give_ai(library, "a.jpg", "b.jpg", "c.jpg", "clip.mp4", "song.mp3")
    ai_jobs.ensure_table(library)
    for name in ("a.jpg", "b.jpg", "clip.mp4"):
        ai_steps.record(library, _id(library, name), ai_steps.FACES, ai_steps.DONE)
    ai_steps.request(library, ai_steps.FACES, None, priority=ai_steps.PRIORITY_LIBRARY)
    library.execute("DELETE FROM ai_steps WHERE meme_id = ?", (_id(library, "a.jpg"),))
    library.commit()

    assert [name for name, _ in _claim(library, faces=True)] == ["a.jpg", "clip.mp4", "c.jpg", "b.jpg"]


def test_pending_counts_faces_only_for_a_worker_that_can_run_them(library):
    _give_ai(library, "a.jpg", "b.jpg", "c.jpg", "clip.mp4")

    assert ai_jobs.pending_count(library) == 1
    assert ai_jobs.pending_count(library, faces=True) == 5


# ── Results ─────────────────────────────────────────────────────────────────

def _store(conn, name, **payload):
    job = next(j for j in ai_jobs.claim(conn, "pc", 10, faces=True) if j.filename == name)
    ai_jobs.store_result(conn, job.media_id, "pc", MODEL, _result(**payload))
    return job.media_id


def test_a_worker_that_says_detection_ran_and_found_nobody_closes_the_step(library):
    _store(library, "song.mp3", faces=[], faces_done=True)
    item = _store(library, "clip.mp4", faces=[], faces_done=True)

    assert "clip.mp4" not in _faces_pending(library)
    assert library.execute("SELECT status FROM ai_steps WHERE meme_id = ? AND step = 'faces'",
                           (item,)).fetchone()[0] == "done"


def test_an_older_worker_reporting_no_faces_leaves_the_step_open(library):
    _store(library, "song.mp3", faces=[])
    _store(library, "clip.mp4", faces=[])

    assert "clip.mp4" in _faces_pending(library)


def test_a_detection_failure_reported_by_the_worker_is_recorded(library):
    _store(library, "song.mp3", faces=[])
    item = _store(library, "clip.mp4", faces=[], faces_done=False, faces_error="CUDA out of memory")

    status, error, attempts = library.execute(
        "SELECT status, error, attempts FROM ai_steps WHERE meme_id = ? AND step = 'faces'", (item,)
    ).fetchone()
    assert (status, error, attempts) == ("failed", "CUDA out of memory", 1)


def test_a_caption_rerun_leaves_faces_already_looked_for_alone(library):
    _give_ai(library, "a.jpg")
    _named_face(library, "a.jpg", "Ana", 7)
    library.execute("UPDATE media SET descricao_ia = '' WHERE arquivo = 'a.jpg'")
    library.commit()
    item = _id(library, "a.jpg")
    job = next(j for j in ai_jobs.claim(library, "pc", 10, captions=True) if j.media_id == item)

    ai_jobs.store_result(library, job.media_id, "pc", MODEL, _result(faces=[FACE], faces_done=True))

    assert library.execute("SELECT COUNT(*) FROM faces WHERE meme_id = ?", (item,)).fetchone()[0] == 1


def test_faces_found_alone_join_the_item_and_keep_named_people(library):
    _give_ai(library, "a.jpg")
    _named_face(library, "a.jpg", "Ana", 7)
    item = _id(library, "a.jpg")
    library.execute("INSERT INTO faces (meme_id, person_id, bbox, det_score, embedding, created_at) "
                    "VALUES (?, NULL, '[0,0,9,9]', 0.8, ?, '')", (item, base64.b64decode(_vec(8, 512))))
    library.commit()
    ai_steps.request(library, ai_steps.FACES, [item])
    job = next(j for j in ai_jobs.claim(library, "pc", 10, faces=True) if j.media_id == item)
    assert job.steps == ai_jobs.STEPS_FACES
    same_as_ana = {**FACE, "embedding": _vec(7, 512)}
    someone_new = {**FACE, "embedding": _vec(9, 512)}

    ai_jobs.store_faces_result(library, item, "pc", {
        "steps": ["faces"], "faces_done": True, "faces": [same_as_ana, someone_new],
        "sha256": library.execute("SELECT content_hash FROM media WHERE id = ?", (item,)).fetchone()[0],
    })

    faces = library.execute(
        "SELECT p.name, f.embedding FROM faces f LEFT JOIN persons p ON p.id = f.person_id WHERE f.meme_id = ?",
        (item,),
    ).fetchall()
    names = sorted(str(name) for name, _ in faces)
    assert names == ["Ana", "None"], "Ana kept once; the old unnamed face replaced by the new one"
    new = next(np.frombuffer(e, dtype=np.float32) for name, e in faces if name is None)
    assert np.allclose(new, np.frombuffer(base64.b64decode(_vec(9, 512)), dtype=np.float32))
    assert "a.jpg" not in _faces_pending(library)
    assert library.execute("SELECT COUNT(*) FROM ai_jobs WHERE meme_id = ?", (item,)).fetchone()[0] == 0


def test_a_failed_detection_alone_is_recorded_and_retried(library):
    _give_ai(library, "b.jpg")
    item = _id(library, "b.jpg")
    ai_jobs.claim(library, "pc", 10, faces=True)

    ai_jobs.store_faces_result(library, item, "pc", {"steps": ["faces"], "faces": [], "faces_done": False,
                                                     "faces_error": "imagem corrompida"})

    assert "b.jpg" in _faces_pending(library)
    assert library.execute("SELECT attempts FROM ai_steps WHERE meme_id = ? AND step = 'faces'",
                           (item,)).fetchone()[0] == 1


def test_analysing_an_item_again_clears_the_request(library):
    _give_ai(library, "a.jpg")
    item = _id(library, "a.jpg")
    ai_jobs.ensure_table(library)
    ai_steps.request(library, ai_steps.FULL, [item])
    ai_steps.request(library, ai_steps.FACES, [item])
    job = next(j for j in ai_jobs.claim(library, "pc", 10, faces=True) if j.media_id == item)
    assert job.steps == ai_jobs.STEPS_ALL

    ai_jobs.store_result(library, item, "pc", MODEL, _result(faces=[FACE], faces_done=True))

    steps = dict(library.execute("SELECT step, status FROM ai_steps WHERE meme_id = ?", (item,)))
    assert steps == {"faces": "done"}
    assert item not in {j.media_id for j in ai_jobs.claim(library, "pc", 10, faces=True)}


def test_faces_found_alone_by_a_member_count_toward_the_hourly_share(library, monkeypatch):
    monkeypatch.setattr(ai_jobs, "MEMBER_FACES_PER_HOUR", 2)
    _give_ai(library, "b.jpg")
    item = _id(library, "b.jpg")
    ai_jobs.claim(library, "pc", 10, faces=True)

    ai_jobs.store_faces_result(library, item, "pc", {"steps": ["faces"], "faces_done": True,
                                                     "faces": [FACE, {**FACE, "embedding": _vec(3, 512)}]},
                               producer=ai_jobs.PRODUCER_MEMBER)

    assert ai_jobs.member_limit_reached(library)


def test_erasing_a_worker_removes_the_faces_it_found_alone(library):
    _give_ai(library, "b.jpg")
    item = _id(library, "b.jpg")
    ai_jobs.claim(library, "pc", 10, faces=True)
    ai_jobs.store_faces_result(library, item, "pc", {"steps": ["faces"], "faces_done": True, "faces": [FACE]})

    assert ai_jobs.forget_device(library, "pc") == 1

    assert library.execute("SELECT COUNT(*) FROM faces WHERE meme_id = ?", (item,)).fetchone()[0] == 0
    assert "b.jpg" in _faces_pending(library)
    # Its other AI data was not that worker's: it stays.
    assert library.execute("SELECT embedding IS NOT NULL FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE id = ?", (item,)).fetchone()[0] == 1


# ── The indexer records what face detection did ─────────────────────────────

def test_the_indexer_records_detection_and_its_failures(library, monkeypatch):
    from PIL import Image

    from core.features import faces
    from core.indexing import indexer

    item = {"is_video": False, "face_image": Image.new("RGB", (8, 8)), "path": "/x.jpg"}
    monkeypatch.setattr(faces, "extract_faces_for_record", lambda *a, **k: 0)
    indexer._extract_faces_safe(library, _id(library, "a.jpg"), item, "cpu")

    def broken(*_a, **_k):
        raise RuntimeError("modelo de rostos não carregou")

    monkeypatch.setattr(faces, "extract_faces_for_record", broken)
    indexer._extract_faces_safe(library, _id(library, "b.jpg"), item, "cpu")

    steps = {row[0]: (row[1], row[2]) for row in library.execute(
        "SELECT m.arquivo, s.status, s.error FROM ai_steps s JOIN media m ON m.id = s.meme_id")}
    assert steps["a.jpg"] == ("done", "")
    assert steps["b.jpg"] == ("failed", "RuntimeError: modelo de rostos não carregou")


# ── End to end: a worker looks for the faces an imported item never had ─────

def test_a_worker_finds_the_faces_an_item_never_had(server, tmp_path, monkeypatch):  # noqa: F811
    base, data = server
    db = next((data / "users").glob("*/*.db"))
    with sqlite3.connect(db) as conn:
        # Imported with a description and vectors, never looked at for faces.
        conn.execute("UPDATE media SET embedding_dim = 768, model_name = ?, "
                     "descricao_ia = 'Tags: x. Visual: uma selfie'", (MODEL,))
        set_vectors_where(conn, "1", embedding=base64.b64decode(_vec(1)))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client = iris_sync.Client(iris_sync.login(base, "ana", "synthetic password 1", "PC", iris_ai_worker.WorkerConfig))
    looked_at: list[str] = []

    def whole_items(*_args):
        raise AssertionError("nothing here needs the whole pipeline")

    def faces_only(files: list[Path], _workdir: Path) -> dict[str, dict]:
        looked_at.extend(path.name for path in files)
        return {path.name: {"steps": ["faces"], "faces_done": True,
                            "faces": [{**FACE, "embedding": _vec(int(hashlib.sha256(path.name.encode()).hexdigest()[:6], 16), 512)}]}
                for path in files}

    totals = iris_ai_worker.work_once(client, batch=10, process=whole_items, process_faces_only=faces_only,
                                      log=lambda _m: None)

    assert totals == {"done": 5, "failed": 0} and len(looked_at) == 5
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(DISTINCT meme_id) FROM faces").fetchone()[0] == 5
        assert conn.execute("SELECT COUNT(*) FROM faces WHERE person_id IS NOT NULL").fetchone()[0] == 5
    status, body = client.request("GET", "/api/ai-jobs/status?steps=faces")
    assert (status, body["pending"]) == (200, 0)
