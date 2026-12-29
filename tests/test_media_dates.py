"""Media is dated by when it was taken, including media stored before the fixes."""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from core.catalog.indexer_db import init_db
from core.indexing.media_dates import (
    DEVICE_UPLOAD_DATES_REPAIR,
    METADATA_CAPTURE_DATES_REPAIR,
    NAIVE_CAPTURE_LOCAL_REPAIR,
    capture_timestamp,
    metadata_capture_timestamp,
)
from tests.catalog import insert_media

SEPT_29 = datetime(2026, 9, 29, 22, 7, 22, tzinfo=UTC).timestamp()
UPLOADED = datetime(2026, 10, 2, 20, 2, 8, tzinfo=UTC)


def test_capture_time_accepts_the_device_iso_format():
    assert capture_timestamp("2026-09-29T22:07:22Z") == SEPT_29
    assert capture_timestamp("2026-09-29T19:07:22-03:00") == SEPT_29
    assert capture_timestamp("2026-09-29T22:07:22") == SEPT_29


def test_absent_or_implausible_capture_times_are_ignored():
    assert capture_timestamp("") is None
    assert capture_timestamp(None) is None
    assert capture_timestamp("ontem") is None
    assert capture_timestamp("1970-01-01T00:00:00Z") is None
    assert capture_timestamp("2099-01-01T00:00:00Z", now=UPLOADED.timestamp()) is None


@pytest.mark.parametrize("zone", ["America/Sao_Paulo", "Asia/Tokyo", "UTC"])
def test_a_camera_whose_clock_was_never_set_does_not_stop_the_library(tmp_path: Path, monkeypatch, zone: str):
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        for never_set in ("0001-01-01T00:00:00", "9999-12-31T23:59:59"):
            assert capture_timestamp(never_set, naive_is_local=True) is None
            assert capture_timestamp(never_set) is None
        db = tmp_path / "iris.db"
        conn = init_db(db)
        with conn:
            conn.execute("DROP TABLE IF EXISTS applied_repairs")
            insert_media(
                conn,
                "INSERT INTO media (arquivo, caminho, file_mtime, metadata_json) VALUES (?, ?, ?, ?)",
                ("IMG_0001.jpg", "/x/IMG_0001.jpg", 1.7e9,
                 json.dumps({"captured_at": "0001-01-01T00:00:00", "gps": None})),
            )
        conn.close()
        with init_db(db) as conn:
            assert conn.execute("SELECT file_mtime FROM media").fetchone()[0] == 1.7e9
    finally:
        monkeypatch.undo()
        time.tzset()


def _as_from_before_the_fix(conn):
    """A database created before the repair existed carries no record of it."""
    conn.execute("DELETE FROM applied_repairs WHERE name = ?", (DEVICE_UPLOAD_DATES_REPAIR,))


def _insert(conn, library_id, name, file_mtime, captured_at):
    insert_media(conn,
        "INSERT INTO media (arquivo, caminho, library_id, imported_at, file_mtime, metadata_json, embedding) "
        "VALUES (?, ?, ?, ?, ?, ?, NULL)",
        (name, f"/media/{name}", library_id, UPLOADED.isoformat(), file_mtime,
         json.dumps({"kind": "image", "captured_at": captured_at})),
    )


def test_opening_a_library_repairs_device_uploads_dated_by_arrival(tmp_path: Path):
    db = tmp_path / "iris.db"
    conn = init_db(db)
    device = conn.execute(
        "INSERT INTO media_libraries (name, root_path, created_at) VALUES ('device-uploads', '/media', 'x')"
    ).lastrowid
    imported = conn.execute(
        "INSERT INTO media_libraries (name, root_path, created_at) VALUES ('fotos', '/fotos', 'x')"
    ).lastrowid
    arrival = UPLOADED.timestamp() + 1.5
    _insert(conn, device, "dated-by-arrival.jpg", arrival, "2026-09-29T22:07:22Z")
    _insert(conn, device, "already-right.jpg", SEPT_29, "2026-09-29T22:07:22Z")
    _insert(conn, device, "no-capture-time.jpg", arrival, "")
    # Not from a device: its date came from the file and is left alone.
    _insert(conn, imported, "host-import.jpg", arrival, "2026-09-29T22:07:22Z")
    _as_from_before_the_fix(conn)
    conn.commit()
    conn.close()

    for _ in range(2):  # idempotent
        init_db(db).close()

    dates = dict(sqlite3.connect(db).execute("SELECT arquivo, file_mtime FROM media").fetchall())
    assert dates["dated-by-arrival.jpg"] == SEPT_29
    assert dates["already-right.jpg"] == SEPT_29
    assert dates["no-capture-time.jpg"] == arrival
    assert dates["host-import.jpg"] == arrival


def test_the_gallery_backend_repairs_a_library_before_loading_it(tmp_path: Path):
    from core.accounts.auth import hash_password
    from core.accounts.users_db import create_user
    from core.search.backend_registry import BackendRegistry

    data = tmp_path / "data"
    user = create_user(data / "users.db", data, username="ana", password_hash=hash_password("lua cheia no mar"))
    conn = init_db(user.db_path)
    device = conn.execute(
        "INSERT INTO media_libraries (name, root_path, created_at) VALUES ('device-uploads', '/media', 'x')"
    ).lastrowid
    _insert(conn, device, "dated-by-arrival.jpg", UPLOADED.timestamp(), "2026-09-29T22:07:22Z")
    _as_from_before_the_fix(conn)
    conn.commit()
    conn.close()

    BackendRegistry(data / "users.db", load_model=False).get(user.id)

    stored = sqlite3.connect(user.db_path).execute("SELECT file_mtime FROM media").fetchone()[0]
    assert stored == SEPT_29


def test_the_repair_reaches_device_uploads_indexed_with_ai(tmp_path: Path):
    from core.sync.sync_db import ensure_tables

    db = tmp_path / "iris.db"
    conn = init_db(db)
    ensure_tables(conn)
    media = conn.execute(
        "INSERT INTO media_libraries (name, root_path, created_at) VALUES ('media', '/media', 'x')"
    ).lastrowid
    computer = conn.execute(
        "INSERT INTO media_libraries (name, root_path, created_at) VALUES ('fotos-do-computador', '/pc', 'x')"
    ).lastrowid
    arrival = UPLOADED.timestamp() + 2.0
    rows = (
        ("from-phone.jpg", "/media/from-phone.jpg", media, "a" * 64),
        ("host-import.jpg", "/pc/host-import.jpg", computer, "b" * 64),
    )
    for name, path, library, digest in rows:
        insert_media(conn,
            "INSERT INTO media (arquivo, caminho, library_id, imported_at, file_mtime, content_hash, embedding) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (name, path, library, UPLOADED.isoformat(), arrival, digest),
        )
    upload = (
        "INSERT INTO sync_uploads (id, device_id, filename, expected_size, expected_hash, captured_at, "
        "state, temp_path, final_path, created_at, updated_at) "
        "VALUES (?, 'phone', ?, 1, ?, '2026-09-29T22:07:22Z', ?, '/tmp/t', ?, 'x', 'x')"
    )
    # The upload that created the phone's item: ready, its file is the item.
    conn.execute(upload, ("u1", "from-phone.jpg", "a" * 64, "ready", "/media/from-phone.jpg"))
    # The phone later presented the computer's photo: answered "duplicate",
    # with its own capture date and an origin recorded against the import.
    conn.execute(upload, ("u2", "host-import.jpg", "b" * 64, "duplicate", ""))
    host = conn.execute("SELECT id FROM media WHERE arquivo = 'host-import.jpg'").fetchone()[0]
    conn.execute(
        "INSERT INTO media_origins (media_id, device_id, source_id, created_at) VALUES (?, 'phone', 'camera', 'x')",
        (host,),
    )
    _as_from_before_the_fix(conn)
    conn.commit()
    conn.close()

    for _ in range(2):  # idempotent
        init_db(db).close()

    dates = dict(sqlite3.connect(db).execute("SELECT arquivo, file_mtime FROM media").fetchall())
    assert dates["from-phone.jpg"] == SEPT_29
    assert dates["host-import.jpg"] == arrival


def test_the_repair_runs_once_per_database_not_on_every_open(tmp_path: Path, monkeypatch):
    # Every sync request opens the library; the repair scans all of it, so
    # running it each time made uploads crawl as the library grew.
    import core.indexing.media_dates as media_dates

    calls = []
    original = media_dates.repair_device_upload_dates
    monkeypatch.setattr(
        media_dates, "repair_device_upload_dates", lambda conn: calls.append(1) or original(conn)
    )
    db = tmp_path / "iris.db"
    for _ in range(3):
        init_db(db).close()

    assert len(calls) == 1


def test_a_new_library_needs_no_repair_later(tmp_path: Path):
    # New uploads are dated when registered, so a library created by this
    # version is marked repaired from the start and never rescanned.
    db = tmp_path / "iris.db"
    conn = init_db(db)
    device = conn.execute(
        "INSERT INTO media_libraries (name, root_path, created_at) VALUES ('device-uploads', '/media', 'x')"
    ).lastrowid
    arrival = UPLOADED.timestamp() + 1.5
    _insert(conn, device, "registered-later.jpg", arrival, "2026-09-29T22:07:22Z")
    conn.commit()
    conn.close()

    init_db(db).close()

    stored = sqlite3.connect(db).execute("SELECT file_mtime FROM media").fetchone()[0]
    assert stored == arrival


def test_two_connections_opening_a_library_at_once(tmp_path: Path):
    from core.indexing.media_dates import repair_device_upload_dates_once
    from tests.test_sync_db import _OtherConnectionWritesFirst

    db = tmp_path / "iris.db"
    init_db(db).close()
    sqlite3.connect(db).execute("DELETE FROM applied_repairs").connection.commit()
    first = sqlite3.connect(db, isolation_level=None)
    second = sqlite3.connect(db, isolation_level=None)

    repair_device_upload_dates_once(_OtherConnectionWritesFirst(
        first, "SELECT 1 FROM applied_repairs", lambda: repair_device_upload_dates_once(second),
    ))

    assert first.execute("SELECT COUNT(*) FROM applied_repairs").fetchone()[0] == 1


# ── Files indexed from a folder: dated by their metadata, not the file (#93) ──


@pytest.fixture
def sao_paulo_time(monkeypatch):
    monkeypatch.setenv("TZ", "America/Sao_Paulo")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_a_camera_time_is_the_local_wall_clock_and_a_video_time_is_utc(sao_paulo_time):
    # EXIF holds no offset: 19:07 on the camera is 22:07 UTC at UTC-3.
    assert metadata_capture_timestamp({"captured_at": "2026-09-29T19:07:22"}, "IMG_0001.jpg") == SEPT_29
    # ffprobe's creation_time is UTC; the extractor drops its "Z".
    assert metadata_capture_timestamp({"captured_at": "2026-09-29T22:07:22"}, "VID_0001.mp4") == SEPT_29
    assert metadata_capture_timestamp({"captured_at": ""}, "IMG_0002.jpg") is None
    assert metadata_capture_timestamp({}, "IMG_0003.jpg") is None


def _forget_capture_dates_repair(conn):
    conn.execute("DELETE FROM applied_repairs WHERE name = ?", (METADATA_CAPTURE_DATES_REPAIR,))


def test_opening_a_library_dates_copied_files_by_when_they_were_taken(tmp_path: Path, sao_paulo_time):
    db = tmp_path / "iris.db"
    conn = init_db(db)
    folder = conn.execute(
        "INSERT INTO media_libraries (name, root_path, created_at) VALUES ('fotos', '/fotos', 'x')"
    ).lastrowid
    copy_day = UPLOADED.timestamp()
    _insert(conn, folder, "copied.jpg", copy_day, "2026-09-29T19:07:22")
    _insert(conn, folder, "no-capture-time.jpg", copy_day, "")
    # Within a day of its capture time: already dated by it, read with another
    # offset (as device uploads are); not moved by a time zone.
    near = SEPT_29 + 3 * 60 * 60
    _insert(conn, folder, "already-dated.jpg", near, "2026-09-29T22:07:22Z")
    _forget_capture_dates_repair(conn)
    conn.commit()
    conn.close()

    for _ in range(2):  # idempotent
        init_db(db).close()

    dates = dict(sqlite3.connect(db).execute("SELECT arquivo, file_mtime FROM media").fetchall())
    assert dates["copied.jpg"] == SEPT_29
    assert dates["no-capture-time.jpg"] == copy_day
    assert dates["already-dated.jpg"] == near


def test_the_capture_dates_repair_runs_once_per_database(tmp_path: Path, monkeypatch):
    import core.indexing.media_dates as media_dates

    calls = []
    original = media_dates.repair_metadata_capture_dates
    monkeypatch.setattr(
        media_dates, "repair_metadata_capture_dates", lambda conn: calls.append(1) or original(conn)
    )
    db = tmp_path / "iris.db"
    for _ in range(3):
        init_db(db).close()

    assert len(calls) == 1


# ── Camera times stored as UTC while the container had no time zone ─────────


def _forget_naive_repair(conn):
    conn.execute("DELETE FROM applied_repairs WHERE name = ?", (NAIVE_CAPTURE_LOCAL_REPAIR,))


def test_camera_times_read_as_utc_are_re_read_in_local_time(tmp_path: Path, sao_paulo_time):
    db = tmp_path / "iris.db"
    conn = init_db(db)
    folder = conn.execute(
        "INSERT INTO media_libraries (name, root_path, created_at) VALUES ('fotos', '/fotos', 'x')"
    ).lastrowid
    # 19:07 on the camera, stored as 19:07 UTC: three hours early at UTC-3.
    as_utc = datetime(2026, 9, 29, 19, 7, 22, tzinfo=UTC).timestamp()
    _insert(conn, folder, "camera.jpg", as_utc, "2026-09-29T19:07:22")
    # A video's naive creation time is UTC already.
    _insert(conn, folder, "clip.mp4", as_utc, "2026-09-29T19:07:22")
    # An offset says which instant it is; nothing to re-read.
    _insert(conn, folder, "phone.jpg", as_utc, "2026-09-29T19:07:22Z")
    # Dated by something else (its file): not this mistake, left alone.
    _insert(conn, folder, "copied.jpg", as_utc + 600, "2026-09-29T19:07:22")
    _forget_naive_repair(conn)
    conn.commit()
    conn.close()

    for _ in range(2):  # idempotent
        init_db(db).close()

    dates = dict(sqlite3.connect(db).execute("SELECT arquivo, file_mtime FROM media").fetchall())
    assert dates["camera.jpg"] == SEPT_29
    assert dates["clip.mp4"] == as_utc
    assert dates["phone.jpg"] == as_utc
    assert dates["copied.jpg"] == as_utc + 600


def test_in_utc_the_repair_waits_for_a_time_zone(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        db = tmp_path / "iris.db"
        init_db(db).close()
        applied = sqlite3.connect(db).execute(
            "SELECT 1 FROM applied_repairs WHERE name = ?", (NAIVE_CAPTURE_LOCAL_REPAIR,)
        ).fetchone()
        # Not recorded: the first start with the host's zone still runs it.
        assert applied is None
    finally:
        monkeypatch.undo()
        time.tzset()

