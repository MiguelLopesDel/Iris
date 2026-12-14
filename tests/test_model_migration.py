"""Moving a library to another embedding model while search keeps working.

The new vectors pile up beside the catalogue; search stays on the old model
until every item has them, then the library switches in one step. Faces and
taxonomy someone already has are never undone by the reprocessing.
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np
import pytest

from core.ai import ai_jobs, model_migration
from core.catalog.indexer_db import init_db

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "desktop"))

import iris_ai_worker  # noqa: E402
import iris_sync  # noqa: E402

from tests.catalog import insert_media  # noqa: E402

CLIP = "sentence-transformers/clip-ViT-L-14"
SIGLIP = "google/siglip2-base-patch16-224"
DIM = 768


def _blob(seed: int) -> bytes:
    return np.random.default_rng(seed).standard_normal(DIM).astype(np.float32).tobytes()


def _result(seed: int, **overrides) -> dict:
    payload = {
        "model_name": SIGLIP, "embedding_dim": DIM,
        "embedding": base64.b64encode(_blob(seed)).decode(),
        "desc_embedding": base64.b64encode(_blob(seed + 50)).decode(),
        "texto_extraido": "leitura nova", "tags": "tags novas",
        "faces": [{"bbox": "[0,0,80,80]", "det_score": 0.9,
                   "embedding": base64.b64encode(np.ones(512, np.float32).tobytes()).decode()}],
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def library(tmp_path: Path, monkeypatch) -> sqlite3.Connection:
    monkeypatch.setenv("IRIS_MODEL_NEXT", SIGLIP)
    monkeypatch.delenv("IRIS_MODEL", raising=False)
    conn = init_db(tmp_path / "library.db")
    # Two items already processed with CLIP (one with a named person), one without AI.
    for i in range(2):
        insert_media(conn,
            "INSERT INTO media (arquivo, file_mtime, content_hash, model_name, embedding_dim, embedding,"
            " texto_extraido, tags) VALUES (?, ?, ?, ?, ?, ?, 'leitura velha', 'tags velhas')",
            (f"IMG_{i}.jpg", 1.7e9 + i, f"{i:064x}", CLIP, DIM, _blob(i)),
        )
    conn.execute("INSERT INTO media (arquivo, file_mtime, content_hash) VALUES ('IMG_2.jpg', 1.7e9, ?)",
                 (f"{2:064x}",))
    conn.execute("INSERT INTO persons (name, created_at, updated_at) VALUES ('Alice', '', '')")
    conn.execute(
        "INSERT INTO faces (meme_id, person_id, bbox, det_score, embedding, created_at) VALUES (1, 1, '', 1, ?, '')",
        (np.zeros(512, np.float32).tobytes(),),
    )
    conn.commit()
    return conn


def test_while_moving_every_item_is_offered_including_processed_ones(library):
    target = model_migration.migration_target(library_path(library), CLIP)

    jobs = ai_jobs.claim(library, "pc", 10, target=target)

    assert target == SIGLIP
    assert len(jobs) == 3


def test_new_vectors_wait_beside_the_catalogue_until_the_library_switches(library):
    jobs = ai_jobs.claim(library, "pc", 10, target=SIGLIP)
    first = next(j for j in jobs if j.filename == "IMG_0.jpg")

    ai_jobs.store_result(library, first.media_id, "pc", SIGLIP, _result(1), migrating=True)

    row = library.execute("SELECT model_name, embedding, texto_extraido, tags FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE id = ?",
                          (first.media_id,)).fetchone()
    # Search still has the CLIP vector; the text reading is refreshed, the taxonomy kept.
    assert (row[0], bytes(row[1]), row[2], row[3]) == (CLIP, _blob(0), "leitura nova", "tags velhas")
    assert library.execute("SELECT COUNT(*) FROM embedding_next").fetchone()[0] == 1
    # The named person's face was not replaced.
    faces = library.execute("SELECT person_id FROM faces WHERE meme_id = ?", (first.media_id,)).fetchall()
    assert [f[0] for f in faces] == [1]
    assert model_migration.complete_if_ready(library, SIGLIP) is False


def test_the_library_switches_once_every_item_has_new_vectors(library):
    for job in ai_jobs.claim(library, "pc", 10, target=SIGLIP):
        ai_jobs.store_result(library, job.media_id, "pc", SIGLIP, _result(job.media_id), migrating=True)

    assert model_migration.complete_if_ready(library, SIGLIP) is True

    models = {r[0] for r in library.execute("SELECT model_name FROM media")}
    assert models == {SIGLIP}
    assert library.execute("SELECT COUNT(*) FROM embedding_next").fetchone()[0] == 0
    assert model_migration.library_model(library_path(library), CLIP) == SIGLIP
    assert model_migration.migration_target(library_path(library), CLIP) == ""
    # The item that had no AI got everything, faces included.
    new = library.execute("SELECT tags FROM media WHERE arquivo = 'IMG_2.jpg'").fetchone()[0]
    assert new == "tags novas"
    assert library.execute("SELECT COUNT(*) FROM faces WHERE meme_id = 3").fetchone()[0] == 1


def test_vectors_of_another_model_are_refused_while_moving(library):
    job = ai_jobs.claim(library, "pc", 1, target=SIGLIP)[0]

    with pytest.raises(ai_jobs.AiJobError) as refused:
        ai_jobs.store_result(library, job.media_id, "pc", SIGLIP, _result(1, model_name=CLIP), migrating=True)

    assert refused.value.status == 409


def test_without_a_target_nothing_moves(library, monkeypatch):
    monkeypatch.delenv("IRIS_MODEL_NEXT")

    assert model_migration.migration_target(library_path(library), CLIP) == ""
    assert model_migration.library_model(library_path(library), CLIP) == CLIP
    assert [j.filename for j in ai_jobs.claim(library, "pc", 10)] == ["IMG_2.jpg"]


def library_path(conn: sqlite3.Connection) -> str:
    return conn.execute("PRAGMA database_list").fetchone()[2]


# ── Round trip against a real server ────────────────────────────────────────

PASSWORD = "synthetic password 1"


@pytest.fixture
def server(tmp_path: Path):
    import socket

    home = tmp_path / "server"
    home.mkdir()
    env = dict(
        os.environ, PYTHONPATH=str(ROOT), IRIS_SERVER_MODE="private",
        IRIS_SESSION_HTTPS_ONLY="false", IRIS_LOAD_MODEL="0", IRIS_THUMBNAIL_WARMUP="0",
        IRIS_BACKEND_PRELOAD="0", IRIS_MODEL=CLIP, IRIS_MODEL_NEXT=SIGLIP,
    )
    subprocess.run(
        [sys.executable, "-c", (
            "import hashlib, sqlite3\n"
            "import numpy as np\n"
            "from pathlib import Path\n"
            "from PIL import Image\n"
            "from core.accounts.auth import hash_password\n"
            "from core.catalog.indexer_db import init_db\n"
            "from core.accounts.users_db import create_user\n"
            f"ana = create_user(Path('data/users.db'), Path('data'), username='ana', is_admin=True,"
            f" password_hash=hash_password({PASSWORD!r}))\n"
            "init_db(ana.db_path).close()\n"
            "ana.media_root.mkdir(parents=True, exist_ok=True)\n"
            "with sqlite3.connect(ana.db_path) as conn:\n"
            "    for i in range(4):\n"
            "        path = ana.media_root / f'IMG_{i:04}.jpg'\n"
            "        Image.new('RGB', (16, 16), (i * 50, 80, 160)).save(path)\n"
            "        digest = hashlib.sha256(path.read_bytes()).hexdigest()\n"
            "        vector = np.random.default_rng(i).standard_normal(768).astype(np.float32).tobytes()\n"
            "        conn.execute('INSERT INTO media (arquivo, caminho, file_mtime, content_hash, model_name,'\n"
            "                     ' embedding_dim) VALUES (?, ?, ?, ?, ?, 768)',\n"
            f"                     (path.name, str(path), 1.7e9 + i, digest, {CLIP!r}))\n"
            "        conn.execute('INSERT INTO media_vectors (media_id, embedding)'\n"
            "                     ' VALUES (last_insert_rowid(), ?)', (vector,))\n"
        )],
        cwd=home, env=env, check=True, timeout=60,
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server:app", "--app-dir", str(ROOT),
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=home, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(200):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("server did not start")
        yield base, home / "data"
    finally:
        process.terminate()
        process.wait(timeout=20)


def test_a_worker_moves_a_library_to_the_new_model(server, tmp_path, monkeypatch):
    base, data = server
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    config = iris_sync.login(base, "ana", PASSWORD, "PC (IA)", iris_ai_worker.WorkerConfig)
    client = iris_sync.Client(config)
    status, body = client.request("GET", "/api/ai-jobs/status")
    assert body["model_name"] == SIGLIP
    assert body["migration"] == {"target": SIGLIP, "done": 0, "total": 4}

    texts: list[dict] = []

    def fake_pipeline(_files, _model_name, _workdir):
        raise AssertionError("items that have AI need only the new vectors")

    def fake_vectors(files, model_name, by_name, *, alone=False):
        assert model_name == SIGLIP and alone
        texts.extend(by_name[path.name] for path in files)
        return {path.name: _vectors(int(path.stem.split(".")[1])) for path in files}

    totals = iris_ai_worker.work_once(client, batch=3, process=fake_pipeline,
                                      process_vectors_only=fake_vectors, log=lambda _m: None)

    assert totals == {"done": 4, "failed": 0}
    assert texts == [{"visual": "", "ocr": "", "tags": ""}] * 4
    db = next((data / "users").glob("*/*.db"))
    with sqlite3.connect(db) as conn:
        assert {r[0] for r in conn.execute("SELECT model_name FROM media")} == {SIGLIP}
    status, body = client.request("GET", "/api/ai-jobs/status")
    assert "migration" not in body and body["pending"] == 0
    # The library is now searched with the new model.
    cookie = _web_login(base)
    info = json.load(urllib.request.urlopen(urllib.request.Request(base + "/api/info", headers={"Cookie": cookie})))
    assert info["model_name"] == SIGLIP


def test_the_comparison_page_knows_both_models_of_a_change_in_progress(server):
    """Settings › AI links to it while a model change runs; it reads both names."""
    base, _data = server
    cookie = _web_login(base)

    def get(path):
        return urllib.request.urlopen(urllib.request.Request(base + path, headers={"Cookie": cookie}))

    page = get("/ai-preview").read().decode()
    assert 'data-i18n="preview.title"' in page and "/static/ai_preview.js" in page
    state = json.load(get("/api/ai/preview"))
    assert state == {"migrating": True, "target": SIGLIP, "current_model": CLIP}


def _web_login(base: str) -> str:
    data = urllib.parse.urlencode({"username": "ana", "password": PASSWORD}).encode()
    response = urllib.request.urlopen(urllib.request.Request(base + "/api/auth/login", data=data))
    return response.headers["Set-Cookie"].split(";")[0]


# ── A trial batch: choosing what to process, and judging it ────────────────


def test_only_new_takes_items_without_any_ai_first(library):
    jobs = ai_jobs.claim(library, "pc", 10, target=SIGLIP, only="new")

    assert [j.filename for j in jobs] == ["IMG_2.jpg"]
    assert ai_jobs.pending_count(library, SIGLIP, "new") == 1
    assert ai_jobs.pending_count(library, SIGLIP, "processed") == 2
    assert ai_jobs.pending_count(library, SIGLIP) == 3


def test_processed_takes_items_that_can_be_compared_with_the_current_model(library):
    jobs = ai_jobs.claim(library, "pc", 10, target=SIGLIP, only="processed")

    assert sorted(j.filename for j in jobs) == ["IMG_0.jpg", "IMG_1.jpg"]


def test_the_comparison_ranks_the_processed_items_with_both_models(library):
    from core.ai import ai_preview

    for job in ai_jobs.claim(library, "pc", 10, target=SIGLIP):
        ai_jobs.store_result(library, job.media_id, "pc", SIGLIP, _result(job.media_id), migrating=True)
    new_query = np.frombuffer(_blob(2), dtype=np.float32)  # item 2's new vector
    current_query = np.frombuffer(_blob(1), dtype=np.float32)  # item 2's CLIP vector (seeded as _blob(1))

    preview = ai_preview.compare(library, SIGLIP, new_query, current_query)

    assert (preview.processed, preview.with_current) == (3, 2)
    assert preview.new[0].media_id == 2
    assert preview.new[0].text == "leitura nova"
    assert preview.current[0].media_id == 2
    # The item that had no AI has no current vector to rank.
    assert {hit.media_id for hit in preview.current} == {1, 2}


class _CountingClient:
    """Stands in for the server: a queue of N items, all processable."""

    def __init__(self, items: int):
        self.left = list(range(1, items + 1))
        self.claims: list[str] = []

    def request(self, method, path, json_body=None):
        if path.startswith("/api/ai-jobs/claim"):
            self.claims.append(path)
            size = int(path.split("limit=")[1].split("&")[0])
            jobs, self.left = self.left[:size], self.left[size:]
            return 200, {"model_name": SIGLIP, "pending": len(self.left),
                         "jobs": [{"id": i, "filename": f"{i}.jpg", "sha256": ""} for i in jobs]}
        return 200, {"ok": True}

    def download(self, _path, target):
        target.write_bytes(b"x")


def test_a_trial_stops_after_the_requested_number_of_items():
    client = _CountingClient(items=50)

    totals = iris_ai_worker.work_once(
        client, batch=16, limit=20, only="new", log=lambda _m: None,
        process=lambda files, _m, _w: {f.name: _result(1) for f in files},
    )

    assert totals == {"done": 20, "failed": 0}
    # Whatever else the worker asks for (captions), the trial sizes the claims.
    assert [claim.split("&captions=")[0] for claim in client.claims] == [
        "/api/ai-jobs/claim?limit=16&only=new",
        "/api/ai-jobs/claim?limit=4&only=new",
    ]


def _current(seed: int, model: str = CLIP) -> dict:
    return {"model_name": model, "embedding": base64.b64encode(_blob(seed)).decode(),
            "desc_embedding": base64.b64encode(_blob(seed + 1)).decode()}


def test_an_item_without_ai_becomes_searchable_with_the_current_model_right_away(library):
    job = ai_jobs.claim(library, "pc", 10, target=SIGLIP, only="new")[0]

    ai_jobs.store_result(library, job.media_id, "pc", SIGLIP,
                         _result(9, current_vectors=_current(77)), migrating=True, current_model=CLIP)

    row = library.execute("SELECT model_name, embedding, embedding_dim FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE id = ?",
                          (job.media_id,)).fetchone()
    assert (row[0], bytes(row[1]), row[2]) == (CLIP, _blob(77), DIM)
    # The new model's vectors still wait for the switch.
    assert library.execute("SELECT model_name FROM embedding_next WHERE meme_id = ?",
                           (job.media_id,)).fetchone()[0] == SIGLIP


def test_current_vectors_never_replace_what_an_item_already_has(library):
    job = next(j for j in ai_jobs.claim(library, "pc", 10, target=SIGLIP) if j.filename == "IMG_0.jpg")

    ai_jobs.store_result(library, job.media_id, "pc", SIGLIP,
                         _result(9, current_vectors=_current(77)), migrating=True, current_model=CLIP)

    assert bytes(library.execute("SELECT embedding FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE id = ?", (job.media_id,)).fetchone()[0]) == _blob(0)


def test_current_vectors_of_another_model_are_ignored(library):
    job = ai_jobs.claim(library, "pc", 10, target=SIGLIP, only="new")[0]

    ai_jobs.store_result(library, job.media_id, "pc", SIGLIP,
                         _result(9, current_vectors=_current(77, model="other/model")),
                         migrating=True, current_model=CLIP)

    assert library.execute("SELECT embedding FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE id = ?", (job.media_id,)).fetchone()[0] is None


# ── Items that have AI: only the new model's vectors ───────────────────────


def _vectors(seed: int, **overrides) -> dict:
    payload = {"steps": ["vectors"], "model_name": SIGLIP, "embedding_dim": DIM,
               "embedding": base64.b64encode(_blob(seed)).decode(),
               "desc_embedding": base64.b64encode(_blob(seed + 50)).decode()}
    payload.update(overrides)
    return payload


def test_a_worker_that_computes_vectors_alone_gets_them_for_items_that_have_ai(library):
    library.execute(
        "UPDATE media SET descricao_ia = 'Tags: cat. Visual: a cat on a sofa', visual_json = ? WHERE id = 1",
        (json.dumps({"caption": "a cat on a sofa", "tags": "cat, sofa", "ocr_translated": "x"}),),
    )
    library.commit()

    jobs = {j.filename: j for j in ai_jobs.claim(library, "pc", 10, target=SIGLIP, vectors=True)}

    assert {name: j.steps for name, j in jobs.items()} == {
        "IMG_0.jpg": ("vectors",), "IMG_1.jpg": ("vectors",), "IMG_2.jpg": ("all",),
    }
    assert jobs["IMG_0.jpg"].text == {"visual": "a cat on a sofa", "ocr": "leitura velha", "tags": "cat, sofa"}
    # Without a profile, the caption in the description and the tags column.
    assert jobs["IMG_1.jpg"].text == {"visual": "", "ocr": "leitura velha", "tags": "tags velhas"}
    assert jobs["IMG_2.jpg"].text is None


def test_an_older_worker_still_gets_the_whole_pipeline_for_every_item(library):
    jobs = ai_jobs.claim(library, "pc", 10, target=SIGLIP)

    assert {j.steps for j in jobs} == {("all",)} and all(j.text is None for j in jobs)


def test_vectors_jobs_are_only_for_a_library_that_is_moving(library):
    jobs = ai_jobs.claim(library, "pc", 10, vectors=True)

    assert [(j.filename, j.steps) for j in jobs] == [("IMG_2.jpg", ("all",))]


def test_the_caption_comes_from_the_description_without_a_profile():
    text = ai_jobs.embedding_text("hello", "Tags: cat. Visual: a cat", "cat, meme", None)

    assert text == {"visual": "a cat", "ocr": "hello", "tags": "cat, meme"}


def test_a_vectors_result_leaves_the_text_and_the_faces_as_they_are(library):
    library.execute("UPDATE media SET descricao_ia = 'Visual: a cat', ocr_normalized = 'lv' WHERE id = 1")
    library.commit()
    before = library.execute("SELECT * FROM media WHERE id = 1").fetchone()
    job = next(j for j in ai_jobs.claim(library, "pc", 10, target=SIGLIP, vectors=True) if j.media_id == 1)
    steps = [tuple(r) for r in library.execute("SELECT * FROM ai_steps WHERE meme_id = 1")]

    outcome = ai_jobs.finish_first(
        library, job.media_id, "pc",
        lambda: ai_jobs.store_vectors_result(library, job.media_id, "pc", SIGLIP, _vectors(5), migrating=True),
        target=SIGLIP, steps=ai_jobs.STEPS_VECTORS)

    assert outcome == "stored"
    assert tuple(library.execute("SELECT * FROM media WHERE id = 1").fetchone()) == tuple(before)
    assert bytes(library.execute("SELECT embedding FROM media_vectors WHERE media_id = 1").fetchone()[0]) == _blob(0)
    row = library.execute("SELECT model_name, embedding, desc_embedding FROM embedding_next WHERE meme_id = 1").fetchone()
    assert (row[0], bytes(row[1]), bytes(row[2])) == (SIGLIP, _blob(5), _blob(55))
    assert [r[0] for r in library.execute("SELECT person_id FROM faces WHERE meme_id = 1")] == [1]
    assert library.execute("SELECT COUNT(*) FROM ai_producers").fetchone()[0] == 0
    assert [tuple(r) for r in library.execute("SELECT * FROM ai_steps WHERE meme_id = 1")] == steps
    assert library.execute("SELECT COUNT(*) FROM ai_jobs WHERE meme_id = 1").fetchone()[0] == 0
    # Settled: a late copy of the same result is redundant.
    assert ai_jobs.is_settled(library, 1, SIGLIP, ai_jobs.STEPS_VECTORS)
    assert ai_jobs.finish_first(library, 1, "other-pc", lambda: None, target=SIGLIP,
                                steps=ai_jobs.STEPS_VECTORS) == "redundant"


def test_vectors_alone_are_refused_for_an_item_without_ai(library):
    job = ai_jobs.claim(library, "pc", 10, target=SIGLIP, only="new")[0]

    with pytest.raises(ai_jobs.AiJobError) as refused:
        ai_jobs.store_vectors_result(library, job.media_id, "pc", SIGLIP, _vectors(1), migrating=True)

    assert refused.value.status == 409
    assert library.execute("SELECT COUNT(*) FROM embedding_next").fetchone()[0] == 0


def test_a_vectors_job_is_settled_once_the_library_stopped_moving(library):
    assert ai_jobs.is_settled(library, 1, "", ai_jobs.STEPS_VECTORS)
    assert not ai_jobs.is_settled(library, 1, SIGLIP, ai_jobs.STEPS_VECTORS)


def test_the_library_switches_when_the_last_vectors_arrive(library):
    for job in ai_jobs.claim(library, "pc", 10, target=SIGLIP, vectors=True):
        if job.steps == ai_jobs.STEPS_VECTORS:
            ai_jobs.store_vectors_result(library, job.media_id, "pc", SIGLIP, _vectors(job.media_id),
                                         migrating=True)
        else:
            ai_jobs.store_result(library, job.media_id, "pc", SIGLIP, _result(job.media_id), migrating=True)

    assert model_migration.complete_if_ready(library, SIGLIP) is True
    rows = library.execute(
        "SELECT m.model_name, m.texto_extraido, v.embedding FROM media m JOIN media_vectors v ON v.media_id = m.id"
        " WHERE m.id = 1").fetchone()
    assert (rows[0], rows[1], bytes(rows[2])) == (SIGLIP, "leitura velha", _blob(1))


# ── A move that cannot reach every item ─────────────────────────────────────


def test_a_forced_switch_takes_what_is_ready_and_sends_the_rest_back_to_the_queue(library):
    ai_jobs.ensure_table(library)
    first = ai_jobs.claim(library, "pc", 1, target=SIGLIP)[0]
    ai_jobs.store_result(library, first.media_id, "pc", SIGLIP, _result(first.media_id), migrating=True)
    for job in ai_jobs.claim(library, "pc", 10, target=SIGLIP):
        for _ in range(ai_jobs.MAX_ATTEMPTS):
            library.execute("UPDATE ai_jobs SET device_id = 'pc', lease_expires_at = ? WHERE meme_id = ?",
                            (time.time() + 60, job.media_id))
            ai_jobs.record_failure(library, job.media_id, "pc", "Download recusado: HTTP 404")
    assert ai_jobs.claim(library, "pc", 10, target=SIGLIP) == []
    assert model_migration.complete_if_ready(library, SIGLIP) is False

    assert model_migration.complete_if_ready(library, SIGLIP, force=True) is True

    rows = dict(library.execute(
        "SELECT m.id, m.model_name FROM media m").fetchall())
    left = [media_id for media_id in rows if media_id != first.media_id]
    assert rows[first.media_id] == SIGLIP
    assert all(rows[media_id] == "" for media_id in left)
    # The old vectors cannot be searched next to the new ones: they are gone.
    vectors = library.execute(
        f"SELECT COUNT(*) FROM media_vectors WHERE embedding IS NOT NULL AND media_id IN ({','.join('?' * len(left))})",
        left,
    ).fetchone()[0]
    assert vectors == 0
    assert ai_jobs.failed_count(library) == 0
    # The library searches with the new model, and the rest is offered again, in full.
    assert model_migration.library_model(library_path(library), CLIP) == SIGLIP
    jobs = ai_jobs.claim(library, "pc", 10, target="")
    assert sorted(j.media_id for j in jobs) == sorted(left)


def test_a_library_without_any_new_vectors_never_switches(library):
    assert model_migration.complete_if_ready(library, SIGLIP, force=True) is False
    assert model_migration.library_model(library_path(library), CLIP) == CLIP


def test_items_that_failed_every_attempt_can_be_offered_again(library):
    ai_jobs.ensure_table(library)
    job = ai_jobs.claim(library, "pc", 1, target=SIGLIP)[0]
    for _ in range(ai_jobs.MAX_ATTEMPTS):
        library.execute("UPDATE ai_jobs SET device_id = 'pc', lease_expires_at = ? WHERE meme_id = ?",
                        (time.time() + 60, job.media_id))
        ai_jobs.record_failure(library, job.media_id, "pc", "CUDA out of memory")
    assert ai_jobs.failed_count(library) == 1
    assert job.media_id not in [j.media_id for j in ai_jobs.claim(library, "pc", 10, target=SIGLIP)]

    assert ai_jobs.retry_failed(library) == 1

    assert ai_jobs.failed_count(library) == 0
    assert job.media_id in [j.media_id for j in ai_jobs.claim(library, "other-pc", 10, target=SIGLIP)]


def test_the_administrator_switches_a_stuck_move_and_retries_failures(server):
    base, data = server
    cookie = _web_login(base)

    def call(method, path):
        request = urllib.request.Request(base + path, method=method, data=b"{}" if method == "POST" else None,
                                         headers={"Cookie": cookie, "Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(request))

    db = next((data / "users").glob("*/*.db"))
    with sqlite3.connect(db) as conn:
        ai_jobs.ensure_table(conn)
        conn.execute("INSERT INTO embedding_next (meme_id, model_name, embedding_dim, embedding)"
                     " VALUES (1, ?, ?, ?)", (SIGLIP, DIM, _blob(9)))
        conn.execute("INSERT INTO ai_jobs (meme_id, attempts, last_error) VALUES (2, ?, 'HTTP 404')",
                     (ai_jobs.MAX_ATTEMPTS,))
    accounts = call("GET", "/api/admin/ai")["accounts"]
    assert [(a["migrated"], a["failed"]) for a in accounts] == [(1, 1)]

    assert call("POST", "/api/admin/ai/migration/finish") == {"ok": True, "switched": 1}

    with sqlite3.connect(db) as conn:
        assert dict(conn.execute("SELECT id, model_name FROM media")) == {1: SIGLIP, 2: "", 3: "", 4: ""}
    info = json.load(urllib.request.urlopen(urllib.request.Request(base + "/api/info", headers={"Cookie": cookie})))
    assert info["model_name"] == SIGLIP
    # The forced switch already forgot the failures of the items it sent back.
    assert call("POST", "/api/admin/ai/failed/retry") == {"ok": True, "retried": 0}
    assert call("POST", "/api/admin/ai/migration/finish") == {"ok": True, "switched": 0}
