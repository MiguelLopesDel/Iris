"""``POST /api/import`` in a server with accounts; the indexer is replaced by a recorder."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_SERVER = r'''
import json, sqlite3, threading, time
from pathlib import Path
from fastapi.testclient import TestClient
from core.accounts.auth import hash_password
from core.accounts.users_db import create_user
from core.catalog.indexer_db import init_db
from core.indexing import import_review, indexer

data = Path("data")
accounts = {}
for name in ("alice", "bob"):
    accounts[name] = create_user(data / "users.db", data, username=name, is_admin=name == "alice",
                                 password_hash=hash_password("synthetic password"))
    init_db(accounts[name].db_path).close()

import server
runs = []
go_on = threading.Event()
go_on.set()
def process_images(config, **kwargs):
    runs.append({"caption": config.caption_model, "whisper": config.whisper_model,
                 "files": {p.name: p.read_bytes() for p in config.media_dir.rglob("*") if p.is_file()}})
    assert go_on.wait(30)
    return {"imported": 0, "quarantined": 0}
indexer.process_images = process_images
indexer.create_faiss_indices = lambda *args: None

def sign_in(client, name):
    assert client.post("/api/auth/login", data={"username": name, "password": "synthetic password"}).status_code == 200
    server._LOAD_MODEL = True

def send(client, names=("IMG_0001.jpg",), **form):
    return client.post("/api/import", data=form,
                       files=[("files", (name, f"photo {i}".encode(), "image/jpeg")) for i, name in enumerate(names)])

def finished(client):
    for _ in range(300):
        job = client.get("/api/import/status").json()
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.05)
    raise AssertionError(job)
'''


def _run(tmp_path: Path, script: str) -> None:
    env = dict(
        os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), IRIS_SERVER_MODE="private",
        IRIS_SESSION_HTTPS_ONLY="false", IRIS_LOAD_MODEL="0", IRIS_BACKEND_PRELOAD="0",
    )
    result = subprocess.run(
        [sys.executable, "-c", _SERVER + script + "\nprint('ok')"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0 and result.stdout.strip().endswith("ok"), result.stdout + result.stderr


def test_only_the_administrator_names_the_models_an_import_loads(tmp_path: Path) -> None:
    _run(tmp_path, r'''
chosen = {"caption_model": "someone/huge-model", "whisper_model": "large-v3"}
with TestClient(server.app) as alice, TestClient(server.app) as bob:
    sign_in(bob, "bob")
    assert send(bob, **chosen).status_code == 200
    finished(bob)
    assert send(bob, caption_model="none", whisper_model="none").status_code == 200
    finished(bob)
    sign_in(alice, "alice")
    assert send(alice, **chosen).status_code == 200
    finished(alice)
assert [(r["caption"], r["whisper"]) for r in runs] == [
    ("microsoft/Florence-2-large", "tiny"), ("none", "none"), ("someone/huge-model", "large-v3")], runs
''')


def test_two_photos_of_the_same_name_are_both_imported(tmp_path: Path) -> None:
    _run(tmp_path, r'''
with TestClient(server.app) as bob:
    sign_in(bob, "bob")
    assert send(bob, ("IMG_0001.jpg", "IMG_0001.jpg", "IMG_0001.jpg")).status_code == 200
    finished(bob)
assert sorted(runs[0]["files"].values()) == [b"photo 0", b"photo 1", b"photo 2"], runs
assert all(name.endswith(".jpg") for name in runs[0]["files"])
''')


def test_an_import_cut_by_a_restart_does_not_refuse_the_next_ones(tmp_path: Path) -> None:
    _run(tmp_path, r'''
with sqlite3.connect(accounts["bob"].db_path) as conn:
    import_review.create_job(conn, "before-the-restart", "[]", "{}")
    import_review.update_job(conn, "before-the-restart", status="running")
with TestClient(server.app) as bob:
    sign_in(bob, "bob")
    go_on.clear()
    assert send(bob).status_code == 200
    # One that does run still holds the place.
    assert send(bob).status_code == 409
    go_on.set()
    finished(bob)
    assert send(bob).status_code == 200
    finished(bob)
with sqlite3.connect(accounts["bob"].db_path) as conn:
    assert conn.execute("SELECT status FROM import_jobs WHERE id = 'before-the-restart'").fetchone()[0] == "failed"
''')
