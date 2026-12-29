"""What the browser may keep, and may run, of the media Iris serves between accounts."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SETUP = r'''
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from core.accounts.auth import hash_password
from core.accounts.users_db import create_user
from core.catalog.indexer_db import init_db

PASSWORD = "synthetic media password"
SVG = '<svg xmlns="http://www.w3.org/2000/svg"><script>parent.stolen = 1</script></svg>'
data = Path("data")
users = {}
for name, colour in (("alice", 40), ("bob", 200)):
    user = create_user(data / "users.db", data, username=name,
                       password_hash=hash_password(PASSWORD), is_admin=name == "alice")
    users[name] = user
    init_db(user.db_path).close()
    photo = user.media_root / f"{name}.jpg"
    Image.new("RGB", (64, 48), (colour, 40, 160)).save(photo)
    drawing = user.media_root / f"{name}.svg"
    drawing.write_text(SVG)
    with sqlite3.connect(user.db_path) as conn:
        for path in (photo, drawing):
            conn.execute(
                "INSERT INTO media (arquivo, caminho, content_hash) VALUES (?, ?, ?)",
                (path.name, str(path), path.name),
            )
            conn.execute("INSERT INTO media_vectors (media_id, embedding) VALUES (last_insert_rowid(), ?)",
                         (b"\0" * 16,))
        conn.execute(
            "INSERT INTO faces (meme_id, bbox, det_score, embedding, thumbnail, created_at)"
            " VALUES (1, '[0, 0, 40, 40]', 0.9, ?, ?, 'now')",
            (b"\0" * 2048, photo.read_bytes()),
        )

import server


def signed_in(name):
    client = TestClient(server.app)
    client.__enter__()
    assert client.post("/api/auth/login", data={"username": name, "password": PASSWORD}).status_code == 200
    return client
'''


def _run(tmp_path: Path, script: str) -> None:
    env = dict(
        os.environ,
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        IRIS_LOAD_MODEL="0",
        IRIS_SERVER_MODE="private",
        IRIS_SESSION_HTTPS_ONLY="false",
    )
    result = subprocess.run(
        [sys.executable, "-c", SETUP + script], cwd=tmp_path, env=env,
        text=True, capture_output=True, check=False, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_second_account_in_the_same_browser_never_gets_the_first_ones_pictures(tmp_path: Path) -> None:
    """Both accounts have a face 1 and a trashed item 1: the same address, two pictures."""
    _run(tmp_path, r'''
alice, bob = signed_in("alice"), signed_in("bob")
faces = "/api/faces/1/thumb"
trashed = "/api/trash/items/1/thumbnail"
for client in (alice, bob):
    assert client.get(faces).status_code == 200
for address in (faces, trashed):
    if address == trashed:
        for client in (alice, bob):
            assert client.post("/api/trash", data={"db_ids": "1"}).json()["moved"] == 1
    hers = alice.get(address)
    assert hers.status_code == 200, (address, hers.text)
    # The browser has to ask before showing its copy again...
    directives = [part.strip() for part in hers.headers["cache-control"].split(",")]
    assert "no-cache" in directives and "private" in directives, (address, directives)
    kept = {"If-None-Match": hers.headers["etag"]}
    # ...which costs the same account nothing, and gives the other one its own.
    assert alice.get(address, headers=kept).status_code == 304
    his = bob.get(address, headers=kept)
    assert his.status_code == 200 and his.content != hers.content, address
''')


def test_a_drawing_someone_sent_cannot_run_scripts_on_the_site(tmp_path: Path) -> None:
    _run(tmp_path, r'''
alice = signed_in("alice")
space = alice.post("/api/spaces", json={"name": "Grupo Um"}).json()["space"]["id"]


def shared(record_id):
    item = alice.post(f"/api/spaces/{space}/items", json={"record_id": record_id})
    assert item.status_code == 201, item.text
    return f"/api/spaces/{space}/items/{item.json()['item']['id']}/original"


own = str((users["alice"].media_root / "alice.svg").resolve()).lstrip("/")
for address in (shared(2), f"/media/{own}"):
    opened = alice.get(address)
    assert opened.status_code == 200 and opened.text == SVG, address
    policy = opened.headers["content-security-policy"]
    assert "sandbox" in policy and "allow-scripts" not in policy, policy
    assert opened.headers["x-content-type-options"] == "nosniff"
photo = alice.get(shared(1))
assert photo.headers["content-type"] == "image/jpeg"
assert "content-security-policy" not in photo.headers
''')
