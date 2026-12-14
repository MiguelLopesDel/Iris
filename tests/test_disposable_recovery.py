"""A full temporary instance copy restores account and media boundaries.

This is a rehearsal of the backup contract, not a production backup command.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_two_account_instance_can_be_restored_from_consistent_copies(tmp_path: Path) -> None:
    script = r'''
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from core.catalog.space_catalog import space_root

data = Path("data")
# The seed of scripts/test_upgrade_recovery.sh, run the way its container runs it.
seed = subprocess.run(
    [sys.executable, SEED_SCRIPT], text=True, stdout=subprocess.PIPE, check=True
)
seeded = json.loads(seed.stdout)
space_id = seeded["space_id"]

import server  # creates data/secret_key, also part of the recovery unit

backup = Path("recovery_copy")
backup.mkdir()

def consistent_copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source) as reader, sqlite3.connect(target) as writer:
        reader.backup(writer)

consistent_copy(data / "users.db", backup / "users.db")
shutil.copy2(data / "secret_key", backup / "secret_key")
for username, user_id in (("alice", 1), ("bob", 2)):
    library = data / "users" / str(user_id)
    copied = backup / "users" / str(user_id)
    consistent_copy(library / "iris.db", copied / "iris.db")
    shutil.copytree(library / "media", copied / "media")
    assert hashlib.sha256((copied / "media" / f"{username}.jpg").read_bytes()).hexdigest() == seeded[f"{username}_sha256"]
space_dir = space_root(data, space_id)
consistent_copy(space_dir / "space.db", backup / "spaces" / str(space_id) / "space.db")
# Thumbnails are regenerable and deliberately left out.
shutil.copytree(space_dir / "media", backup / "spaces" / str(space_id) / "media")

# This move is confined to pytest's tmp_path. It simulates the original instance
# disappearing without deleting any of its bytes.
data.rename("offline_data")
data.mkdir()
shutil.copy2(backup / "secret_key", data / "secret_key")
consistent_copy(backup / "users.db", data / "users.db")
for user_id in (1, 2):
    copied = backup / "users" / str(user_id)
    library = data / "users" / str(user_id)
    consistent_copy(copied / "iris.db", library / "iris.db")
    shutil.copytree(copied / "media", library / "media")
restored_space = data / "spaces" / str(space_id)
consistent_copy(backup / "spaces" / str(space_id) / "space.db", restored_space / "space.db")
shutil.copytree(backup / "spaces" / str(space_id) / "media", restored_space / "media")

verify = f"SPACE_ID, ITEM_ID, ITEM_SHA = {space_id}, {seeded['item_id']}, {seeded['alice_sha256']!r}\n" + r"""
from fastapi.testclient import TestClient

import server
from core.accounts.users_db import get_user_by_username
from pathlib import Path

with TestClient(server.app) as alice, TestClient(server.app) as bob:
    for client, username in ((alice, "alice"), (bob, "bob")):
        response = client.post("/api/auth/login", data={
            "username": username, "password": "synthetic recovery password"
        })
        assert response.status_code == 200, response.text
        records = client.get("/api/records")
        assert records.status_code == 200, records.text
        assert [record["arquivo"] for record in records.json()["records"]] == [f"{username}.jpg"]
        assert client.get(records.json()["records"][0]["thumbnail_url"]).status_code == 200
        spaces = client.get("/api/spaces").json()["spaces"]
        assert [(space["name"], space["role"]) for space in spaces] == [
            ("Recovery family", "manager" if username == "alice" else "viewer")
        ]

    alice_file = get_user_by_username(Path("data/users.db"), "alice").media_root / "alice.jpg"
    bob_file = get_user_by_username(Path("data/users.db"), "bob").media_root / "bob.jpg"
    alice_url = "/media/" + str(alice_file).lstrip("/")
    bob_url = "/media/" + str(bob_file).lstrip("/")
    assert alice.get(alice_url).status_code == 200
    assert bob.get(bob_url).status_code == 200
    assert alice.get(bob_url).status_code == 404
    assert bob.get(alice_url).status_code == 404

    # The shared item comes back with its bytes; a thumbnail is rebuilt on demand.
    item_url = f"/api/spaces/{SPACE_ID}/items/{ITEM_ID}"
    import hashlib
    original = bob.get(item_url + "/original")
    assert original.status_code == 200, original.text
    assert hashlib.sha256(original.content).hexdigest() == ITEM_SHA
    assert bob.get(item_url + "/thumbnail").status_code == 200
    assert bob.get(f"/api/spaces/{SPACE_ID}/storage").json()["used_bytes"] == len(original.content)
"""
result = subprocess.run([sys.executable, "-c", verify], text=True, capture_output=True)
assert result.returncode == 0, result.stdout + result.stderr
'''
    root = Path(__file__).resolve().parents[1]
    script = f"SEED_SCRIPT = {str(root / 'scripts' / 'seed_recovery_instance.py')!r}\n" + script
    env = dict(
        os.environ,
        PYTHONPATH=str(root),
        IRIS_LOAD_MODEL="0",
        IRIS_SERVER_MODE="private",
        IRIS_SESSION_HTTPS_ONLY="false",
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
