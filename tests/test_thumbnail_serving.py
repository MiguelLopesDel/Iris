"""Thumbnails are built by the request that displays them, not by metadata.

Opening a collection used to generate every missing thumbnail inline, one at a
time, before the JSON response was sent. Measured on the real library that is
about 74 ms per image, so a 125-item collection stalled for roughly 9 seconds.
These tests pin the behaviour that removed the stall.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

import server
from core.search.search_types import IndexRecord


def _record(tmp_path: Path, index: int = 0) -> IndexRecord:
    source = tmp_path / "photo.jpg"
    Image.new("RGB", (900, 600), (40, 90, 160)).save(source)
    return _index_record(index, index + 1, "photo.jpg", str(source))


def _index_record(index: int, db_id: int, arquivo: str, caminho: str) -> IndexRecord:
    return IndexRecord(
        index=index,
        db_id=db_id,
        arquivo=arquivo,
        caminho=caminho,
        texto_extraido="",
        descricao_ia="",
        tags="",
        embedding=None,
        desc_embedding=None,
        resolved_path=caminho,
    )


@pytest.fixture
def thumb_dir(tmp_path, monkeypatch):
    destination = tmp_path / "thumbnails"
    destination.mkdir()
    monkeypatch.setattr(server, "_thumbnail_dir", lambda: destination)
    return destination


def test_building_the_url_does_not_decode_the_image(tmp_path, thumb_dir):
    """The metadata path must not touch pixels: that was the whole stall."""
    record = _record(tmp_path)

    url = server._thumbnail_url(record)

    assert url.startswith("/thumbs/item/1/")
    assert list(thumb_dir.iterdir()) == [], "a miniatura foi gerada na montagem do JSON"


def test_a_missing_thumbnail_is_generated_when_it_is_requested(tmp_path, thumb_dir):
    record = _record(tmp_path)
    url = server._thumbnail_url(record)
    server._backend = None
    backend = type("Backend", (), {"get_record": staticmethod(lambda idx: record), "index_of_db_id": staticmethod(lambda _: 0)})()

    import server as module

    module._backend = backend
    try:
        response = _get(url)
    finally:
        module._backend = None

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    # Kept in the library's pack, not as a file of its own (tests/test_thumbnail_pack.py).
    assert (thumb_dir / "pack.bin").is_file()
    assert not list(thumb_dir.glob("*.jpg"))


def test_a_stale_index_is_refused_instead_of_serving_another_photo(tmp_path, thumb_dir):
    """The key comes from the source bytes, so it catches a shifted index.

    Record indexes are positional: reindexing moves them. Without this check a
    bookmarked URL would quietly return whatever photo now sits at that slot.
    """
    record = _record(tmp_path)
    other = tmp_path / "other.jpg"
    Image.new("RGB", (100, 100), (10, 10, 10)).save(other)
    outra = _index_record(0, 99, "other.jpg", str(other))
    url = server._thumbnail_url(record)

    import server as module

    module._backend = type("Backend", (), {"get_record": staticmethod(lambda idx: outra), "index_of_db_id": staticmethod(lambda _: 0)})()
    try:
        response = _get(url)
    finally:
        module._backend = None

    assert response.status_code == 404
    assert list(thumb_dir.iterdir()) == []


def test_generation_is_atomic_so_a_reader_never_sees_a_partial_file(tmp_path, thumb_dir):
    """Concurrent requests for the same missing thumbnail must not tear.

    On-demand generation makes this race ordinary: a cold collection fires many
    parallel requests. Writing straight to the destination would let a reader
    open a half-written JPEG.
    """
    source = tmp_path / "photo.jpg"
    Image.new("RGB", (900, 600), (200, 40, 40)).save(source)
    destination = thumb_dir / "abc.jpg"
    visto: list[bytes] = []

    original = server._generate_image_thumbnail

    def espiar(image_path, thumb_path):
        original(image_path, thumb_path)
        # Enquanto o arquivo temporário existe, o destino ainda não pode existir.
        visto.append(b"partial" if destination.exists() else b"clean")

    server._generate_image_thumbnail = espiar
    try:
        server._generate_thumbnail(str(source), destination)
    finally:
        server._generate_image_thumbnail = original

    assert visto == [b"clean"], "o destino apareceu antes de a imagem estar completa"
    assert destination.is_file()
    assert Image.open(destination).size[0] <= 300
    assert not any(p.name.startswith(".") for p in thumb_dir.iterdir()), "sobrou temporário"


def test_concurrent_requests_for_one_item_of_a_pack_build_it_once(tmp_path, thumb_dir, monkeypatch):
    import threading
    import time

    from core.imaging.thumbnail_pack import ThumbnailPack

    source = tmp_path / "photo.jpg"
    Image.new("RGB", (900, 600), (40, 200, 40)).save(source)
    pack = ThumbnailPack(thumb_dir, min_free_bytes=0)
    builds: list[int] = []
    original = server._thumbnail_bytes

    def slow_build(source_path):
        builds.append(1)
        time.sleep(0.2)  # long enough for every caller to arrive meanwhile
        return original(source_path)

    monkeypatch.setattr(server, "_thumbnail_bytes", slow_build)
    served: list[bytes] = []
    callers = [
        threading.Thread(target=lambda: served.append(
            server._library_thumbnail(pack, 1, "ab" * 16, str(source))
        ))
        for _ in range(4)
    ]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(timeout=10)

    assert builds == [1]
    assert len(served) == 4 and len(set(served)) == 1 and served[0][:2] == b"\xff\xd8"
    assert (thumb_dir / "pack.bin").stat().st_size == 24 + len(served[0])  # one record
    assert server._thumbnail_builds == {}
    pack.close()


def test_concurrent_requests_for_one_missing_thumbnail_build_it_once(tmp_path, thumb_dir, monkeypatch):
    """A card loaded twice, two devices, or the warm-up and the gallery at once."""
    import threading
    import time

    source = tmp_path / "photo.jpg"
    Image.new("RGB", (900, 600), (40, 200, 40)).save(source)
    destination = thumb_dir / "abc.jpg"
    builds: list[int] = []
    original = server._generate_image_thumbnail

    def slow_build(image_path, thumb_path):
        builds.append(1)
        time.sleep(0.2)  # long enough for every caller to arrive meanwhile
        original(image_path, thumb_path)

    monkeypatch.setattr(server, "_generate_image_thumbnail", slow_build)
    callers = [
        threading.Thread(target=server._generate_thumbnail, args=(str(source), destination))
        for _ in range(4)
    ]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(timeout=10)

    assert builds == [1]
    assert destination.is_file()
    assert server._thumbnail_builds == {}  # nothing left behind


def _get(path: str):
    import asyncio

    import httpx

    async def run():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)

    return asyncio.run(run())


def test_an_audio_has_no_thumbnail_url(tmp_path, thumb_dir):
    """An audio has no picture: clients show their audio icon, not a broken preview."""
    source = tmp_path / "AUD_0001.mp3"
    source.write_bytes(b"ID3" + b"\0" * 64)

    assert server._thumbnail_url(_index_record(0, 1, "AUD_0001.mp3", str(source))) == ""


@pytest.mark.parametrize("name, body", [
    ("AUD_0001.mp3", b"ID3" + b"\0" * 64),
    # Named as a photo but unreadable: no thumbnail, not a server error.
    ("broken.jpg", b"not an image"),
])
def test_a_file_without_a_picture_is_404_not_500(tmp_path, thumb_dir, name, body):
    source = tmp_path / name
    source.write_bytes(body)
    record = _index_record(0, 1, name, str(source))
    url = f"/thumbs/0/{server._thumbnail_key(str(source))}.jpg"

    import server as module

    module._backend = type("Backend", (), {"get_record": staticmethod(lambda idx: record), "index_of_db_id": staticmethod(lambda _: 0)})()
    try:
        response = _get(url)
    finally:
        module._backend = None

    assert response.status_code == 404
    assert list(thumb_dir.iterdir()) == []
