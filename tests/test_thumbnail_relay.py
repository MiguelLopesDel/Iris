"""Laying the thumbnail pack out again, in gallery order (core/imaging/thumbnail_relay.py)."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.catalog import catalog_changes
from core.catalog.indexer_db import init_db
from core.imaging import thumbnail_relay
from core.imaging.thumbnail_pack import HEADER, ThumbnailPack, pack_file
from core.library import library_trash

NOW = 1_700_000_000.0
DAY = 86400
ITEMS = 300


def key(media_id: int, version: int = 0) -> bytes:
    return hashlib.md5(f"{media_id}:{version}".encode()).digest()


def jpeg(media_id: int, version: int = 0) -> bytes:
    return f"<{media_id}:{version}>".encode() * (20 + media_id % 7)


def put(pack: ThumbnailPack, media_id: int, version: int = 0) -> None:
    assert pack.put(media_id, key(media_id, version), jpeg(media_id, version))


@pytest.fixture
def library(tmp_path: Path):
    """A catalogue of ITEMS items (a higher id is newer) and the pack to fill."""
    db = tmp_path / "library.db"
    with init_db(db) as conn:
        conn.executemany(
            "INSERT INTO media (id, arquivo, caminho, file_mtime) VALUES (?, ?, ?, ?)",
            [(i, f"IMG_{i:04}.jpg", f"/m/IMG_{i:04}.jpg", 1000.0 + i) for i in range(1, ITEMS + 1)],
        )
    conn.close()
    pack = ThumbnailPack(tmp_path / "thumbnails", min_free_bytes=0)
    yield SimpleNamespace(db=db, pack=pack, folder=pack.directory)
    pack.close()


@pytest.fixture
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    """The thresholds of a pack of hundreds of megabytes, on one of a few kilobytes."""
    monkeypatch.setattr(thumbnail_relay, "DEAD_BYTES", 1)
    monkeypatch.setattr(thumbnail_relay, "_GAP_BYTES", 0)


def relay(library, *, now: float = NOW, **options) -> thumbnail_relay.Outcome:
    return thumbnail_relay.relay(library.folder, library.db, now=now, **{"min_free_bytes": 0, **options})


def places(library) -> dict[int, tuple[int, int]]:
    with sqlite3.connect(library.folder / "pack.db") as conn:
        return {row[0]: row[1:] for row in conn.execute("SELECT media_id, offset, length FROM thumbnails")}


def delete(library, *ids: int) -> None:
    with sqlite3.connect(library.db) as conn:
        conn.executemany("DELETE FROM media WHERE id = ?", [(i,) for i in ids])
    conn.close()


def pack_files(library) -> list[str]:
    return sorted(p.name for p in library.folder.iterdir() if p.name.endswith(".bin"))


def scatter(library) -> None:
    """Every thumbnail, far from its neighbours of the gallery."""
    for start in range(17):
        for media_id in range(start + 1, ITEMS + 1, 17):
            put(library.pack, media_id)


def test_a_scattered_pack_is_laid_out_newest_first_with_live_items_only(library, small) -> None:
    scatter(library)
    put(library.pack, 150, version=1)  # built again: the first record is nobody's
    assert library.pack.put(149, key(149, 1), b"")  # known to have no picture
    library_trash.move_to_trash(library.db, {10: None, 11: None})
    delete(library, 20, 21, 22)
    before = library.pack.pack_path.stat().st_size

    outcome = relay(library)

    assert outcome.relaid and outcome.bytes_before == before
    held = places(library)
    assert set(held) == set(range(1, ITEMS + 1)) - {20, 21, 22}
    gallery = [i for i in range(ITEMS, 0, -1) if i not in {10, 11, 20, 21, 22, 149}]
    end = 0
    for media_id in [*gallery, 10, 11]:  # what is in the trash comes last
        offset, length = held[media_id]
        assert offset == end
        end = offset + HEADER.size + length
    assert library.pack.pack_path.stat().st_size == end == outcome.bytes_after
    assert b"<20:0>" not in library.pack.pack_path.read_bytes()
    assert pack_files(library) == ["pack.1.bin"]

    # The object open since before the swap serves the same pictures, and goes on storing.
    for media_id in [*gallery, 10, 11]:
        version = int(media_id == 150)
        assert library.pack.get(media_id, key(media_id, version)) == jpeg(media_id, version)
    assert library.pack.get(149, key(149, 1)) == b""
    put(library.pack, 5, version=3)
    assert library.pack.get(5, key(5, 3)) == jpeg(5, 3)
    assert pack_files(library) == ["pack.1.bin"]

    library_trash.restore(library.db, [10])
    assert library.pack.get(10, key(10)) == jpeg(10)


def test_a_pack_in_good_shape_is_left_alone(library, small) -> None:
    """The warm-up's order, then an import with older dates and one of new items."""
    for media_id in range(ITEMS - 20, 0, -1):
        if media_id % 20:
            put(library.pack, media_id)
    for media_id in [*range(20, ITEMS - 20, 20), *range(ITEMS - 19, ITEMS + 1)]:
        put(library.pack, media_id)
    before = library.pack.pack_path.read_bytes()

    assert relay(library).reason == "in good shape"
    assert library.pack.pack_path.read_bytes() == before


def test_a_quarter_of_dead_bytes_is_worth_a_relay_and_less_is_not(library, small) -> None:
    for media_id in range(ITEMS, 0, -1):
        put(library.pack, media_id)
    delete(library, *range(1, 60))
    assert relay(library).reason == "in good shape"
    delete(library, *range(60, 95))
    assert relay(library, now=NOW + 8 * DAY).relaid
    assert len(places(library)) == ITEMS - 94


def test_the_layout_is_looked_at_once_per_interval_and_only_after_a_change(
    library, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(library.pack, 1)
    looked: list[int] = []
    measure = thumbnail_relay._Relay.measure
    monkeypatch.setattr(thumbnail_relay._Relay, "measure",
                        lambda self, size=None: looked.append(1) or measure(self, size))
    assert relay(library).reason == "in good shape"
    assert relay(library, now=NOW + 6 * DAY).reason == "not due"
    assert relay(library, now=NOW + 8 * DAY).reason == "not due"  # nothing changed
    assert len(looked) == 1
    with sqlite3.connect(library.db) as conn:
        before = catalog_changes.current(conn)
        conn.execute("DELETE FROM media WHERE id = 2")
        conn.commit()
        assert catalog_changes.current(conn) != before
    assert relay(library, now=NOW + 8 * DAY).reason == "in good shape"
    assert len(looked) == 2


def test_nothing_is_created_where_there_is_no_pack(library) -> None:
    assert relay(library).reason == "missing"
    assert not library.folder.exists()


def test_a_relay_stopped_halfway_goes_on_from_there(library, small, monkeypatch) -> None:
    monkeypatch.setattr(thumbnail_relay, "_BATCH", 60)
    scatter(library)
    read: list[int] = []
    record = thumbnail_relay.read_record
    monkeypatch.setattr(thumbnail_relay, "read_record",
                        lambda fd, offset, *rest: read.append(offset) or record(fd, offset, *rest))
    turns = iter([True] * 9)  # five batches measured, then two copied of 60 (asked twice each)

    assert relay(library, proceed=lambda: next(turns, False)).reason == "stopped"
    copied = len(read)
    assert 0 < copied < ITEMS
    assert pack_files(library) == ["pack.1.bin", "pack.bin"]
    assert library.pack.get(1, key(1)) == jpeg(1)  # the old pack goes on serving

    delete(library, 299, 30)  # one already copied, one still to come
    put(library.pack, 298, version=1)  # built again after its copy
    assert relay(library, now=NOW + DAY / 24).relaid  # no second measure, not a new interval

    assert len(read) - copied < ITEMS
    assert 299 not in places(library) and 30 not in places(library)
    data = library.pack.pack_path.read_bytes()
    assert b"<299:0>" not in data and b"<30:0>" not in data
    assert library.pack.get(298, key(298, 1)) == jpeg(298, 1)
    for media_id in (1, 100, 200, 300):
        assert library.pack.get(media_id, key(media_id)) == jpeg(media_id)
    assert pack_files(library) == ["pack.1.bin"]


def test_turning_the_rewrite_off_removes_an_unfinished_one(library, small, monkeypatch) -> None:
    monkeypatch.setattr(thumbnail_relay, "_BATCH", 60)
    scatter(library)
    turns = iter([True] * 9)
    assert relay(library, proceed=lambda: next(turns, False)).reason == "stopped"
    assert relay(library, every_days=0).reason == "not due"
    assert pack_files(library) == ["pack.bin"]
    assert library.pack.get(1, key(1)) == jpeg(1)


def test_a_disk_without_room_is_left_alone(library, small, monkeypatch) -> None:
    scatter(library)
    assert relay(library, min_free_bytes=1 << 62).reason == "no room"
    assert pack_files(library) == ["pack.bin"]

    # Room at the start, none later: what was written goes.
    monkeypatch.setattr(thumbnail_relay, "_BATCH", 60)
    left = iter([1 << 40, 1 << 40])
    monkeypatch.setattr(thumbnail_relay._Relay, "_free_bytes", lambda self: next(left, 0))
    put(library.pack, 1, version=1)
    assert relay(library, now=NOW + 8 * DAY).reason == "no room"
    assert pack_files(library) == ["pack.bin"]
    for media_id in range(2, ITEMS + 1):
        assert library.pack.get(media_id, key(media_id)) == jpeg(media_id)


def test_what_is_stored_just_before_the_swap_is_in_the_new_pack(library, small, monkeypatch) -> None:
    scatter(library)
    last = thumbnail_relay._Relay._blank_deleted  # the last thing done before taking the lock

    def meanwhile(self, *args) -> None:
        last(self, *args)
        with sqlite3.connect(library.db) as conn:
            conn.execute("INSERT INTO media (id, arquivo, caminho) VALUES (900, 'IMG_0900.jpg', '/m/IMG_0900.jpg')")
        conn.close()
        put(library.pack, 900)
        put(library.pack, 901)  # of no item
        put(library.pack, 5, version=1)
        assert library.pack.put(6, key(6, 1), b"")

    monkeypatch.setattr(thumbnail_relay._Relay, "_blank_deleted", meanwhile)
    assert relay(library).relaid
    assert library.pack.get(900, key(900)) == jpeg(900)
    assert library.pack.get(901, key(901)) is None
    assert library.pack.get(5, key(5, 1)) == jpeg(5, 1)
    assert library.pack.get(6, key(6, 1)) == b""


def test_a_damaged_record_is_left_behind(library, small) -> None:
    scatter(library)
    offset, _ = places(library)[7]
    with open(library.pack.pack_path, "r+b") as handle:
        handle.seek(offset + HEADER.size)
        handle.write(b"X")
    assert relay(library).relaid
    assert 7 not in places(library)  # built again when asked for
    assert library.pack.get(8, key(8)) == jpeg(8)


def test_a_disk_that_cannot_be_read_keeps_the_old_pack(library, small, monkeypatch) -> None:
    scatter(library)

    def broken(*_):
        raise OSError(5, "Input/output error")

    with monkeypatch.context() as patch:
        patch.setattr(thumbnail_relay, "read_record", broken)
        assert relay(library).reason.startswith("failed")
    assert library.pack.get(1, key(1)) == jpeg(1)
    assert relay(library).relaid  # goes on once the disk answers


def test_a_swap_between_the_lookup_and_the_open_is_looked_up_again(library, small) -> None:
    scatter(library)
    reader = ThumbnailPack(library.folder)  # its file is not open yet
    lookup = reader.lookup

    def slow(media_id: int):
        found = lookup(media_id)
        if pack_file(library.folder, 0).exists():
            assert relay(library).relaid
        return found

    reader.lookup = slow
    assert reader.get(3, key(3)) == jpeg(3)
    reader.close()


_CRASH = r'''
import os, shutil, sys
from pathlib import Path

from core.imaging import thumbnail_relay
from core.imaging.thumbnail_pack import ThumbnailPack
sys.path.insert(0, sys.argv[2])
from test_thumbnail_relay import NOW, DAY, jpeg, key

thumbnail_relay.DEAD_BYTES, thumbnail_relay.DEAD_SHARE = 1, 0.01  # one of twelve is enough
thumbnail_relay._BATCH = 4
root = Path(sys.argv[1])
ITEMS, GONE = 12, 6


def lay(folder, now):
    return thumbnail_relay.relay(folder / "thumbnails", folder / "library.db", now=now, min_free_bytes=0)


def crash_at(folder, line):
    """The process dies before the n-th line of the module runs; False when it got to the end."""
    pid = os.fork()
    if pid == 0:
        left = [line]

        def trace(frame, event, arg):
            if frame.f_code.co_filename != thumbnail_relay.__file__:
                return None
            if event == "line":
                left[0] -= 1
                if left[0] == 0:
                    os._exit(9)
            return trace

        sys.settrace(trace)
        outcome = lay(folder, NOW)
        os._exit(0 if outcome.relaid else 1)
    status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    assert status in (0, 9), status
    return status == 9


def check(folder, when):
    pack = ThumbnailPack(folder / "thumbnails", min_free_bytes=0)
    for media_id in set(range(1, ITEMS + 1)) - {GONE}:
        assert pack.get(media_id, key(media_id)) == jpeg(media_id), (when, media_id)
    path = pack.pack_path
    pack.close()
    return path


line, swapped = 1, 0
while True:
    folder = root / f"crash{line}"
    shutil.copytree(root / "template", folder)
    if not crash_at(folder, line):
        break
    swapped += check(folder, ("after the crash", line)).name != "pack.bin"
    lay(folder, NOW + 60)           # goes on, or removes what was left
    lay(folder, NOW + 8 * DAY)      # whatever state the crash left, the next interval ends well
    path = check(folder, ("after going on", line))
    assert path.name == "pack.1.bin", (line, path)
    assert b"<6:0>" not in path.read_bytes(), line
    assert [p.name for p in (folder / "thumbnails").glob("*.bin")] == ["pack.1.bin"], line
    shutil.rmtree(folder)
    line += 1
assert line > 100 and swapped, (line, swapped)
print("crashed at", line - 1, "lines,", swapped, "after the swap")
'''


def test_a_crash_at_any_line_leaves_a_usable_pack(library, tmp_path: Path) -> None:
    for media_id in (3, 11, 7, 1, 9, 5, 12, 2, 10, 6, 4, 8):
        put(library.pack, media_id)
    delete(library, 6, *range(13, ITEMS + 1))
    library.pack.close()
    template = tmp_path / "crashes" / "template"
    template.mkdir(parents=True)
    os.rename(library.folder, template / "thumbnails")
    os.rename(library.db, template / "library.db")
    here = Path(__file__).resolve().parent
    done = subprocess.run(
        [sys.executable, "-c", _CRASH, str(tmp_path / "crashes"), str(here)],
        capture_output=True, text=True, timeout=600,
        env={**os.environ, "PYTHONPATH": str(here.parent), "OPENBLAS_NUM_THREADS": "1"},
    )
    print(done.stdout)
    assert done.returncode == 0, done.stdout + done.stderr


_OTHER_PROCESS = r'''
import sys, time
from pathlib import Path
from core.imaging.thumbnail_pack import ThumbnailPack
sys.path.insert(0, sys.argv[3])
from test_thumbnail_relay import jpeg, key

role, folder, stop = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[2]).parent / "stop"
pack = ThumbnailPack(folder, min_free_bytes=0)
rounds = 0
print("ready", flush=True)
while not stop.exists():
    rounds += 1
    if role == "read":
        for media_id in range(1, 201):  # nobody writes these: always there, always right
            assert pack.get(media_id, key(media_id)) == jpeg(media_id), (rounds, media_id)
    else:
        for media_id in range(201, 301):
            assert pack.put(media_id, key(media_id, rounds), jpeg(media_id, rounds))
            assert pack.get(media_id, key(media_id, rounds)) == jpeg(media_id, rounds), (rounds, media_id)
print(rounds)
'''


def test_readers_and_writers_in_other_processes_never_notice_a_swap(library, monkeypatch) -> None:
    monkeypatch.setattr(thumbnail_relay, "DEAD_BYTES", 0)
    monkeypatch.setattr(thumbnail_relay, "DEAD_SHARE", 0)  # always worth it
    monkeypatch.setattr(thumbnail_relay, "_BATCH", 60)
    scatter(library)
    here = Path(__file__).resolve().parent
    others = [
        subprocess.Popen(
            [sys.executable, "-c", _OTHER_PROCESS, role, str(library.folder), str(here)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**os.environ, "PYTHONPATH": str(here.parent)},
        )
        for role in ("read", "read", "write")
    ]
    errors: list[BaseException] = []
    done = threading.Event()

    def read_here() -> None:
        try:
            while not done.is_set():
                for media_id in range(1, 201):
                    assert library.pack.get(media_id, key(media_id)) == jpeg(media_id)
        except BaseException as exc:  # reported below
            errors.append(exc)

    reader = threading.Thread(target=read_here)
    try:
        for other in others:
            assert other.stdout.readline() == "ready\n", other.stderr.read()
        reader.start()
        swaps, deadline = 0, time.monotonic() + 4
        while time.monotonic() < deadline:
            swaps += relay(library, now=NOW + swaps * 8 * DAY).relaid
    finally:
        (library.folder.parent / "stop").touch()
        done.set()
        if reader.is_alive():
            reader.join()
        results = [other.communicate(timeout=60) for other in others]
    assert errors == []
    for other, (out, err) in zip(others, results, strict=True):
        assert other.returncode == 0, err
        assert int(out) > 1
    assert swaps > 5
    assert len(pack_files(library)) == 1


def test_the_server_relays_only_while_idle_and_stops_for_a_visitor(
    library, small, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    import server

    scatter(library)
    settings = {"catalog_rewrite_every_days": SimpleNamespace(value=7)}
    monkeypatch.setattr(server, "list_users", lambda path: [SimpleNamespace(db_path=library.db)])
    monkeypatch.setattr(server.instance_settings, "resolve_all", lambda path: settings)
    monkeypatch.setattr(server.app.state, "backup_service", SimpleNamespace(running=False), raising=False)
    monkeypatch.setattr(server, "_relay_gate", SimpleNamespace(busy=lambda: False))
    monkeypatch.setattr(server, "_relay_thread", None)
    monkeypatch.setattr(server.thumbnail_relay, "_BATCH", 60)
    monkeypatch.setattr(thumbnail_relay, "MIN_FREE_BYTES", 0)

    def upkeep() -> None:
        server._relay_idle_thumbnails()
        if server._relay_thread is not None:
            server._relay_thread.join(timeout=30)

    TestClient(server.app).get("/login")
    upkeep()
    assert server._relay_thread is None and pack_files(library) == ["pack.bin"]  # just used

    monkeypatch.setattr(server, "_last_request", time.monotonic() - 16 * 60)
    record = thumbnail_relay.read_record
    with monkeypatch.context() as patch:
        def visited(*args):
            # Somebody opens Iris during the copy.
            monkeypatch.setattr(server, "_last_request", time.monotonic())
            return record(*args)

        patch.setattr(thumbnail_relay, "read_record", visited)
        upkeep()
    assert pack_files(library) == ["pack.1.bin", "pack.bin"]

    monkeypatch.setattr(server, "_last_request", time.monotonic() - 16 * 60)
    monkeypatch.setattr(server.app.state.backup_service, "running", True)
    upkeep()
    assert pack_files(library) == ["pack.1.bin", "pack.bin"]  # a backup comes first

    monkeypatch.setattr(server.app.state.backup_service, "running", False)
    upkeep()
    assert pack_files(library) == ["pack.1.bin"]
    assert library.pack.get(3, key(3)) == jpeg(3)
