"""Who wrote an item's AI data, and what follows from it (ADR 0002, decision 6).

A member's own worker may fill that member's library, but what it computed is
the member's claim: it stays out of shared spaces, its volume is capped per
hour, and the administrator can erase everything one worker wrote. Face
thumbnails from any worker are decoded and written again by the server.
"""
from __future__ import annotations

import base64
import io
import sqlite3
from pathlib import Path

import pytest
from PIL import Image

from core.ai import ai_jobs
from core.catalog.indexer_db import init_db
from tests.test_ai_jobs import MODEL, _result


@pytest.fixture
def library(tmp_path: Path) -> sqlite3.Connection:
    conn = init_db(tmp_path / "library.db")
    for i in range(4):
        conn.execute(
            "INSERT INTO media (arquivo, caminho, file_mtime, content_hash) VALUES (?, ?, ?, ?)",
            (f"IMG_{i:04}.jpg", f"/media/IMG_{i:04}.jpg", 1.7e9 + i, f"{i:064x}"),
        )
    conn.commit()
    return conn


def _store(conn, device: str, producer: str, **overrides) -> int:
    job = ai_jobs.claim(conn, device, 1)[0]
    ai_jobs.store_result(conn, job.media_id, device, MODEL, _result(**overrides), producer=producer)
    return job.media_id


def _image(fmt: str = "PNG", size: tuple[int, int] = (64, 64)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (200, 120, 90)).save(out, format=fmt)
    return out.getvalue()


def _face(thumbnail: bytes) -> dict:
    face = _result()["faces"][0]
    return {**face, "thumbnail": base64.b64encode(thumbnail).decode()}


# ── The producer of each result ─────────────────────────────────────────────

def test_each_result_records_who_produced_it(library):
    mine = _store(library, "member-pc", ai_jobs.PRODUCER_MEMBER)
    theirs = _store(library, "admin-pc", ai_jobs.PRODUCER_INSTANCE)

    rows = dict(library.execute("SELECT meme_id, producer || '/' || device_id || '/' || faces FROM ai_producers"))
    assert rows == {mine: "member/member-pc/1", theirs: "instance/admin-pc/1"}
    assert ai_jobs.produced_by_member(library, mine)
    assert not ai_jobs.produced_by_member(library, theirs)


def test_the_instance_processing_an_item_again_makes_it_the_instances(library):
    item = _store(library, "member-pc", ai_jobs.PRODUCER_MEMBER)
    library.execute("UPDATE media_vectors SET embedding = NULL WHERE media_id = ?", (item,))
    library.commit()

    _store(library, "admin-pc", ai_jobs.PRODUCER_INSTANCE)

    assert not ai_jobs.produced_by_member(library, item)


def test_an_item_no_worker_touched_is_the_instances(tmp_path):
    conn = init_db(tmp_path / "untouched.db")

    assert not ai_jobs.produced_by_member(conn, 1)


def test_erasing_a_librarys_ai_data_forgets_who_produced_it(library):
    _store(library, "member-pc", ai_jobs.PRODUCER_MEMBER)

    ai_jobs.forget(library)

    assert library.execute("SELECT COUNT(*) FROM ai_producers").fetchone()[0] == 0


def test_erasing_a_librarys_ai_data_keeps_its_audio_vectors(library):
    """The CLAP vector comes from indexing audio, not from the AI workers."""
    item = _store(library, "member-pc", ai_jobs.PRODUCER_MEMBER)
    library.execute("UPDATE media_vectors SET audio_embedding = ? WHERE media_id = ?", (b"\1" * 8, item))
    library.commit()

    ai_jobs.forget(library)

    row = library.execute(
        "SELECT embedding, desc_embedding, audio_embedding FROM media_vectors WHERE media_id = ?", (item,)
    ).fetchone()
    assert tuple(row) == (None, None, b"\1" * 8)


# ── Erasing what one worker wrote ───────────────────────────────────────────

def test_erasing_one_workers_results_leaves_the_others(library):
    gone = _store(library, "member-pc", ai_jobs.PRODUCER_MEMBER, descricao_ia="fabricado")
    kept = _store(library, "admin-pc", ai_jobs.PRODUCER_INSTANCE)

    assert ai_jobs.forget_device(library, "member-pc") == 1

    row = library.execute("SELECT embedding, descricao_ia FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE id = ?", (gone,)).fetchone()
    assert tuple(row) == (None, "")
    assert library.execute("SELECT COUNT(*) FROM faces WHERE meme_id = ?", (gone,)).fetchone()[0] == 0
    assert library.execute("SELECT COUNT(*) FROM faces WHERE meme_id = ?", (kept,)).fetchone()[0] == 1
    assert library.execute("SELECT embedding IS NOT NULL FROM media LEFT JOIN media_vectors ON media_id = media.id WHERE id = ?", (kept,)).fetchone()[0] == 1
    # Back in the queue, to be processed again.
    assert gone in {job.media_id for job in ai_jobs.claim(library, "admin-pc", 10)}
    assert ai_jobs.forget_device(library, "member-pc") == 0


# ── The hourly share of a member's worker ───────────────────────────────────

def test_a_members_worker_stops_getting_work_after_its_hourly_share(library, monkeypatch):
    monkeypatch.setattr(ai_jobs, "MEMBER_ITEMS_PER_HOUR", 2)
    _store(library, "member-pc", ai_jobs.PRODUCER_MEMBER)
    assert not ai_jobs.member_limit_reached(library)

    _store(library, "member-pc", ai_jobs.PRODUCER_MEMBER)

    assert ai_jobs.member_limit_reached(library)
    # An hour later the share is free again.
    assert not ai_jobs.member_limit_reached(library, now=library.execute(
        "SELECT MAX(produced_at) FROM ai_producers").fetchone()[0] + 3601)


def test_faces_count_toward_the_hourly_share(library, monkeypatch):
    monkeypatch.setattr(ai_jobs, "MEMBER_FACES_PER_HOUR", 3)
    face = _result()["faces"][0]

    _store(library, "member-pc", ai_jobs.PRODUCER_MEMBER, faces=[face, face, face])

    assert ai_jobs.member_limit_reached(library)


def test_the_instances_own_workers_have_no_hourly_share(library, monkeypatch):
    monkeypatch.setattr(ai_jobs, "MEMBER_ITEMS_PER_HOUR", 1)

    _store(library, "admin-pc", ai_jobs.PRODUCER_INSTANCE)
    _store(library, "admin-pc", ai_jobs.PRODUCER_INSTANCE)

    assert not ai_jobs.member_limit_reached(library)


# ── Face thumbnails ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_face_thumbnails_are_written_again_as_jpeg(library, fmt):
    item = _store(library, "pc", ai_jobs.PRODUCER_INSTANCE, faces=[_face(_image(fmt))])

    stored = library.execute("SELECT thumbnail FROM faces WHERE meme_id = ?", (item,)).fetchone()[0]
    with Image.open(io.BytesIO(stored)) as image:
        assert (image.format, image.size) == ("JPEG", (64, 64))


def test_bytes_hidden_after_a_thumbnail_do_not_survive(library):
    polyglot = _image("JPEG") + b"<script>alert(1)</script>"

    item = _store(library, "pc", ai_jobs.PRODUCER_INSTANCE, faces=[_face(polyglot)])

    stored = library.execute("SELECT thumbnail FROM faces WHERE meme_id = ?", (item,)).fetchone()[0]
    assert b"<script>" not in stored


@pytest.mark.parametrize("thumbnail", [
    b"not an image at all",
    _image("PNG", (2000, 20)),  # larger than a face thumbnail can be
    _image("GIF"),
])
def test_a_thumbnail_that_is_not_a_small_image_is_refused(library, thumbnail):
    job = ai_jobs.claim(library, "pc", 1)[0]

    with pytest.raises(ai_jobs.AiJobError) as refused:
        ai_jobs.store_result(library, job.media_id, "pc", MODEL, _result(faces=[_face(thumbnail)]))

    assert refused.value.status == 400


# ── End to end: a member's worker, a shared space, the administrator ────────

import hashlib  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
import urllib.request  # noqa: E402

from tests.test_ai_jobs import PASSWORD, ROOT, _free_port, iris_ai_worker, iris_sync  # noqa: E402


@pytest.fixture
def instance(tmp_path: Path):
    """A server with an administrator (ana) and a member (bia), two photos each."""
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
            "for name, admin in (('ana', True), ('bia', False)):\n"
            "    user = create_user(Path('data/users.db'), Path('data'), username=name, is_admin=admin,"
            f"        password_hash=hash_password({PASSWORD!r}))\n"
            "    init_db(user.db_path).close()\n"
            "    user.media_root.mkdir(parents=True, exist_ok=True)\n"
            "    with sqlite3.connect(user.db_path) as conn:\n"
            "        for i in range(2):\n"
            "            path = user.media_root / f'{name}_{i}.jpg'\n"
            "            Image.new('RGB', (16, 16), (i * 90, 80, 160 if admin else 20)).save(path)\n"
            "            digest = hashlib.sha256(path.read_bytes()).hexdigest()\n"
            "            conn.execute('INSERT INTO media (arquivo, caminho, file_mtime, content_hash)'\n"
            "                         ' VALUES (?, ?, ?, ?)', (path.name, str(path), 1.7e9 + i, digest))\n"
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


def _client(base: str, username: str, config_home: Path, monkeypatch) -> iris_sync.Client:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    return iris_sync.Client(iris_sync.login(base, username, PASSWORD, f"PC de {username}", iris_ai_worker.WorkerConfig))


def _fake_pipeline(description: str):
    def run(files: list[Path], _model: str, _workdir: Path) -> dict[str, dict]:
        return {path.name: _result(seed=int(hashlib.sha256(path.name.encode()).hexdigest()[:6], 16),
                                   descricao_ia=description, tags="", texto_extraido="")
                for path in files}
    return run


def _space_item(base_data: Path, space_id: int) -> tuple[str, bool]:
    with sqlite3.connect(base_data / "spaces" / str(space_id) / "space.db") as conn:
        description, embedding = conn.execute("SELECT description, embedding FROM items").fetchone()
    return description, embedding is not None


def _wait_for_descriptions(client: iris_sync.Client, word: str) -> None:
    """The server reloads a library in the background after a worker's flush."""
    for _ in range(100):
        status, body = client.request("GET", "/api/records?limit=50")
        if status == 200 and any(word in (record.get("descricao_ia") or "") for record in body.get("records", [])):
            return
        time.sleep(0.1)
    pytest.fail(f"the library never showed {word!r}")


def _add_to_new_space(client: iris_sync.Client, record_id: int) -> int:
    status, space = client.request("POST", "/api/spaces", json_body={"name": "Família"})
    assert status == 201, space
    space_id = space.get("id") or space["space"]["id"]
    status, body = client.request("POST", f"/api/spaces/{space_id}/items", json_body={"record_id": record_id})
    assert status in (200, 201), body
    return space_id


def test_a_members_own_results_stay_out_of_shared_spaces_and_can_be_erased(instance, tmp_path, monkeypatch):
    base, data = instance
    bia = _client(base, "bia", tmp_path / "bia", monkeypatch)
    # bia processes her own library on her own computer; ana's worker is not involved.
    totals = iris_ai_worker.work_once(bia, batch=4, process=_fake_pipeline("uma praia ao pôr do sol"),
                                      log=lambda _m: None)
    assert totals == {"done": 2, "failed": 0}
    bia_db = data / "users" / "2" / "iris.db"
    with sqlite3.connect(bia_db) as conn:
        producers = {row[0] for row in conn.execute("SELECT producer FROM ai_producers")}
        first = conn.execute("SELECT MIN(id) FROM media").fetchone()[0]
    assert producers == {ai_jobs.PRODUCER_MEMBER}
    _wait_for_descriptions(bia, "praia")

    # Her photo enters a shared space without what her computer computed.
    space_id = _add_to_new_space(bia, first)
    assert _space_item(data, space_id) == ("", False)

    # The administrator's own worker: its results do travel into a space.
    ana = _client(base, "ana", tmp_path / "ana", monkeypatch)
    iris_ai_worker.work_once(ana, batch=4, process=_fake_pipeline("um gato dormindo"), log=lambda _m: None)
    _wait_for_descriptions(ana, "gato")
    with sqlite3.connect(data / "users" / "1" / "iris.db") as conn:
        ana_first = conn.execute("SELECT MIN(id) FROM media").fetchone()[0]
    ana_space = _add_to_new_space(ana, ana_first)
    description, has_vector = _space_item(data, ana_space)
    assert "gato" in description and has_vector

    # The administrator erases what bia's computer wrote; a member may not.
    status, _ = bia.request("POST", f"/api/admin/ai/workers/{bia.config.device_id}/forget")
    assert status == 403
    status, body = ana.request("POST", f"/api/admin/ai/workers/{bia.config.device_id}/forget")
    assert (status, body["cleared"]) == (200, 2)
    with sqlite3.connect(bia_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM media_vectors WHERE embedding IS NOT NULL").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM ai_producers").fetchone()[0] == 0
