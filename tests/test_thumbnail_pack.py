"""A library's thumbnails in one append-only pack (core/imaging/thumbnail_pack.py).

A page of 60 thumbnails as 60 files cost about 60 name lookups and 60 seeks on
a cold hard disk; as neighbouring records of one file, about one seek.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from core.imaging import thumbnail_pack
from core.imaging.thumbnail_pack import HEADER, ThumbnailPack

KEY = bytes(range(16))
OTHER = bytes(range(1, 17))


@pytest.fixture
def pack(tmp_path):
    held = ThumbnailPack(tmp_path / "thumbnails", min_free_bytes=0)
    yield held
    held.close()


def test_a_thumbnail_comes_back_for_its_item_and_key_only(pack):
    assert pack.put(7, KEY, b"jpeg seven")
    assert pack.put(8, OTHER, b"jpeg eight")

    assert pack.get(7, KEY) == b"jpeg seven"
    assert pack.get(8, OTHER) == b"jpeg eight"
    assert pack.get(7, OTHER) is None  # the item changed: another key
    assert pack.get(9, KEY) is None


def test_a_new_record_replaces_the_row_and_the_file_only_grows(pack):
    pack.put(7, KEY, b"first")
    size = pack.pack_path.stat().st_size
    pack.put(7, OTHER, b"second")

    assert pack.get(7, OTHER) == b"second"
    assert pack.get(7, KEY) is None
    assert pack.pack_path.stat().st_size == size + HEADER.size + len(b"second")


def test_an_item_without_a_picture_is_remembered_without_bytes(pack):
    pack.put(7, KEY, b"")

    assert pack.get(7, KEY) == b""
    assert pack.knows(7, KEY)
    assert not pack.knows(7, OTHER)


def test_reading_an_empty_folder_creates_nothing(tmp_path):
    folder = tmp_path / "thumbnails"
    held = ThumbnailPack(folder)

    assert held.get(1, KEY) is None
    assert not folder.exists()


def test_a_torn_append_is_not_served(pack):
    """The row points past the end of the file: the record never reached the disk."""
    pack.put(7, KEY, b"complete record")
    with open(pack.pack_path, "r+b") as handle:
        handle.truncate(pack.pack_path.stat().st_size - 3)

    assert pack.get(7, KEY) is None
    assert pack.put(7, KEY, b"built again")
    assert pack.get(7, KEY) == b"built again"


def test_a_damaged_record_is_not_served(pack):
    pack.put(7, KEY, b"complete record")
    with open(pack.pack_path, "r+b") as handle:
        handle.seek(HEADER.size + 2)
        handle.write(b"X")

    assert pack.get(7, KEY) is None


def test_a_record_whose_row_was_never_committed_is_ignored(pack, monkeypatch):
    """Appended and synced, then the index commit fails: nothing points at it."""
    pack.put(1, KEY, b"kept")
    size = pack.pack_path.stat().st_size
    writer = pack._writing()

    class Failing:
        def __enter__(self):
            raise thumbnail_pack.sqlite3.OperationalError("disk I/O error")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(pack, "_writing", lambda: Failing())
    assert not pack.put(2, OTHER, b"lost")
    monkeypatch.setattr(pack, "_writing", lambda: writer)

    assert pack.get(2, OTHER) is None
    assert pack.get(1, KEY) == b"kept"
    assert pack.pack_path.stat().st_size == size + HEADER.size + len(b"lost")
    assert pack.put(2, OTHER, b"stored")
    assert pack.get(2, OTHER) == b"stored"


def test_a_failed_write_leaves_no_partial_record(pack, monkeypatch):
    pack.put(1, KEY, b"kept")
    size = pack.pack_path.stat().st_size

    real = os.pwrite

    def short(fd, data, offset):  # the disk filled up halfway through the record
        return real(fd, data[:5], offset)

    monkeypatch.setattr(thumbnail_pack.os, "pwrite", short)
    assert not pack.put(2, OTHER, b"never whole")
    monkeypatch.setattr(thumbnail_pack.os, "pwrite", real)

    assert pack.pack_path.stat().st_size == size
    assert pack.get(1, KEY) == b"kept"


def test_nothing_is_appended_when_the_disk_is_nearly_full(tmp_path):
    held = ThumbnailPack(tmp_path / "thumbnails", min_free_bytes=1 << 62)

    assert not held.put(1, KEY, b"jpeg")
    assert held.get(1, KEY) is None
    held.close()


def test_appends_from_many_threads_and_two_processes_do_not_overlap(tmp_path):
    """Two objects on one folder stand for two processes: they share the file lock."""
    folder = tmp_path / "thumbnails"
    first, second = ThumbnailPack(folder, min_free_bytes=0), ThumbnailPack(folder, min_free_bytes=0)

    def append(held, start):
        for media_id in range(start, start + 40):
            assert held.put(media_id, media_id.to_bytes(16, "big"), f"jpeg {media_id}".encode() * 50)

    workers = [threading.Thread(target=append, args=(held, start))
               for held, start in ((first, 0), (second, 40), (first, 80), (second, 120))]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    reader = ThumbnailPack(folder)
    for media_id in range(160):
        assert reader.get(media_id, media_id.to_bytes(16, "big")) == f"jpeg {media_id}".encode() * 50
    for held in (first, second, reader):
        held.close()


def test_the_pack_is_private_to_its_account(pack):
    pack.put(1, KEY, b"jpeg")

    for path in (pack.pack_path, pack.index_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(pack.directory.stat().st_mode) == 0o700


def test_each_account_has_its_own_pack_and_a_restored_item_keeps_its_thumbnail(tmp_path: Path) -> None:
    script = r'''
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from core.accounts.auth import hash_password
from core.catalog.indexer_db import init_db
from core.accounts.users_db import create_user

PASSWORD = "synthetic pack password"
data = Path("data")
users = {}
for name in ("alice", "bob"):
    user = create_user(data / "users.db", data, username=name,
                       password_hash=hash_password(PASSWORD), is_admin=name == "alice")
    init_db(user.db_path).close()
    with sqlite3.connect(user.db_path) as conn:
        for n in (1, 2):
            image = user.media_root / f"IMG_000{n}.jpg"
            Image.new("RGB", (320, 240), (n * 90, 40, 160 if name == "alice" else 20)).save(image)
            conn.execute(
                "INSERT INTO media (arquivo, caminho, file_size, content_hash) VALUES (?, ?, ?, ?)",
                (image.name, str(image), image.stat().st_size, f"{name}-hash-{n}"),
            )
            conn.execute(
                "INSERT INTO media_vectors (media_id, embedding) VALUES (last_insert_rowid(), ?)",
                (b"\0" * 16,),
            )
    users[name] = user

import server

with TestClient(server.app) as alice, TestClient(server.app) as bob:
    for name, client in (("alice", alice), ("bob", bob)):
        assert client.post("/api/auth/login", data={"username": name, "password": PASSWORD}).status_code == 200

    def urls(client):
        return {r["db_id"]: r["thumbnail_url"] for r in client.get("/api/records", params={"light": 1}).json()["records"]}

    a, b = urls(alice), urls(bob)
    first = {db_id: alice.get(url) for db_id, url in a.items()}
    assert all(r.status_code == 200 and r.content[:2] == b"\xff\xd8" for r in first.values())
    assert all(bob.get(url).status_code == 200 for url in b.values())
    for user in users.values():
        names = sorted(p.name for p in (user.db_path.parent / "thumbnails").iterdir())
        assert "pack.bin" in names and not [n for n in names if n.endswith(".jpg")], names
    # The same index, another account: its own pack, another key.
    assert alice.get(b[1]).status_code == 404
    assert bob.get(a[1]).status_code == 404

    response = alice.get(a[1], headers={"If-None-Match": first[1].headers["etag"]})
    assert response.status_code == 304
    assert first[1].headers["cache-control"] == "private, max-age=86400, immutable"

    pack = users["alice"].db_path.parent / "thumbnails" / "pack.bin"
    size = pack.stat().st_size
    assert alice.post("/api/trash", data={"db_ids": "1"}).json()["moved"] == 1
    assert alice.get(a[1]).status_code == 404  # in the trash
    # The others keep their address, so nothing is downloaded again.
    assert urls(alice) == {2: a[2]}
    assert alice.post("/api/trash/restore", json={"ids": [1]}).json()["restored"] == [1]
    assert urls(alice)[1] == a[1]
    again = alice.get(a[1])
    assert again.status_code == 200 and again.content == first[1].content
    assert pack.stat().st_size == size  # served from the pack, not built again
print("ok")
'''
    environment = {
        **os.environ,
        "IRIS_DATA_DIR": str(tmp_path / "data"),
        "IRIS_SERVER_MODE": "private",
        "IRIS_SESSION_HTTPS_ONLY": "false",
        "IRIS_LOAD_MODEL": "0",
        "IRIS_THUMBNAIL_WARMUP": "0",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
    }
    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=environment,
        capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout.strip().endswith("ok")
