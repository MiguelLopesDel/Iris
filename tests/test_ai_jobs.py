"""Remote AI processing: leases, what a worker may write, and the round trip.

The worker's own models never run here: a fake pipeline stands in for the
indexer, so these tests pin the contract -- who may work on what, what is
accepted, what reaches the catalogue -- without downloading anything.
"""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
import pytest

from core.ai import ai_jobs, ai_steps
from core.catalog.indexer_db import init_db
from tests.catalog import set_vectors_where  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "desktop"))

import iris_ai_worker  # noqa: E402
import iris_sync  # noqa: E402

from tests.catalog import insert_media  # noqa: E402

MODEL = "sentence-transformers/clip-ViT-L-14"
DIM = 768
PASSWORD = "synthetic password 1"


def _vec(seed: int, dim: int = DIM) -> str:
    vector = np.random.default_rng(seed).standard_normal(dim).astype(np.float32)
    return base64.b64encode(vector.tobytes()).decode()


def _result(seed: int = 1, **overrides) -> dict:
    payload = {
        "model_name": MODEL, "embedding_dim": DIM, "embedding": _vec(seed),
        "desc_embedding": _vec(seed + 100), "texto_extraido": "CARTEIRA DE IDENTIDADE",
        "descricao_ia": "documento", "tags": "documento", "width": 640, "height": 480,
        "faces": [{"bbox": "[0,0,80,80]", "det_score": 0.9, "frame_time": None,
                   "embedding": _vec(seed + 200, 512), "thumbnail": ""}],
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def library(tmp_path: Path) -> sqlite3.Connection:
    conn = init_db(tmp_path / "library.db")
    for i in range(3):
        conn.execute(
            "INSERT INTO media (arquivo, caminho, file_mtime, content_hash) VALUES (?, ?, ?, ?)",
            (f"IMG_{i:04}.jpg", f"/media/IMG_{i:04}.jpg", 1.7e9 + i, f"{i:064x}"),
        )
    conn.commit()
    return conn


def test_a_claim_leases_items_newest_first_to_one_device(library):
    jobs = ai_jobs.claim(library, "pc-1", 2, now=1000)

    assert [job.filename for job in jobs] == ["IMG_0002.jpg", "IMG_0001.jpg"]
    # Another device gets what is left, not the leased ones.
    assert [job.filename for job in ai_jobs.claim(library, "pc-2", 5, now=1001)] == ["IMG_0000.jpg"]
    # The same device, restarted, is offered its own leases again.
    assert len(ai_jobs.claim(library, "pc-1", 5, now=1002)) == 2


def test_an_expired_lease_goes_back_to_the_queue(library):
    ai_jobs.claim(library, "pc-1", 3, now=1000)

    later = 1000 + ai_jobs.LEASE_SECONDS + 1
    assert len(ai_jobs.claim(library, "pc-2", 3, now=later)) == 3


def _media_scans(conn, call):
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        result = call()
    finally:
        conn.set_trace_callback(None)
    return result, [sql for sql in statements if "FROM media m" in sql]


def test_an_idle_queue_is_answered_without_reading_the_library(library):
    leased = ai_jobs.claim(library, "pc-1", 3, now=1000)
    assert len(leased) == 3
    # Everything is leased to pc-1: pc-2 finds nothing, once by looking.
    assert ai_jobs.claim(library, "pc-2", 3, now=1001) == []
    again, scans = _media_scans(library, lambda: ai_jobs.claim(library, "pc-2", 3, now=1002))
    assert again == [] and scans == []
    count = ai_jobs.pending_count(library)
    assert _media_scans(library, lambda: ai_jobs.pending_count(library)) == (count, [])

    # A lease running out gives items back without any write.
    later = 1000 + ai_jobs.LEASE_SECONDS + 1
    assert len(ai_jobs.claim(library, "pc-2", 5, now=later)) == 3

    # A new item is a change of the catalogue: it is found at once.
    assert ai_jobs.claim(library, "pc-3", 3, now=later + 1) == []
    library.execute(
        "INSERT INTO media (arquivo, caminho, file_mtime, content_hash) VALUES ('IMG_0009.jpg', '/m', 2e9, ?)",
        ("9" * 64,),
    )
    library.commit()
    assert [job.filename for job in ai_jobs.claim(library, "pc-3", 3, now=later + 2)] == ["IMG_0009.jpg"]
    assert ai_jobs.pending_count(library) == count + 1


def test_a_file_that_keeps_failing_stops_being_offered(library):
    for _ in range(ai_jobs.MAX_ATTEMPTS):
        job = ai_jobs.claim(library, "pc-1", 1)[0]
        assert job.filename == "IMG_0002.jpg"
        ai_jobs.record_failure(library, job.media_id, "pc-1", "UnidentifiedImageError")

    assert [job.filename for job in ai_jobs.claim(library, "pc-1", 5)] == ["IMG_0001.jpg", "IMG_0000.jpg"]
    assert ai_jobs.pending_count(library) == 2


def test_a_result_writes_only_the_ai_columns_and_the_faces(library):
    job = ai_jobs.claim(library, "pc-1", 1)[0]

    ai_jobs.store_result(library, job.media_id, "pc-1", MODEL,
                         _result(arquivo="renomeado.jpg", caminho="/etc/passwd"))

    row = library.execute(
        "SELECT arquivo, caminho, texto_extraido, embedding_dim, length(embedding), width FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE id = ?",
        (job.media_id,),
    ).fetchone()
    assert tuple(row) == ("IMG_0002.jpg", "/media/IMG_0002.jpg", "CARTEIRA DE IDENTIDADE", DIM, DIM * 4, 640)
    assert library.execute("SELECT COUNT(*) FROM faces WHERE meme_id = ?", (job.media_id,)).fetchone()[0] == 1
    assert ai_jobs.pending_count(library) == 2


def test_unmeasured_dimensions_do_not_erase_known_ones(library):
    library.execute("UPDATE media SET width = 4000, height = 3000")
    job = ai_jobs.claim(library, "pc-1", 1)[0]

    ai_jobs.store_result(library, job.media_id, "pc-1", MODEL, _result(width=0, height=0))

    row = library.execute("SELECT width, height FROM media WHERE id = ?", (job.media_id,)).fetchone()
    assert tuple(row) == (4000, 3000)


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        (_result(model_name="other-model"), 409),
        (_result(embedding_dim=512), 400),
        (_result(embedding=base64.b64encode(np.full(DIM, np.nan, np.float32).tobytes()).decode()), 400),
        (_result(embedding="not base64!"), 400),
        (_result(faces=[{"embedding": _vec(1, 128)}]), 400),
    ],
)
def test_a_result_that_does_not_fit_the_library_is_refused(library, payload, status):
    job = ai_jobs.claim(library, "pc-1", 1)[0]

    with pytest.raises(ai_jobs.AiJobError) as refused:
        ai_jobs.store_result(library, job.media_id, "pc-1", MODEL, payload)

    assert refused.value.status == status
    assert library.execute("SELECT embedding FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE id = ?", (job.media_id,)).fetchone()[0] is None


def test_only_the_device_holding_the_lease_may_answer(library):
    job = ai_jobs.claim(library, "pc-1", 1)[0]

    with pytest.raises(ai_jobs.AiJobError) as refused:
        ai_jobs.store_result(library, job.media_id, "pc-2", MODEL, _result())

    assert refused.value.status == 409


def test_a_result_for_another_file_is_refused(library):
    job = ai_jobs.claim(library, "pc-1", 1)[0]

    with pytest.raises(ai_jobs.AiJobError) as refused:
        ai_jobs.store_result(library, job.media_id, "pc-1", MODEL, _result(sha256="f" * 64))

    assert refused.value.status == 409


def test_rebuilt_indices_are_current_for_the_next_start(library, tmp_path):
    import sqlite3

    from core.search import vector_sidecar

    job = ai_jobs.claim(library, "pc-1", 1)[0]
    ai_jobs.store_result(library, job.media_id, "pc-1", MODEL, _result())

    ai_jobs.rebuild_vector_indices(tmp_path / "library.db")

    conn = sqlite3.connect(tmp_path / "library.db")
    try:
        # Current: mapped as it is, without a rebuild at the next start.
        assert vector_sidecar.open_set(conn, tmp_path / "library.db") is not None
    finally:
        conn.close()
    assert not list(tmp_path.glob("*.faiss"))


def test_the_worker_reads_what_the_indexer_wrote(tmp_path):
    conn = init_db(tmp_path / "work.db")
    embedding = np.ones(DIM, np.float32).tobytes()
    insert_media(conn,
        "INSERT INTO media (arquivo, model_name, embedding, texto_extraido, width) VALUES (?, ?, ?, ?, ?)",
        ("7.jpg", MODEL, embedding, "texto", 10),
    )
    conn.execute(
        "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (1, '[0,0,80,80]', 0.8, ?, '')",
        (np.ones(512, np.float32).tobytes(),),
    )
    conn.commit()

    results = iris_ai_worker.read_results(tmp_path / "work.db")

    assert set(results) == {"7.jpg"}
    assert results["7.jpg"]["embedding_dim"] == DIM
    assert results["7.jpg"]["texto_extraido"] == "texto"
    assert len(results["7.jpg"]["faces"]) == 1


# ── Round trip against a real server ────────────────────────────────────────


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def server(tmp_path: Path):
    home = tmp_path / "server"
    home.mkdir()
    env = dict(
        os.environ, PYTHONPATH=str(ROOT), IRIS_SERVER_MODE="private",
        IRIS_SESSION_HTTPS_ONLY="false", IRIS_LOAD_MODEL="0", IRIS_THUMBNAIL_WARMUP="0",
        IRIS_BACKEND_PRELOAD="0", IRIS_MODEL=MODEL,
    )
    subprocess.run(
        [sys.executable, "-c", (
            "import hashlib, sqlite3\n"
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
            "    for i in range(5):\n"
            "        path = ana.media_root / f'IMG_{i:04}.jpg'\n"
            "        Image.new('RGB', (16, 16), (i * 40, 80, 160)).save(path)\n"
            "        digest = hashlib.sha256(path.read_bytes()).hexdigest()\n"
            "        conn.execute('INSERT INTO media (arquivo, caminho, file_mtime, content_hash)'\n"
            "                     ' VALUES (?, ?, ?, ?)', (path.name, str(path), 1.7e9 + i, digest))\n"
        )],
        cwd=home, env=env, check=True, timeout=60,
    )
    port = _free_port()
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


def test_a_worker_fills_the_library_and_the_search_indices(server, tmp_path, monkeypatch):
    base, data = server
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    config = iris_sync.login(base, "ana", PASSWORD, "PC de teste (IA)", iris_ai_worker.WorkerConfig)
    client = iris_sync.Client(config)
    seen: list[str] = []

    def fake_pipeline(files: list[Path], model_name: str, _workdir: Path) -> dict[str, dict]:
        assert model_name == MODEL
        results = {}
        for path in files:
            seen.append(hashlib.sha256(path.read_bytes()).hexdigest())
            # Files are named <account>.<item><ext>; item 1 is one the pipeline cannot read.
            if path.stem.split(".")[1] == "1":
                continue
            results[path.name] = _result(seed=int(path.stem.split(".")[1]))
        return results

    totals = iris_ai_worker.work_once(client, batch=2, process=fake_pipeline, log=lambda _m: None)

    db = next((data / "users").glob("*/*.db"))
    with sqlite3.connect(db) as conn:
        filled = conn.execute("SELECT COUNT(*) FROM media_vectors WHERE embedding IS NOT NULL").fetchone()[0]
        faces = conn.execute("SELECT COUNT(*) FROM faces WHERE person_id IS NOT NULL").fetchone()[0]
        hashes = {row[0] for row in conn.execute("SELECT content_hash FROM media")}
    # The unreadable one is retried by later batches until it is given up on.
    assert totals == {"done": 4, "failed": ai_jobs.MAX_ATTEMPTS}
    assert filled == 4
    assert faces == 4  # grouped into people at the end of each batch
    assert set(seen) <= hashes  # the worker got the library's own bytes
    # The search index (the vector sidecar) follows the new vectors; no FAISS file.
    assert list(db.parent.glob("*.embedding.vec")) and not list(db.parent.glob("*.faiss"))
    status, body = client.request("GET", "/api/ai-jobs/status")
    assert (status, body["pending"]) == (200, 0)


def test_a_web_page_cannot_act_as_a_worker_for_another_account(server):
    base, _data = server
    request = urllib.request.Request(base + "/api/ai-jobs/claim", method="POST")
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(request, timeout=10)
    assert refused.value.code == 401


# ── Captions ────────────────────────────────────────────────────────────────
# Uploads and workers catalogued with caption_model="none", and the queue only
# looked for items without an image embedding, so an item that had one never
# got a caption: thousands of "Tags: N/A. Visual: N/A" and empty descriptions,
# which search then read as if they described the image.


def _give_ai(conn: sqlite3.Connection, filename: str, description: str) -> None:
    conn.execute("UPDATE media SET descricao_ia = ? WHERE arquivo = ?", (description, filename))
    set_vectors_where(conn, "arquivo = ?", (filename,), embedding=np.ones(DIM, dtype=np.float32).tobytes())
    conn.commit()


@pytest.mark.parametrize("description, offered", [
    ("", True),
    ("Tags: N/A. Visual: N/A", True),
    ("Tags: N/A, anime/manga", True),
    ("Tags: VQA><loc_0>. Visual: a pigeon on a tiled floor", False),
    ("Visual: a pigeon on a tiled floor", False),
])
def test_an_item_without_a_caption_is_offered_to_a_captioning_worker(library, description, offered):
    for name in ("IMG_0000.jpg", "IMG_0001.jpg", "IMG_0002.jpg"):
        _give_ai(library, name, "Visual: something already described")
    _give_ai(library, "IMG_0001.jpg", description)

    jobs = ai_jobs.claim(library, "pc-1", 5, now=1000, captions=True)

    assert [job.filename for job in jobs] == (["IMG_0001.jpg"] if offered else [])
    assert ai_jobs.pending_count(library, captions=True) == (1 if offered else 0)


def test_a_worker_that_does_not_caption_is_offered_what_it_always_was(library):
    """An older worker would send them back without a caption, marked as done."""
    _give_ai(library, "IMG_0001.jpg", "Tags: N/A. Visual: N/A")

    jobs = ai_jobs.claim(library, "pc-1", 5, now=1000)

    assert "IMG_0001.jpg" not in [job.filename for job in jobs]
    assert ai_jobs.pending_count(library) == 2


def test_items_without_any_ai_come_before_missing_captions(library):
    """What was just synced cannot be found at all; a missing caption only ranks worse."""
    _give_ai(library, "IMG_0002.jpg", "")

    jobs = ai_jobs.claim(library, "pc-1", 5, now=1000, captions=True)

    assert [job.filename for job in jobs] == ["IMG_0001.jpg", "IMG_0000.jpg", "IMG_0002.jpg"]


def test_an_item_that_gets_no_caption_is_not_offered_again(library):
    """Audio, or a frame the model cannot describe: captioning ran and gave nothing."""
    _give_ai(library, "IMG_0001.jpg", "")
    (job,) = [j for j in ai_jobs.claim(library, "pc-1", 5, now=time.time(), captions=True)
              if j.filename == "IMG_0001.jpg"]

    ai_jobs.store_result(library, job.media_id, "pc-1", MODEL,
                         _result(descricao_ia="Tags: musica", captioned=True))

    assert "IMG_0001.jpg" not in [
        j.filename for j in ai_jobs.claim(library, "pc-2", 5, now=time.time(), captions=True)
    ]


def _without_a_caption(library) -> int:
    """IMG_0001 done by a worker that found nothing to describe in it."""
    _give_ai(library, "IMG_0001.jpg", "")
    (job,) = [j for j in ai_jobs.claim(library, "pc-1", 5, now=time.time(), captions=True)
              if j.filename == "IMG_0001.jpg"]
    ai_jobs.store_result(library, job.media_id, "pc-1", MODEL,
                         _result(descricao_ia="Tags: musica", captioned=True))
    return job.media_id


def test_an_item_with_no_caption_to_write_still_moves_to_another_model(library):
    # Its mark was read as "failed every attempt": the move never finished.
    media_id = _without_a_caption(library)

    assert ai_jobs.pending_count(library, target="another-model") == 3
    offered = ai_jobs.claim(library, "pc-1", 5, now=time.time(), target="another-model")
    assert media_id in [job.media_id for job in offered]
    # What fails in that work is counted from the start.
    ai_jobs.record_failure(library, media_id, "pc-1", "CUDA out of memory")
    again = ai_jobs.claim(library, "pc-1", 5, now=time.time(), target="another-model")
    assert media_id in [job.media_id for job in again]


@pytest.mark.parametrize("step", [ai_steps.FULL, ai_steps.FACES])
def test_an_item_with_no_caption_to_write_can_be_analysed_again(library, step):
    media_id = _without_a_caption(library)
    before = ai_jobs.pending_count(library, captions=True, faces=True)

    ai_steps.request(library, step, [media_id])

    assert ai_jobs.pending_count(library, captions=True, faces=True) == before + 1
    offered = ai_jobs.claim(library, "pc-1", 5, now=time.time(), captions=True, faces=True)
    assert media_id in [job.media_id for job in offered]


def test_other_work_does_not_bring_back_the_caption_it_has_none_of(library):
    media_id = _without_a_caption(library)
    ai_steps.request(library, ai_steps.FACES, [media_id])

    def offered(now: float) -> list[tuple[int, str]]:
        jobs = ai_jobs.claim(library, "pc-1", 5, now=now, captions=True, faces=True)
        return [(job.media_id, job.steps) for job in jobs if job.media_id == media_id]

    assert offered(time.time()) == [(media_id, ai_jobs.STEPS_FACES)]
    ai_jobs.store_faces_result(library, media_id, "pc-1", {"faces": [], "faces_done": True})
    assert offered(time.time()) == []


def test_asking_again_gives_new_attempts_to_an_item_that_used_them_up(library):
    marked = _without_a_caption(library)
    for _ in range(ai_jobs.MAX_ATTEMPTS):
        job = ai_jobs.claim(library, "pc-1", 1, now=time.time())[0]
        ai_jobs.record_failure(library, job.media_id, "pc-1", "UnidentifiedImageError")
    offered = [j.media_id for j in ai_jobs.claim(library, "pc-1", 5, now=time.time(), captions=True)]
    assert job.media_id not in offered

    ai_steps.request(library, ai_steps.FULL, [job.media_id])
    ai_jobs.forget_failures(library, job.media_id)
    offered = [j.media_id for j in ai_jobs.claim(library, "pc-1", 5, now=time.time(), captions=True)]
    assert job.media_id in offered and marked not in offered


def test_a_caption_written_by_the_worker_takes_the_item_off_the_queue(library):
    _give_ai(library, "IMG_0001.jpg", "Tags: N/A. Visual: N/A")
    (job,) = [j for j in ai_jobs.claim(library, "pc-1", 5, now=time.time(), captions=True)
              if j.filename == "IMG_0001.jpg"]

    ai_jobs.store_result(library, job.media_id, "pc-1", MODEL,
                         _result(descricao_ia="Visual: a pigeon on a tiled floor", captioned=True))

    row = library.execute("SELECT descricao_ia FROM media WHERE arquivo = 'IMG_0001.jpg'").fetchone()
    assert row[0] == "Visual: a pigeon on a tiled floor"
    assert library.execute("SELECT COUNT(*) FROM ai_jobs WHERE meme_id = ?", (job.media_id,)).fetchone()[0] == 0


def test_the_worker_asks_for_captions_and_says_it_wrote_them(monkeypatch, tmp_path):
    requests: list[tuple[str, str, dict | None]] = []

    class FakeClient:
        def __init__(self):
            self.claims = 0

        def request(self, method, path, json_body=None):
            requests.append((method, path, json_body))
            if path.startswith("/api/ai-jobs/claim"):
                self.claims += 1
                jobs = [{"id": "1.7", "filename": "a.jpg", "size": 1, "sha256": "", "model_name": MODEL}]
                return 200, {"jobs": jobs if self.claims == 1 else [], "pending": 0, "options": {}}
            return 200, {"ok": True}

        def download(self, _path, target):
            target.write_bytes(b"x")

    monkeypatch.setattr(iris_ai_worker, "CAPTIONS", True)
    iris_ai_worker.work_once(
        FakeClient(), process=lambda files, _m, _w: {f.name: _result() for f in files}, log=lambda _m: None,
    )

    claim = next(path for _m, path, _b in requests if path.startswith("/api/ai-jobs/claim"))
    result = next(body for _m, path, body in requests if path.endswith("/result"))
    assert "captions=1" in claim
    assert result["captioned"] is True


def _mixed_library(path: Path) -> sqlite3.Connection:
    """Items in every state a claim tells apart, some sharing a date or without one."""
    from core.ai import ai_steps
    from core.catalog import media_vectors

    conn = init_db(path)
    mtimes = [1.7e9 + 5, 1.7e9 + 5, None, 1.7e9 + 1, 1.7e9 + 9, 1.7e9 + 3,
              1.7e9 + 7, None, 1.7e9 + 2, 1.7e9 + 8, 1.7e9 + 4, 1.7e9 + 6]
    for index, mtime in enumerate(mtimes):
        name = f"IMG_{index:04}.jpg" if index != 7 else "SONG_0007.mp3"
        caption = "Visual: a red bicycle" if index % 3 else ""
        conn.execute(
            "INSERT INTO media (arquivo, caminho, file_mtime, descricao_ia) VALUES (?, ?, ?, ?)",
            (name, f"/media/{name}", mtime, caption),
        )
    vector = np.ones(4, dtype=np.float32).tobytes()
    for media_id in range(1, 9):  # 9-12 have no AI yet
        media_vectors.store(conn, media_id, {"embedding": vector})
    ai_steps.record(conn, 1, ai_steps.FACES, ai_steps.DONE)
    ai_steps.record(conn, 2, ai_steps.FACES, ai_steps.DONE)
    for _ in range(ai_steps.MAX_FAILURES):
        ai_steps.record(conn, 4, ai_steps.FACES, ai_steps.FAILED, error="unreadable")
    conn.commit()
    ai_steps.request(conn, ai_steps.FACES, [3], priority=ai_steps.PRIORITY_ITEM)
    ai_steps.request(conn, ai_steps.FACES, [6], priority=ai_steps.PRIORITY_LIBRARY)
    ai_steps.request(conn, ai_steps.FULL, [5])
    return conn


def _changes(conn: sqlite3.Connection) -> None:
    """What happens between claims: uploads, results, requests, removals."""
    from core.ai import ai_steps
    from core.catalog import media_vectors

    conn.execute(
        "INSERT INTO media (arquivo, caminho, file_mtime) VALUES ('IMG_0100.jpg', '/media/IMG_0100.jpg', ?)",
        (1.8e9,),
    )
    media_vectors.store(conn, 9, {"embedding": np.ones(4, dtype=np.float32).tobytes()})
    ai_steps.record(conn, 3, ai_steps.FACES, ai_steps.DONE)
    ai_steps.clear(conn, 1, ai_steps.FACES)  # its faces were never really looked for
    ai_steps.clear(conn, 5, ai_steps.FULL)
    conn.execute("UPDATE media SET descricao_ia = 'Visual: a dog on a beach' WHERE id = 6")
    conn.execute("UPDATE media SET file_mtime = ? WHERE id = 2", (1.9e9,))
    conn.execute("DELETE FROM media WHERE id = 10")
    conn.commit()


def _claims(conn: sqlite3.Connection) -> list:
    seen = []
    for step, now in enumerate((1000, 2000)):
        if step:
            _changes(conn)
        for device, kwargs in (
            ("pc-1", {"limit": 3, "faces": True}),
            ("pc-2", {"limit": 2, "captions": True}),
            ("pc-3", {"limit": 4, "faces": True, "captions": True}),
            ("pc-4", {"limit": 2, "only": "new"}),
            ("pc-1", {"limit": 3, "faces": True, "ahead": True}),
        ):
            jobs = ai_jobs.claim(conn, device, now=now, **kwargs)
            seen.append([(job.media_id, job.steps) for job in jobs])
            seen.append([ai_jobs.pending_count(conn, captions=c, faces=f)
                         for c in (False, True) for f in (False, True)])
    return seen


@pytest.mark.parametrize("block", [ai_jobs._BUILD_BLOCK, 2])
def test_claims_from_the_kept_order_are_the_claims_of_a_full_pass(tmp_path, monkeypatch, block):
    monkeypatch.setattr(ai_jobs, "_BUILD_BLOCK", block)  # 2: the order is built in many transactions
    kept = _claims(_mixed_library(tmp_path / "kept.db"))
    with monkeypatch.context() as patch:
        patch.setattr(ai_jobs, "_follow_order", lambda conn: False)
        full = _claims(_mixed_library(tmp_path / "full.db"))
    assert kept == full
    batches = kept[::2]  # claims and counts alternate
    assert any(batches[0]) and any(step == ai_jobs.STEPS_FACES for batch in batches for _id, step in batch)


def test_a_claim_reads_only_the_items_it_takes_and_what_changed(tmp_path):
    conn = _mixed_library(tmp_path / "library.db")
    ai_jobs.claim(conn, "pc-1", 2, now=1000, faces=True)  # builds the order once
    conn.execute(
        "INSERT INTO media (arquivo, caminho, file_mtime) VALUES ('IMG_0100.jpg', '/media/IMG_0100.jpg', ?)",
        (1.8e9,),
    )
    conn.commit()

    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    jobs = ai_jobs.claim(conn, "pc-2", 2, now=1001, faces=True)
    conn.set_trace_callback(None)

    assert jobs[0].filename == "IMG_0100.jpg"
    reads = [s for s in statements if s.lstrip().upper().startswith(("SELECT", "INSERT INTO AI_QUEUE"))]
    for statement in reads:
        plan = " | ".join(row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + statement))
        # Never a pass over every item: the order, the changed item, or one item by id.
        assert "SCAN m" not in plan and "SCAN media" not in plan, (statement, plan)


# ── Annotation translation ──────────────────────────────────────────────────
# The server translated a whole library's annotations on its CPU, for days,
# and every search shared the CPU with it. A worker with a GPU takes the queue.


class _FakeTranslation:
    def translate(self, texts: list[str], language: str) -> list[str]:
        return [f"[{language}] {text}" for text in texts]


def test_a_worker_translates_the_annotation_queue_and_the_server_keeps_it(server, tmp_path, monkeypatch):
    base, data = server
    db = next((data / "users").glob("*/*.db"))
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE media SET descricao_ia = 'Tags: sea. Visual: a boat on the sea.', tags = 'boat, sea'")
        conn.execute("UPDATE media SET descricao_ia = '', tags = '' WHERE arquivo = 'IMG_0004.jpg'")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    config = iris_sync.login(base, "ana", PASSWORD, "PC de teste (IA)", iris_ai_worker.WorkerConfig)
    client = iris_sync.Client(config)
    names: list[str] = []
    translations = iris_ai_worker.Translations(
        client, translator=lambda name: names.append(name) or _FakeTranslation(), log=lambda _m: None)

    # Five leave the queue; the one without an annotation keeps no translation.
    assert translations.run() == 5
    assert translations.supported and names == ["marian"]

    with sqlite3.connect(db) as conn:
        queued = conn.execute("SELECT COUNT(*) FROM translation_queue").fetchone()[0]
        kept = conn.execute("SELECT language, descricao, tags FROM media_translations").fetchall()
    assert queued == 0
    assert kept == [("pt", "[pt] a boat on the sea.", "[pt] boat, sea")] * 4


def test_a_translation_into_a_language_the_account_no_longer_uses_is_refused(server, tmp_path, monkeypatch):
    base, data = server
    db = next((data / "users").glob("*/*.db"))
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE media SET descricao_ia = 'Visual: a boat.'")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client = iris_sync.Client(
        iris_sync.login(base, "ana", PASSWORD, "PC de teste (IA)", iris_ai_worker.WorkerConfig))
    status, claimed = client.request("POST", "/api/ai-jobs/translations/claim?limit=2")
    assert status == 200 and len(claimed["items"]) == 2

    item = claimed["items"][0]
    status, _ = client.request("POST", "/api/ai-jobs/translations", json_body={
        "library": claimed["library"], "language": "fr", "translator": claimed["translator"],
        "items": [{"id": item["id"], "fingerprint": item["fingerprint"], "sentence": "un bateau.", "tags": ""}],
    })
    assert status == 409
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM translation_queue").fetchone()[0] == 5


def _hold(now, released, loaded=True, reload_s=30.0):
    state = {"loaded": loaded}

    def release():
        released.append(now[0])
        state["loaded"] = False

    hold = iris_ai_worker.ModelHold(release, lambda: state["loaded"], lambda: reload_s, clock=lambda: now[0])
    return hold, state


def test_the_worker_gives_the_gpu_back_as_soon_as_the_server_says_nothing_is_coming():
    now, released = [0.0], []
    hold, _state = _hold(now, released)

    assert not hold.decide(pending=3, incoming=0, paused=False)
    assert hold.decide(pending=0, incoming=0, paused=False)
    assert released == [0.0]
    # Already let go: nothing more to do.
    assert not hold.decide(pending=0, incoming=0, paused=False)


def test_with_uploads_on_their_way_the_models_stay_as_long_as_a_reload_would_take():
    now, released = [0.0], []
    hold, _state = _hold(now, released, reload_s=30.0)
    hold.worked()

    now[0] = 29.0
    assert not hold.decide(pending=0, incoming=2, paused=False)
    # An upload abandoned half way does not hold the GPU for good.
    now[0] = 30.0
    assert hold.decide(pending=0, incoming=2, paused=False)


def test_a_paused_worker_lets_its_models_go_at_once():
    now, released = [0.0], []
    hold, _state = _hold(now, released)
    assert hold.decide(pending=10, incoming=5, paused=True)


def test_an_older_server_that_does_not_say_what_is_coming_gets_the_measured_wait():
    now, released = [0.0], []
    hold, _state = _hold(now, released, reload_s=30.0)
    assert not hold.decide(pending=0, incoming=None, paused=False)
    now[0] = 30.0
    assert hold.decide(pending=0, incoming=None, paused=False)


def test_the_server_tells_a_worker_how_many_uploads_are_on_their_way(server, tmp_path, monkeypatch):
    base, data = server
    db = next((data / "users").glob("*/*.db"))
    with sqlite3.connect(db) as conn:
        from core.sync import sync_db

        sync_db.ensure_tables(conn)
        for i, state in enumerate(("uploading", "processing", "completed", "failed")):
            conn.execute(
                "INSERT INTO sync_uploads (id, device_id, filename, expected_size, expected_hash, state,"
                " temp_path, created_at, updated_at) VALUES (?, 'phone', ?, 1, 'x', ?, '', '', '')",
                (f"u{i}", f"IMG_{i:04d}.jpg", state),
            )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client = iris_sync.Client(
        iris_sync.login(base, "ana", PASSWORD, "PC de teste (IA)", iris_ai_worker.WorkerConfig))

    status, body = client.request("POST", "/api/ai-jobs/claim?limit=1&dispatch=1")
    assert status == 200 and body["incoming"] == 2
    status, body = client.request("GET", "/api/ai-jobs/status")
    assert status == 200 and body["incoming"] == 2
