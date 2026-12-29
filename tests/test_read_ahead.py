"""Read-ahead fills the gaps between requests, within a budget, and only when on (core/search/read_ahead.py)."""

from __future__ import annotations

import asyncio
import contextvars
import re
import sqlite3
import threading
import time

import httpx
import pytest

import server
from core.accounts.users_db import create_user
from core.catalog import catalog_changes, record_catalog
from core.catalog.indexer_db import init_db
from core.catalog.record_catalog import short_column_reads, word_index_reads
from core.imaging.thumbnail_pack import HEADER, key_bytes, open_pack
from core.instance.polite import Foreground
from core.search import read_ahead, text_index
from core.search.backend import create_backend
from core.search.backend_registry import BackendRegistry
from core.search.read_ahead import Call, Read, ReadAhead, SetWindows


def _file(tmp_path, name: str, size: int) -> str:
    path = tmp_path / name
    path.write_bytes(b"x" * size)
    return str(path)


def _ahead(requests: Foreground | None = None, **kwargs) -> ReadAhead:
    return ReadAhead(requests=requests or Foreground(quiet_s=0), record_reads=True, chunk=64 * 1024, **kwargs)


def test_reads_the_ranges_planned(tmp_path):
    small, video = _file(tmp_path, "a.jpg", 10_000), _file(tmp_path, "b.mp4", 1_000_000)
    ahead = _ahead()
    ahead.schedule("s", lambda: [Read(small), Read(video, 0, 100_000), Read(video, -50_000)], budget=10**9)
    assert ahead.run_pending() == 1
    assert ahead.stats.reads == [(small, 0, 10_000), (video, 0, 100_000), (video, 950_000, 1_000_000)]


def test_budget_caps_the_bytes_read(tmp_path):
    files = [_file(tmp_path, f"{i}.jpg", 300_000) for i in range(4)]
    ahead = _ahead()
    ahead.schedule("s", lambda: [Read(f) for f in files], budget=500_000)
    ahead.run_pending()
    assert ahead.stats.bytes_read == 500_000
    assert [r[0] for r in ahead.stats.reads] == files[:2]


def test_nothing_runs_while_a_request_is_in_progress(tmp_path):
    path = _file(tmp_path, "a.jpg", 200_000)
    requests = Foreground(quiet_s=0)
    ahead = _ahead(requests, poll_s=0.005)
    ahead.start()
    try:
        with requests.active():
            ahead.schedule("s", lambda: [Read(path)], budget=10**9)
            time.sleep(0.2)
            assert ahead.stats.bytes_read == 0
        deadline = time.monotonic() + 2
        while ahead.stats.bytes_read < 200_000 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ahead.stats.bytes_read == 200_000
    finally:
        ahead.stop()


def test_a_request_stops_a_running_read_after_one_chunk(tmp_path):
    """A request arriving mid-file finds at most one chunk read after it, and the rest waits."""
    path = _file(tmp_path, "a.jpg", 1_000_000)

    class ArrivesAfterFirstChunk:
        def busy(self):
            return ahead.stats.bytes_read > 0

    ahead = _ahead(ArrivesAfterFirstChunk(), poll_s=0.005, max_age_s=0.2)
    ahead.schedule("s", lambda: [Read(path)], budget=10**9)
    ahead.run_pending()
    assert ahead.stats.bytes_read == 64 * 1024  # one chunk; then it waited and was dropped
    assert ahead.stats.dropped_old == 1


def test_a_newer_read_ahead_of_the_session_replaces_the_waiting_one(tmp_path):
    first, second = _file(tmp_path, "a.jpg", 1000), _file(tmp_path, "b.jpg", 1000)
    ahead = _ahead()
    ahead.schedule("s", lambda: [Read(first)], budget=10**6)
    ahead.schedule("s", lambda: [Read(second)], budget=10**6)
    ahead.schedule("other", lambda: [Read(first)], budget=10**6)
    assert ahead.run_pending() == 2
    assert sorted(r[0] for r in ahead.stats.reads) == [first, second]
    assert ahead.stats.replaced == 1


def test_a_newer_read_ahead_stops_the_running_one(tmp_path):
    path = _file(tmp_path, "a.jpg", 1_000_000)
    ahead = _ahead()

    def plan():
        yield Read(path, 0, 64 * 1024)
        ahead.schedule("s", lambda: [], budget=1)  # the person moved on
        yield Read(path, 64 * 1024)

    ahead.schedule("s", plan, budget=10**9)
    ahead._run(ahead._take(wait=False))
    # The chunk under way is finished; the rest of the file is not read.
    assert ahead.stats.bytes_read == 2 * 64 * 1024


def test_off_reads_nothing(tmp_path):
    path = _file(tmp_path, "a.jpg", 1000)
    on = [False]
    ahead = _ahead(enabled=lambda: on[0])
    assert not ahead.schedule("s", lambda: [Read(path)], budget=10**6)
    on[0] = True
    ahead.schedule("s", lambda: [Read(path)], budget=10**6)
    on[0] = False  # turned off before it ran
    ahead.run_pending()
    assert ahead.stats.bytes_read == 0


def test_dropped_when_too_old_or_the_machine_is_busy(tmp_path):
    path = _file(tmp_path, "a.jpg", 1000)
    now = [0.0]
    ahead = _ahead(clock=lambda: now[0], max_age_s=5)
    ahead.schedule("s", lambda: [Read(path)], budget=10**6)
    now[0] = 6
    ahead.run_pending()
    busy = _ahead(machine_busy=lambda: True)
    busy.schedule("s", lambda: [Read(path)], budget=10**6)
    busy.run_pending()
    assert (ahead.stats.bytes_read, ahead.stats.dropped_old) == (0, 1)
    assert (busy.stats.bytes_read, busy.stats.dropped_busy) == (0, 1)
    # A page of thumbnails is a few reads: worth it on a busy machine too.
    busy.schedule("s", lambda: [Read(path)], budget=10**6, small=True)
    busy.run_pending()
    assert busy.stats.bytes_read == 1000


def test_the_queue_is_bounded(tmp_path):
    ahead = _ahead(max_pending=3)
    for session in range(10):
        ahead.schedule(session, lambda: [], budget=1)
    assert ahead.run_pending() == 3
    assert ahead.stats.dropped_full == 7


def test_a_patient_read_ahead_is_kept_until_done_and_lets_the_others_go_first(tmp_path):
    """Not a guess about the next click: neither age, a busy machine nor a full queue drops it."""
    path = _file(tmp_path, "a.jpg", 1000)
    now = [0.0]
    ahead = _ahead(machine_busy=lambda: True, clock=lambda: now[0], max_age_s=5, max_pending=1)
    done: list[object] = []

    def piece(number: int) -> Call:
        def run() -> None:
            done.append(number)
            if number == 0:  # someone opens a page meanwhile
                ahead._machine_busy = lambda: False
                ahead.schedule("person", lambda: [Call(lambda: done.append("page")), Read(path)], budget=10**9)

        return Call(run)

    ahead.schedule("library", lambda: map(piece, range(3)), budget=1, patient=True)
    ahead.schedule("a", lambda: [Read(path)], budget=10**9)
    ahead.schedule("b", lambda: [Read(path)], budget=10**9)
    assert ahead.stats.dropped_full == 1  # a guess, not the older patient one
    now[0] = 60.0
    ahead.run_pending()

    assert done == [0, "page", 1, 2]
    assert ahead.stats.dropped_old == 1  # the other guess


def test_a_patient_read_ahead_waits_for_requests():
    busy = [True, True, True, False]
    done: list[int] = []

    class Requests:
        def busy(self):
            return busy.pop(0) if busy else False

    ahead = _ahead(Requests(), poll_s=0.001, max_age_s=0)
    ahead.schedule("library", lambda: [Call(lambda: done.append(len(busy)))], budget=1, patient=True)
    ahead.run_pending()
    assert done == [0]


def test_the_plan_runs_in_the_scheduling_context():
    library = contextvars.ContextVar("library", default=None)
    seen = []
    ahead = _ahead()
    token = library.set("alice")
    ahead.schedule("s", lambda: [Call(lambda: seen.append(library.get()))], budget=1)
    library.reset(token)
    ahead.run_pending()
    assert seen == ["alice"]


def test_neighbours_follow_the_direction_and_merge_a_viewer_burst():
    now = [0.0]
    sets = SetWindows(clock=lambda: now[0], burst_s=0.5)
    sets.remember("s", list(range(100, 200)), 0, 60)
    assert sets.opened("s", 999) == []
    assert sets.opened("s", 150) == [151, 149, 152, 148]
    # The app's pager asks for both neighbours with the item: one opening.
    assert sets.opened("s", 151) == [152, 149, 153, 148]
    assert sets.opened("s", 149) == [152, 148, 153, 147]
    now[0] = 2  # swiped forward: its pager asks for the one after the next
    assert sets.opened("s", 152) == [153, 154, 151]
    now[0] = 4
    assert sets.opened("s", 150) == [149, 148, 151]
    assert SetWindows().opened("unknown", 1) == []


def test_window_is_bounded_around_the_page_served():
    sets = SetWindows(window=100)
    sets.remember("s", list(range(10_000)), 5000, 5060)
    assert sets.opened("s", 5059) == [5060, 5058, 5061, 5057]
    assert sets.opened("s", 4000) == []


# ── The server's routes ──────────────────────────────────────────────────────


def _get(path: str, **params):
    async def run():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path, params=params)

    response = asyncio.run(run())
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def library(tmp_path, monkeypatch):
    """40 photos with thumbnails; a fresh read-ahead that runs only when asked."""
    db = tmp_path / "iris.db"
    init_db(db).close()
    media = tmp_path / "media"
    media.mkdir()
    thumbs = tmp_path / "thumbnails"
    thumbs.mkdir()
    with sqlite3.connect(db) as conn:
        for i in range(40):
            path = media / f"IMG_{i:04}.jpg"
            path.write_bytes(b"p" * (1000 + i))
            conn.execute(
                "INSERT INTO media (arquivo, caminho, file_size, file_mtime, texto_extraido)"
                " VALUES (?, ?, ?, ?, 'praia')",
                (path.name, str(path), 1000 + i, 1.7e9 + i),
            )
    backend = create_backend(db_path=str(db), media_root=str(media), load_model=False)
    for record in backend.get_all_records():
        (thumbs / f"{server._thumbnail_key(record.resolved_path)}.jpg").write_bytes(b"t" * 100)
    monkeypatch.setattr(server, "_backend", backend)
    monkeypatch.setattr(server, "_THUMB_DIR", thumbs)
    ahead = ReadAhead(requests=Foreground(quiet_s=0), record_reads=True)
    monkeypatch.setattr(server, "_read_ahead", ahead)
    monkeypatch.setattr(server, "_read_ahead_sets", SetWindows())
    monkeypatch.setattr(server, "_read_ahead_switch", [float("inf"), True])
    server._invalidate_view_caches()
    yield backend, ahead, thumbs
    server._invalidate_view_caches()


def _read(ahead) -> set[str]:
    return {path for path, _, _ in ahead.stats.reads}


def test_a_page_warms_the_next_pages_thumbnails(library):
    backend, ahead, thumbs = library
    page = _get("/api/records", page=1, per_page=12, light=1)
    nxt = _get("/api/records", page=2, per_page=12, light=1)  # also schedules page 3
    ahead.stats.reads.clear()
    ahead._pending.clear()
    _get("/api/records", page=1, per_page=12, light=1)
    ahead.run_pending()
    wanted = {str(thumbs / r["thumbnail_url"].rsplit("/", 1)[1]) for r in nxt["records"]}
    shown = {str(thumbs / r["thumbnail_url"].rsplit("/", 1)[1]) for r in page["records"]}
    assert wanted <= _read(ahead)
    assert not shown & _read(ahead)


def test_thumbnails_in_the_pack_are_read_from_it(library):
    backend, ahead, thumbs = library
    pack = open_pack(thumbs)
    nxt = _get("/api/records", page=2, per_page=12, light=1)
    files = set()
    for r in nxt["records"]:
        record = backend.get_record(r["index"])
        key = server._record_thumbnail_key(record)
        pack.put(record.db_id, key_bytes(key), b"j" * 50)
        files.add(str(thumbs / f"{key}.jpg"))
    ahead.stats.reads.clear()
    ahead._pending.clear()
    _get("/api/records", page=1, per_page=12, light=1)
    ahead.run_pending()
    from_pack = [end - start for path, start, end in ahead.stats.reads if path == str(pack.pack_path)]
    assert from_pack == [len(nxt["records"]) * (HEADER.size + 50)]  # stored together: one read
    assert not files & _read(ahead)  # their files of before the pack are left alone


def test_opening_an_item_warms_its_neighbours_in_the_set(library):
    backend, ahead, _ = library
    page = _get("/api/records", page=1, per_page=12)  # light lists carry no path
    ahead._pending.clear()
    opened = page["records"][5]
    _get(f"/api/records/{opened['index']}")
    ahead.run_pending()
    near = {page["records"][i]["resolved_path"] for i in (3, 4, 6, 7)}
    assert near <= _read(ahead)
    assert opened["resolved_path"] not in _read(ahead)


def _traced_reads(db, monkeypatch, table: str = "media", **kwargs) -> list[str]:
    """The statements ``short_column_reads`` runs over ``table``, its pieces all done."""
    statements: list[str] = []
    real = sqlite3.connect

    def connect(*args, **options):
        conn = real(*args, **options)
        conn.set_trace_callback(statements.append)
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(record_catalog.sqlite3, "connect", connect)
        for read in short_column_reads(db, **kwargs):
            read()
    return [s for s in statements if f"COUNT(*) FROM {table} " in s]


def test_the_short_columns_are_read_through_newest_first(library, monkeypatch):
    """Scattered items cost a disk seek each on this index; in order it is one run."""
    db = library[0].engine.db_path
    reads = _traced_reads(db, monkeypatch, step=15)
    assert [tuple(map(int, re.findall(r"id > (-?\d+) AND id <= (\d+)", s)[0])) for s in reads] == [
        (25, 40), (10, 25), (-5, 10),
    ]
    with sqlite3.connect(db) as conn:
        for statement in reads:
            plan = " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {statement}"))
            assert "USING COVERING INDEX idx_media_cold" in plan


def test_the_word_index_sizes_are_read_with_the_short_columns(library, monkeypatch):
    """Ranking a common word asks for the size of every hit: far-off pages, read in order here."""
    db = library[0].engine.db_path
    with sqlite3.connect(db) as conn:  # the items came in after the index was made
        text_index.follow(conn, catalog_changes.current, catalog_changes.since)
    sizes = _traced_reads(db, monkeypatch, text_index.SIZES, step=15)
    assert len(sizes) == 3
    with sqlite3.connect(db) as conn:
        assert sum(conn.execute(statement).fetchone()[0] for statement in sizes) == 40


def test_the_word_index_is_read_whole_in_pieces_and_bounded(library, tmp_path):
    db = library[0].engine.db_path
    with sqlite3.connect(db) as conn:
        record_catalog.text_index.ensure(conn)
        rows = conn.execute(f"SELECT COUNT(*) FROM {record_catalog.text_index.PAGES}").fetchone()[0]
    assert rows > 1

    def pieces(path, **kwargs) -> int:
        return sum(1 for read in word_index_reads(path, **kwargs) if read() is None)

    # The last piece is the one that comes back short: it says the index ended.
    assert pieces(db, pages=1) == rows + 1
    assert pieces(db, pages=rows + 1) == 1
    ticks = iter(range(100))  # each piece takes a second
    assert pieces(db, pages=1, seconds=1, clock=lambda: next(ticks)) == 1
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    assert pieces(empty) == 0


def test_reading_the_short_columns_is_bounded(library, tmp_path, monkeypatch):
    db = library[0].engine.db_path
    assert len(_traced_reads(db, monkeypatch, step=10, items=20)) == 2
    ticks = iter(range(100))  # each piece takes a second
    assert len(_traced_reads(db, monkeypatch, step=10, seconds=3, clock=lambda: next(ticks))) == 3
    empty = tmp_path / "empty.db"
    init_db(empty).close()
    assert _traced_reads(empty, monkeypatch) == []


def test_opening_a_library_reads_its_short_columns(library, tmp_path, monkeypatch):
    """Once per backend built, in the background; none when read-ahead is off."""
    _, ahead, _ = library
    users_db = tmp_path / "users.db"
    user = create_user(users_db, tmp_path, username="alice", password_hash="hash")
    read: list[str] = []
    monkeypatch.setattr(
        server, "short_column_reads", lambda db_path: [lambda: read.append(str(db_path))] * 2
    )
    monkeypatch.setattr(ahead, "_enabled", server._read_ahead_enabled)  # as the server makes it
    registry = BackendRegistry(users_db, load_model=False, on_new_backend=server._library_opened)

    registry.get(user.id)
    assert read == []  # not on the request that opens it
    ahead.run_pending()
    assert read == [str(user.db_path)] * 2
    registry.get(user.id)
    assert ahead.run_pending() == 0

    monkeypatch.setattr(server, "_read_ahead_switch", [float("inf"), False])
    registry.invalidate(user.id)
    registry.get(user.id)
    assert ahead.run_pending() == 0


@pytest.mark.parametrize(("mode", "load_model", "expected"), [
    ("always", True, ["short", "words", "vectors"]),
    ("always", False, ["short"]),
    ("auto", True, ["short"]),
])
def test_opening_a_library_reads_what_a_search_needs_when_the_search_model_is_kept_ready(
    library, tmp_path, monkeypatch, mode, load_model, expected
):
    """After the short columns, which every list reads."""
    _, ahead, _ = library
    read: list[str] = []
    monkeypatch.setattr(server, "_LOAD_MODEL", load_model)
    monkeypatch.setattr(server.model_host, "policy", lambda: server.model_host.Policy(mode=mode))
    monkeypatch.setattr(server, "short_column_reads", lambda _db: [lambda: read.append("short")])
    monkeypatch.setattr(server, "word_index_reads", lambda _db: [lambda: read.append("words")])
    monkeypatch.setattr(server.vector_sidecar, "cold_spans", lambda _db: read.append("vectors") or [])

    server._library_opened(tmp_path / "iris.db")
    ahead.run_pending()
    assert read == expected


def test_read_ahead_off_schedules_nothing(library, monkeypatch):
    _, ahead, _ = library
    monkeypatch.setattr(server, "_read_ahead_switch", [float("inf"), False])
    page = _get("/api/records", page=1, per_page=12, light=1)
    _get(f"/api/records/{page['records'][5]['index']}")
    assert ahead.stats.scheduled == 0


def test_the_setting_exists_and_defaults_on(tmp_path, monkeypatch):
    from core.instance import instance_settings

    monkeypatch.delenv("IRIS_READ_AHEAD", raising=False)
    assert instance_settings.resolve_all(tmp_path / "users.db")["read_ahead"].value == "on"
    monkeypatch.setenv("IRIS_READ_AHEAD", "off")
    assert instance_settings.resolve_all(tmp_path / "users.db")["read_ahead"].value == "off"


def test_requests_are_counted_while_in_progress(library):
    seen = []
    real = read_ahead.REQUESTS.active

    def active():
        seen.append(True)
        return real()

    read_ahead.REQUESTS.active = active
    try:
        _get("/api/records", page=1, per_page=12, light=1)
    finally:
        read_ahead.REQUESTS.active = real
    assert seen


def test_reads_close_to_each_other_become_one():
    reads = [Read("b", 0, 10), Read("a", 500, 10), Read("a", 0, 10), Read("a", 100, 50), Read("c")]
    assert read_ahead.joined(reads, gap=100) == [Read("a", 0, 150), Read("a", 500, 10), Read("b", 0, 10), Read("c")]


def test_a_page_asks_for_its_own_thumbnails_at_once(library, monkeypatch):
    backend, _, thumbs = library
    pack = open_pack(thumbs)
    for record in backend.get_all_records():
        pack.put(record.db_id, key_bytes(server._record_thumbnail_key(record)), b"j" * 50)
    asked = []
    done = threading.Event()

    def advise(_fd, offset, length, _advice):
        asked.append((offset, length))
        done.set()

    monkeypatch.setattr(read_ahead.os, "posix_fadvise", advise)
    _get("/api/records", page=1, per_page=12, light=1)
    assert done.wait(5)
    assert len(asked) == 1 and asked[0][1] == 12 * (HEADER.size + 50)


def test_asking_if_something_changed_leaves_read_ahead_its_quiet(library, monkeypatch):
    requests = Foreground(quiet_s=60)
    monkeypatch.setattr(read_ahead, "REQUESTS", requests)
    _get("/api/records/version")
    assert not requests.busy()
    _get("/api/records", page=1, per_page=12, light=1)
    assert requests.busy()


def test_a_long_stretch_is_asked_for_in_pieces_the_kernel_takes_whole(tmp_path, monkeypatch):
    path = _file(tmp_path, "pack", 1_000_000)
    asked = []
    monkeypatch.setattr(read_ahead.os, "posix_fadvise", lambda _fd, start, length, _a: asked.append((start, length)))
    read_ahead.PageReads(budget=600_000).submit(lambda: [Read(path, 1000, 900_000)]).result()
    assert asked[0][0] == 1000 and sum(length for _, length in asked) == 600_000
    assert max(length for _, length in asked) <= 128 * 1024
    assert all(a + n == b for (a, n), (b, _) in zip(asked, asked[1:], strict=False))
