"""Thumbnails, inline placeholders, and dimensions honour EXIF orientation (#322)."""

from __future__ import annotations

import asyncio
import io
import sqlite3
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageOps

import server
from core.catalog import media_inventory
from core.catalog.indexer_db import init_db
from core.imaging import image_orientation, thumbnail_pack
from core.imaging.thumb_hash import encode_thumb_hash
from core.imaging.thumbnail_warmer import (
    REORIENTED_REVISION,
    REPAIR_DONE,
    REPAIR_STATE_KEY,
    Library,
    StoredOriginals,
    ThumbnailWarmer,
    repair_rotated_library,
)
from core.indexing import media_metadata
from core.indexing.indexer import load_media_preview
from core.search.backend import create_backend
from scripts import backfill_thumb_hash


def _make_directional_image(width: int = 400, height: int = 300) -> Image.Image:
    """Asymmetric quadrants: top-left red, top-right green, bottom-left blue, bottom-right yellow."""
    img = Image.new("RGB", (width, height))
    px = img.load()
    half_w, half_h = width // 2, height // 2
    for y in range(height):
        for x in range(width):
            if y < half_h and x < half_w:
                px[x, y] = (230, 20, 20)
            elif y < half_h:
                px[x, y] = (20, 220, 20)
            elif x < half_w:
                px[x, y] = (20, 40, 230)
            else:
                px[x, y] = (230, 220, 20)
    return img


def _save_with_orientation(path: Path, orientation: int, *, width: int = 400, height: int = 300) -> Image.Image:
    raw = _make_directional_image(width, height)
    exif = raw.getexif()
    exif[image_orientation.EXIF_ORIENTATION_TAG] = orientation
    raw.save(path, format="JPEG", quality=95, exif=exif.tobytes())
    with Image.open(path) as saved:
        return ImageOps.exif_transpose(saved).convert("RGB")


def _get(url: str) -> httpx.Response:
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            return await client.get(url)

    return asyncio.run(run())


def test_rotated_jpeg_thumbnail_is_upright_and_taller_than_wide(tmp_path: Path) -> None:
    """Reproduces #322: a 400x300 JPEG with EXIF orientation 6 must yield an upright portrait thumbnail."""
    source = tmp_path / "portrait_sideways.jpg"
    expected = _save_with_orientation(source, orientation=6, width=400, height=300)
    expected_thumb = expected.copy()
    expected_thumb.thumbnail(server._THUMB_SIZE, Image.LANCZOS)

    out = io.BytesIO()
    server._generate_image_thumbnail(str(source), out)

    with Image.open(io.BytesIO(out.getvalue())) as thumb:
        assert thumb.size == expected_thumb.size
        assert thumb.height > thumb.width
        assert thumb.getexif().get(image_orientation.EXIF_ORIENTATION_TAG) is None
        # Top-left quadrant of orientation-6 rotated image came from bottom-left (blue) of raw,
        # matching ImageOps.exif_transpose(raw).
        r, g, b = thumb.getpixel((20, 20))
        er, eg, eb = expected.getpixel((20, 20))
        assert abs(r - er) < 25 and abs(g - eg) < 25 and abs(b - eb) < 25


@pytest.mark.parametrize("orientation", [1, 2, 3, 4, 5, 6, 7, 8])
def test_all_exif_orientations_match_exif_transpose(tmp_path: Path, orientation: int) -> None:
    source = tmp_path / f"o{orientation}.jpg"
    expected = _save_with_orientation(source, orientation=orientation, width=320, height=200)
    expected_thumb = expected.copy()
    expected_thumb.thumbnail(server._THUMB_SIZE, Image.LANCZOS)

    out = io.BytesIO()
    server._generate_image_thumbnail(str(source), out)

    with Image.open(io.BytesIO(out.getvalue())) as thumb:
        assert thumb.size == expected_thumb.size
        for point in ((15, 15), (thumb.width - 15, 15), (15, thumb.height - 15)):
            got = thumb.getpixel(point)
            want = expected_thumb.getpixel(point)
            assert all(abs(a - b) < 30 for a, b in zip(got, want, strict=True))


def test_thumb_hash_and_dimensions_honour_exif_orientation(tmp_path: Path) -> None:
    source = tmp_path / "rotated.jpg"
    expected = _save_with_orientation(source, orientation=6, width=400, height=300)

    with Image.open(source) as raw:
        assert encode_thumb_hash(raw) == encode_thumb_hash(expected)
    loaded = backfill_thumb_hash._load_image(str(source))
    assert loaded is not None and loaded.height > loaded.width

    preview, _audio = load_media_preview(source, models=None, config=None)
    assert preview.size == (300, 400)
    assert media_inventory.image_dimensions(source) == (300, 400)
    meta = media_metadata.extract_full_metadata(source)
    assert (meta["width"], meta["height"]) == (300, 400)


def test_selective_repair_rebuilds_only_rotated_items_and_busts_their_cache(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "iris.db"
    init_db(db).close()
    media = tmp_path / "media"
    media.mkdir()
    thumbs = tmp_path / "thumbnails"
    thumbs.mkdir()

    normal = media / "IMG_0001.jpg"
    _save_with_orientation(normal, orientation=1, width=400, height=300)
    rotated = media / "IMG_0002.jpg"
    upright_expected = _save_with_orientation(rotated, orientation=6, width=400, height=300)

    # Simulate pre-fix state: sideways thumb_hash & raw 400x300 stored in media,
    # and sideways 256x192 JPEG stored in pack.bin for the rotated item.
    with Image.open(rotated) as raw:
        sideways_thumb = raw.convert("RGB")
        sideways_hash = encode_thumb_hash(sideways_thumb)  # raw pixels without exif tag
        sideways_thumb.thumbnail(server._THUMB_SIZE, Image.LANCZOS)
        buf = io.BytesIO()
        sideways_thumb.save(buf, format="JPEG", quality=80)
        sideways_jpeg = buf.getvalue()

    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO media (arquivo, caminho, relative_path, file_size, file_mtime, content_hash,"
            " width, height, thumb_hash) VALUES (?, ?, ?, ?, ?, ?, 400, 300, '')",
            (normal.name, str(normal), normal.name, normal.stat().st_size, 1.7e9, "a" * 64),
        )
        conn.execute(
            "INSERT INTO media (arquivo, caminho, relative_path, file_size, file_mtime, content_hash,"
            " width, height, thumb_hash) VALUES (?, ?, ?, ?, ?, ?, 400, 300, ?)",
            (rotated.name, str(rotated), rotated.name, rotated.stat().st_size, 1.7e9 + 1, "b" * 64, sideways_hash),
        )

    pack = thumbnail_pack.open_pack(thumbs)
    normal_key = server._content_thumbnail_key("a" * 64, normal.stat().st_size)
    rotated_key = server._content_thumbnail_key("b" * 64, rotated.stat().st_size)
    assert pack.put(1, bytes.fromhex(normal_key), b"normal-existing-jpeg")
    assert pack.put(2, bytes.fromhex(rotated_key), sideways_jpeg)
    normal_before = pack.lookup(1)

    backend = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    monkeypatch.setattr(server, "_backend", backend)
    monkeypatch.setattr(server, "_thumbnail_dir", lambda: thumbs)
    server._invalidate_view_caches()

    try:
        records = StoredOriginals(db, lambda caminho, *_a, **_k: caminho)
        lib = Library("alice", thumbs, lambda: records, db_path=db)

        def repair(library, stop, gate):
            return repair_rotated_library(
                library,
                pack=thumbnail_pack.open_pack(library.thumb_dir),
                key_for=server._original_thumbnail_key,
                legacy_key_for=server._thumbnail_key,
                is_image=lambda path: server.media_kind(path) == "image",
                thumb_size=server._THUMB_SIZE,
                thumb_quality=server._THUMB_QUALITY,
                encode_hash=encode_thumb_hash,
                stop=stop,
                gate=gate,
            )

        warmer = ThumbnailWarmer(lambda: [lib], server._warm_has, server._warm_build, pause=0, repair=repair)
        assert warmer.run_once() == 0  # neither was missing from the pack

        # Normal item was NOT rebuilt or re-versioned.
        assert pack.lookup(1) == normal_before
        assert pack.revision_of(1) == 0

        # Rotated item WAS rebuilt upright and bumped to revision 2.
        assert pack.revision_of(2) == REORIENTED_REVISION
        rebuilt = pack.get(2, bytes.fromhex(rotated_key))
        assert rebuilt is not None
        with Image.open(io.BytesIO(rebuilt)) as thumb:
            assert thumb.height > thumb.width and thumb.size == (225, 300)

        # Stored width, height, and thumb_hash were repaired in media.
        with sqlite3.connect(db) as conn:
            row = conn.execute("SELECT width, height, thumb_hash FROM media WHERE id = 2").fetchone()
        assert (row[0], row[1]) == (300, 400)
        assert row[2] == encode_thumb_hash(upright_expected)

        # URLs & ETags: normal item keeps original URL/ETag; rotated item busts immutable cache with ?v=2.
        normal_url = server._thumbnail_url(backend.get_record(0))
        rotated_url = server._thumbnail_url(backend.get_record(1))
        assert normal_url == f"/thumbs/item/1/{normal_key}.jpg"
        assert rotated_url == f"/thumbs/item/2/{rotated_key}.jpg?v=2"

        resp_normal = _get(normal_url)
        resp_rotated = _get(rotated_url)
        assert resp_normal.status_code == 200 and resp_normal.headers["etag"] == f'"{normal_key}"'
        assert resp_rotated.status_code == 200 and resp_rotated.headers["etag"] == f'"{rotated_key}-v2"'
        with Image.open(io.BytesIO(resp_rotated.content)) as served:
            assert served.height > served.width and served.size == (225, 300)

        # Second run is a no-op (state recorded as done).
        assert pack.state(REPAIR_STATE_KEY) == REPAIR_DONE
        assert repair(lib, None, None) == 0
    finally:
        server._invalidate_view_caches()
        thumbnail_pack.close_packs()


def test_legacy_pre_pack_file_is_rebuilt_only_when_rotated(tmp_path: Path, monkeypatch) -> None:
    thumbs = tmp_path / "thumbnails"
    thumbs.mkdir()
    rotated = tmp_path / "rotated.jpg"
    _save_with_orientation(rotated, orientation=6, width=400, height=300)
    key = server._content_thumbnail_key("c" * 64, rotated.stat().st_size)
    (thumbs / f"{key}.jpg").write_bytes(b"stale-sideways-bytes")

    pack = thumbnail_pack.open_pack(thumbs)
    try:
        built = server._library_thumbnail(pack, 7, key, str(rotated))
        assert built != b"stale-sideways-bytes"
        with Image.open(io.BytesIO(built)) as thumb:
            assert thumb.height > thumb.width and thumb.size == (225, 300)
    finally:
        thumbnail_pack.close_packs()
