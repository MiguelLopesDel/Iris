"""Face thumbnails live in a pack of their own, out of the catalogue (core.features.face_thumbnails)."""

from __future__ import annotations

import io
import os
import sqlite3

import numpy as np
import pytest
from PIL import Image

from core.catalog.indexer_db import init_db
from core.features import face_thumbnails, faces
from core.imaging import thumbnail_pack
from core.imaging.thumbnail_pack import ThumbnailPack
from core.library import read_cost
from tests.catalog import insert_media


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "iris.db")
    yield c
    c.close()


@pytest.fixture
def pack(tmp_path):
    p = ThumbnailPack(tmp_path / "thumbnails" / face_thumbnails.FOLDER, min_free_bytes=0)
    yield p
    p.close()


def _media(conn: sqlite3.Connection, name: str = "IMG_0001.jpg") -> int:
    media_id = insert_media(
        conn,
        "INSERT INTO media (arquivo, caminho, model_name, schema_version) VALUES (?,?,?,?)",
        (name, f"/{name}", "m", 4),
    )
    conn.commit()
    return media_id


def _face(conn: sqlite3.Connection, media_id: int, thumbnail: bytes | None, bbox: str = "[0, 0, 80, 80]") -> int:
    cur = conn.execute(
        "INSERT INTO faces (meme_id, bbox, det_score, embedding, thumbnail, created_at) VALUES (?,?,?,?,?,?)",
        (media_id, bbox, 0.9, np.zeros(512, np.float32).tobytes(), thumbnail, "now"),
    )
    conn.commit()
    return int(cur.lastrowid)


def _disk(monkeypatch, break_even_bytes: float) -> None:
    profile = read_cost.DiskProfile(seek_seconds=1.0, bytes_per_second=break_even_bytes)
    monkeypatch.setattr(read_cost, "profile_for", lambda _path: profile)


def _syncs(monkeypatch) -> list[int]:
    calls: list[int] = []
    real = os.fdatasync

    def counted(fd: int) -> None:
        calls.append(fd)
        real(fd)

    monkeypatch.setattr(thumbnail_pack.os, "fdatasync", counted)
    return calls


def test_moving_out_empties_the_column_and_serves_the_same_bytes(conn, pack, monkeypatch):
    _disk(monkeypatch, break_even_bytes=10**9)
    media = _media(conn)
    blobs = {_face(conn, media, f"jpeg-{n}".encode() * 100): f"jpeg-{n}".encode() * 100 for n in range(5)}

    assert face_thumbnails.move_out(conn, pack, lambda: True) == 5

    assert conn.execute("SELECT COUNT(*) FROM faces WHERE thumbnail IS NOT NULL").fetchone()[0] == 0
    for face_id, blob in blobs.items():
        assert face_thumbnails.read(conn, pack, face_id) == blob
    assert face_thumbnails.move_out(conn, pack, lambda: True) == 0


def test_moving_out_syncs_once_per_seek_worth_of_bytes(conn, pack, monkeypatch):
    # A sync per thumbnail would wait for the disk thousands of times; a batch
    # gathers at least the bytes a seek costs before its one write and sync.
    media = _media(conn)
    for _ in range(10):
        _face(conn, media, b"x" * 1000)
    _disk(monkeypatch, break_even_bytes=4000)
    syncs = _syncs(monkeypatch)

    assert face_thumbnails.move_out(conn, pack, lambda: True) == 10

    assert len(syncs) == 3  # 4 + 4 + the 2 left over


def test_moving_out_stops_when_asked_and_keeps_what_it_gathered(conn, pack, monkeypatch):
    _disk(monkeypatch, break_even_bytes=10**9)
    media = _media(conn)
    ids = [_face(conn, media, b"y" * 500) for _ in range(4)]
    answers = iter([True, True, False])

    assert face_thumbnails.move_out(conn, pack, lambda: next(answers)) == 2

    left = [row[0] for row in conn.execute("SELECT id FROM faces WHERE thumbnail IS NOT NULL ORDER BY id")]
    assert left == ids[2:]
    assert face_thumbnails.read(conn, pack, ids[0]) == b"y" * 500


def test_a_thumbnail_in_neither_place_is_built_again_once(conn, pack):
    # A catalogue restored from a backup holds no thumbnails: they come back from the original.
    face = _face(conn, _media(conn), None, bbox="[10, 20, 30, 40]")
    asked: list[tuple[int, str, float | None]] = []

    def rebuild(media_id: int, bbox: str, frame_time: float | None) -> bytes:
        asked.append((media_id, bbox, frame_time))
        return b"crop"

    assert face_thumbnails.read(conn, pack, face, rebuild) == b"crop"
    assert face_thumbnails.read(conn, pack, face, rebuild) == b"crop"
    assert [bbox for _m, bbox, _t in asked] == ["[10, 20, 30, 40]"]


def test_a_face_that_cannot_be_built_is_not_tried_again(conn, pack):
    face = _face(conn, _media(conn), None)
    tries: list[int] = []

    def rebuild(media_id: int, _bbox: str, _time: float | None) -> None:
        tries.append(media_id)

    assert face_thumbnails.read(conn, pack, face, rebuild) is None
    assert face_thumbnails.read(conn, pack, face, rebuild) is None
    assert len(tries) == 1


def test_a_face_detected_again_does_not_get_the_old_crop(conn, pack, monkeypatch):
    _disk(monkeypatch, break_even_bytes=10**9)
    face = _face(conn, _media(conn), b"old crop")
    face_thumbnails.move_out(conn, pack, lambda: True)
    conn.execute("UPDATE faces SET bbox = '[1, 1, 9, 9]' WHERE id = ?", (face,))
    conn.commit()

    assert face_thumbnails.read(conn, pack, face, lambda *_: b"new crop") == b"new crop"


def test_put_many_stores_every_record_with_one_sync(pack, monkeypatch):
    syncs = _syncs(monkeypatch)
    items = [(n, bytes([n]) * 16, f"data-{n}".encode()) for n in range(1, 6)] + [(9, bytes([9]) * 16, b"")]

    assert pack.put_many(items)

    assert len(syncs) == 1
    for media_id, key, data in items:
        assert pack.get(media_id, key) == data


def test_a_stored_face_is_cropped_again_around_its_box():
    image = Image.new("RGB", (400, 300), "white")
    image.paste((255, 0, 0), (100, 100, 200, 200))

    jpeg = faces.crop_stored_face(image, "[100, 100, 100, 100]")

    crop = Image.open(io.BytesIO(jpeg)).convert("RGB")
    assert crop.getpixel((crop.width // 2, crop.height // 2))[0] > 200
    assert faces.crop_stored_face(image, "not a box") is None


def test_a_large_photo_is_read_as_the_indexer_read_it(tmp_path):
    # Faces are found on the picture capped by the indexer: the stored box is
    # in its pixels, not the original's.
    from core.indexing.indexer import face_source_image

    original = Image.new("RGB", (2048, 1024), "white")
    original.paste((255, 0, 0), (800, 400, 1200, 800))
    path = tmp_path / "IMG_0001.jpg"
    original.save(path)

    image = face_source_image(path, None)

    assert max(image.size) <= 1024
    jpeg = faces.crop_stored_face(image, "[400, 200, 200, 200]")
    crop = Image.open(io.BytesIO(jpeg)).convert("RGB")
    assert crop.getpixel((crop.width // 2, crop.height // 2))[0] > 200


def test_moving_out_times_the_catalogue_not_the_packs_folder(conn, pack, tmp_path, monkeypatch):
    # The pack's folder cannot be timed (and its files may not exist yet); the
    # catalogue sits beside it on the library's disk.
    asked = []
    profile = read_cost.DiskProfile(seek_seconds=1.0, bytes_per_second=1e9)
    monkeypatch.setattr(read_cost, "profile_for", lambda path: asked.append(str(path)) or profile)
    _face(conn, _media(conn), b"\xff\xd8thumb")
    assert face_thumbnails.move_out(conn, pack, lambda: True) == 1
    assert asked == [str(tmp_path / "iris.db")]
