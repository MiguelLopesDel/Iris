"""Regression tests proving the cost and correctness of severe performance fixes."""
from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from core.accounts import users_db, web_sessions
from core.accounts.auth import hash_password
from core.ai import model_migration
from core.catalog.indexer_db import init_db
from core.features import concepts, duplicates, faces, shared_spaces, web_enrichment
from core.instance import instance_settings
from core.library import backup_scheduler, instance_backup
from core.search.backend_registry import BackendRegistry
from core.search.search_engine import _MODEL_NAMES_SQL
from core.search.search_types import IndexRecord
from core.sync import desktop_agents, sync_db


def _plan_text(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    return "\n".join(str(r[-1]) for r in rows)


def test_browser_session_reuses_read_connection_and_skips_fresh_touch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "users.db"
    user = users_db.create_user(
        db, tmp_path / "data", username="alice", password_hash=hash_password("synthetic password 1")
    )
    session: dict = {}
    web_sessions.start_web_session(session, db, user, "Firefox/131.0 Linux")

    opens = 0
    real_connect = sqlite3.connect

    def counting_connect(*args, **kwargs):
        nonlocal opens
        opens += 1
        return real_connect(*args, **kwargs)

    # First call primes the thread-local reader connection.
    u1, d1, needs_touch1 = web_sessions.resolve_web_session(session, db, "Firefox/131.0 Linux")
    assert u1 is not None and d1 is not None and not needs_touch1

    monkeypatch.setattr(users_db.sqlite3, "connect", counting_connect)
    for _ in range(10):
        u2, d2, needs_touch2 = web_sessions.resolve_web_session(session, db, "Firefox/131.0 Linux")
        assert u2 is not None and u2.id == user.id and d2 == d1 and not needs_touch2
    assert opens == 0


def test_schema_and_settings_caching_avoids_repeated_init_users_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "users.db"
    users_db.init_users_db(db)

    # Prime each module once.
    instance_settings.resolve_all(db)
    shared_spaces.init_shared_spaces_db(db)
    desktop_agents.agents_of(db, 1, [])
    backup_scheduler._connect(db).close()

    calls = 0

    def fail_if_called(path: Path) -> None:
        nonlocal calls
        calls += 1

    monkeypatch.setattr(users_db, "init_users_db", fail_if_called)

    for _ in range(5):
        instance_settings.resolve_all(db)
        shared_spaces.init_shared_spaces_db(db)
        desktop_agents.agents_of(db, 1, [])
        backup_scheduler._connect(db).close()

    assert calls == 0


def test_backend_registry_get_does_not_hold_lock_while_building(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "users.db"
    u1 = users_db.create_user(
        db, tmp_path / "data", username="alice", password_hash=hash_password("synthetic password 1")
    )
    u2 = users_db.create_user(
        db, tmp_path / "data", username="bob", password_hash=hash_password("synthetic password 2")
    )

    entered_u1 = threading.Event()
    release_u1 = threading.Event()

    def factory(user: users_db.IrisUser):
        if user.id == u1.id:
            entered_u1.set()
            assert release_u1.wait(timeout=5.0)
        return SimpleNamespace(user_id=user.id)

    registry = BackendRegistry(db, cache_size=2, load_model=False)
    monkeypatch.setattr(registry, "_build", factory)
    t1 = threading.Thread(target=registry.get, args=(u1.id,))
    t1.start()
    assert entered_u1.wait(timeout=5.0)

    started = time.monotonic()
    b2 = registry.get(u2.id)
    elapsed = time.monotonic() - started
    release_u1.set()
    t1.join(timeout=5.0)

    assert b2.user_id == u2.id
    assert elapsed < 1.0


def test_hot_path_sql_indexes_are_used_by_query_planner(tmp_path: Path) -> None:
    db = tmp_path / "iris.db"
    conn = init_db(db)
    sync_db.ensure_tables(conn)
    concepts.create_concept_tables(conn)
    web_enrichment.create_web_enrichment_tables(conn)
    model_migration.ensure_tables(conn)

    p1 = _plan_text(
        conn,
        "SELECT MAX(sequence) FROM sync_changes WHERE entity_type = 'media' AND entity_id = ?",
        ("42",),
    )
    assert "idx_sync_changes_entity" in p1

    p2 = _plan_text(
        conn,
        "SELECT id FROM sync_uploads WHERE expected_hash = ? AND state = 'pending_processing'",
        ("abc",),
    )
    assert "idx_sync_uploads_hash_state" in p2

    p3 = _plan_text(
        conn,
        "SELECT c.id FROM concepts c JOIN concept_media cm ON cm.concept_id = c.id WHERE cm.meme_id = ?",
        (1,),
    )
    assert "idx_concept_media_meme_id" in p3

    p4 = _plan_text(
        conn,
        "SELECT id FROM web_enrichment_suggestions WHERE meme_id = ?",
        (1,),
    )
    assert "idx_web_enrichment_suggestions_meme" in p4

    p5 = _plan_text(
        conn,
        "SELECT COUNT(*) FROM embedding_next WHERE model_name = ?",
        ("siglip",),
    )
    assert "idx_embedding_next_model_name" in p5

    p6 = _plan_text(
        conn,
        "SELECT DISTINCT model_name FROM media WHERE model_name IS NOT NULL AND model_name != ''",
    )
    assert "idx_media_model_name" in p6
    conn.close()


def test_the_catalogue_models_are_found_without_walking_the_library(tmp_path: Path) -> None:
    """The first model search after a start asks which models there are: one index search per name."""
    conn = init_db(tmp_path / "iris.db")
    conn.executemany(
        "INSERT INTO media (arquivo, caminho, model_name) VALUES (?, ?, ?)",
        [(f"{i}.jpg", f"{i}.jpg", name) for i, name in enumerate(["b", None, "a", "", "b", "c", "a", "É"])],
    )
    distinct = [row[0] for row in conn.execute("SELECT DISTINCT model_name FROM media WHERE model_name != ''")]
    assert [row[0] for row in conn.execute(_MODEL_NAMES_SQL)] == sorted(distinct) and len(distinct) == 4
    reads = [line for line in _plan_text(conn, _MODEL_NAMES_SQL).splitlines() if "media" in line]
    assert reads and not any("SCAN media" in line for line in reads)
    conn.execute("DELETE FROM media")
    assert conn.execute(_MODEL_NAMES_SQL).fetchall() == []
    conn.close()


def test_favourites_are_found_without_walking_the_library(tmp_path: Path) -> None:
    """The first listing after a start asks which items are favourites: a few rows, not an entry per item."""
    from core.features import favorites

    db = tmp_path / "iris.db"
    conn = init_db(db)
    favorites.ensure_table(conn)
    conn.execute("INSERT INTO media (arquivo, caminho) VALUES ('a.jpg', 'a.jpg')")
    conn.execute("INSERT INTO favorites VALUES (1, 'x')")
    conn.commit()
    favorites.forget(db)

    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        assert favorites.favorite_ids(conn, db) == frozenset({1})
    finally:
        conn.set_trace_callback(None)

    asked = [s for s in statements if "favorites" in s and s.lstrip().upper().startswith("SELECT")]
    assert asked
    for statement in asked:
        plan = _plan_text(conn, statement)
        assert "media" not in plan and "SCAN m" not in plan, plan
    conn.close()


def test_list_concepts_has_no_cartesian_join_and_counts_accurately(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "iris.db")
    conn.row_factory = sqlite3.Row
    concepts.create_concept_tables(conn)
    cid = concepts.create_concept(conn, "Dog", search_terms="cachorro, doggo")
    for i in range(3):
        concepts.add_reference(conn, cid, b"\x00" * 16, None, label=f"r{i}")
    m1 = int(conn.execute("INSERT INTO media (arquivo, caminho) VALUES ('a.jpg', 'a.jpg')").lastrowid)
    m2 = int(conn.execute("INSERT INTO media (arquivo, caminho) VALUES ('b.jpg', 'b.jpg')").lastrowid)
    concepts.set_media_confirmed(conn, cid, [m1, m2], confirmed=1)

    listed = concepts.list_concepts(conn)
    assert len(listed) == 1
    assert listed[0]["ref_count"] == 3
    assert listed[0]["assoc_count"] == 2
    assert concepts.list_concept_terms(conn) == [(cid, "Dog", "cachorro, doggo")]
    conn.close()


def test_list_persons_route_queries_backend_only_once(tmp_path: Path) -> None:
    from routers.persons import PersonRouteOperations, list_persons

    calls = 0

    class _FakeBackend:
        def has_face_tables(self) -> bool:
            return True

        def list_persons(self, include_single: bool = True) -> list[dict]:
            nonlocal calls
            calls += 1
            return [
                {"id": 1, "name": "Alice", "media_count": 1, "face_count": 1, "cover_face_id": 1, "cover_media_id": None},
                {"id": 2, "name": None, "media_count": 1, "face_count": 1, "cover_face_id": 2, "cover_media_id": None},
                {"id": 3, "name": None, "media_count": 4, "face_count": 4, "cover_face_id": 3, "cover_media_id": None},
            ]

    ops = PersonRouteOperations(
        get_backend=lambda: _FakeBackend(),
        face_thumbnail=lambda _face_id: None,
        thumbnail_url=lambda _r: "",
        results_to_json=lambda r: r,  # type: ignore[arg-type]
        import_db=lambda: sqlite3.connect(":memory:"),
    )
    out = asyncio.run(list_persons(include_single=False, ops=ops))
    assert calls == 1
    assert [p["id"] for p in out["persons"]] == [1, 3]
    assert out["hidden_single"] == 1


def test_faces_list_persons_cte_matches_counts(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "iris.db")
    faces.create_face_tables(conn)
    m1 = int(conn.execute("INSERT INTO media (arquivo, caminho) VALUES ('a.jpg', 'a.jpg')").lastrowid)
    m2 = int(conn.execute("INSERT INTO media (arquivo, caminho) VALUES ('b.jpg', 'b.jpg')").lastrowid)
    p1 = faces.create_person(conn, name="Alice")
    p2 = faces.create_person(conn, name="")
    conn.execute(
        "INSERT INTO faces (meme_id, person_id, embedding, bbox, det_score, created_at) "
        "VALUES (?, ?, ?, '[0,0,1,1]', 0.9, '2026-01-01T00:00:00Z')",
        (m1, p1, b"\x00" * 16),
    )
    conn.execute(
        "INSERT INTO faces (meme_id, person_id, embedding, bbox, det_score, created_at) "
        "VALUES (?, ?, ?, '[0,0,1,1]', 0.9, '2026-01-01T00:00:00Z')",
        (m1, p2, b"\x00" * 16),
    )
    faces.add_person_media(conn, p1, [m1, m2])
    conn.commit()

    shown = faces.list_persons(conn, include_single=False)
    assert [(p["id"], p["media_count"], p["face_count"], p["cover_media_id"]) for p in shown] == [
        (p1, 2, 1, m2)
    ]
    named = faces.list_persons(conn, include_single=True, named_only=True)
    assert [(p["id"], p["name"], p["media_count"]) for p in named] == [(p1, "Alice", 2)]
    everyone = faces.list_persons(conn, include_single=True)
    assert len(everyone) == 2
    conn.close()


def test_list_persons_named_only_skips_unnamed_clusters() -> None:
    from routers.persons import PersonRouteOperations, list_persons

    received_kwargs: list[dict] = []

    class _FakeBackend:
        def has_face_tables(self) -> bool:
            return True

        def list_persons(self, include_single: bool = True, *, named_only: bool = False) -> list[dict]:
            received_kwargs.append({"include_single": include_single, "named_only": named_only})
            return [
                {"id": 1, "name": "Alice", "media_count": 1, "face_count": 1, "cover_face_id": 1, "cover_media_id": None},
            ]

    ops = PersonRouteOperations(
        get_backend=lambda: _FakeBackend(),
        face_thumbnail=lambda _face_id: None,
        thumbnail_url=lambda _r: "",
        results_to_json=lambda r: r,  # type: ignore[arg-type]
        import_db=lambda: sqlite3.connect(":memory:"),
    )
    out = asyncio.run(list_persons(named_only=True, ops=ops))
    assert received_kwargs == [{"include_single": True, "named_only": True}]
    assert [p["id"] for p in out["persons"]] == [1]
    assert "hidden_single" not in out


def test_instance_backup_snapshots_reads_summary_without_loading_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    media = tmp_path / "media"
    dest = tmp_path / "backups"
    data.mkdir()
    media.mkdir()
    users_db.init_users_db(data / "users.db")

    summary = instance_backup.create({"data": data, "media": media}, dest)
    assert (summary.snapshot / "summary.json").is_file()

    def forbid_manifest_load(_path: Path):
        raise AssertionError("snapshots() should read summary.json instead of manifest.json")

    monkeypatch.setattr(instance_backup.Manifest, "load", staticmethod(forbid_manifest_load))
    listed = instance_backup.snapshots(dest)
    assert len(listed) == 1
    assert listed[0].files == summary.files
    assert listed[0].bytes_total == summary.bytes_total


def _compressed_fingerprint(words: np.ndarray) -> str:
    """What fpcalc writes for these sub-fingerprints (Chromaprint's compressed format)."""
    import base64

    distances: list[int] = []
    previous = 0
    for word in words.tolist():
        changed, last = word ^ previous, 0
        for bit in range(1, 33):
            if changed >> (bit - 1) & 1:
                distances.append(bit - last)
                last = bit
        distances.append(0)
        previous = word

    def pack(values: list[int], width: int) -> bytes:
        number = sum(value << (i * width) for i, value in enumerate(values))
        return number.to_bytes((len(values) * width + 7) // 8, "little")

    data = bytes([1]) + len(words).to_bytes(3, "big") + pack([min(d, 7) for d in distances], 3)
    data += pack([d - 7 for d in distances if d >= 7], 5)
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _audio_groups(fingerprints: list) -> list[list[int]]:
    recs = [        IndexRecord(
            index=i,
            db_id=i + 1,
            arquivo=f"a{i}.mp3",
            caminho=f"a{i}.mp3",
            texto_extraido="",
            descricao_ia="",
            tags="",
            embedding=None,
            desc_embedding=None,
            resolved_path=f"a{i}.mp3",
            audio_fingerprint=fp,
        )
        for i, fp in enumerate(fingerprints)
    ]
    return sorted(sorted(group) for group in duplicates.chromaprint_groups(recs).values())


def _sound(seed: int, words: int) -> np.ndarray:
    return np.random.default_rng(seed).integers(0, 2**32, words, dtype=np.uint32)


def test_audio_copies_are_grouped_and_other_sounds_are_not() -> None:
    song = _sound(1, 400)
    reencoded = song[:-3].copy()  # another format: a few bits and the tail differ
    reencoded[::5] ^= np.uint32(0b1001)
    stored = [
        _compressed_fingerprint(song),
        _compressed_fingerprint(song).encode(),  # as older versions stored it
        repr(_compressed_fingerprint(song).encode()),
        _compressed_fingerprint(reencoded),
        _compressed_fingerprint(_sound(2, 400)),
        "not a fingerprint",
    ]
    assert _audio_groups(stored) == [[0, 1, 2, 3]]


def test_a_clip_is_not_a_duplicate_of_the_song_it_starts() -> None:
    song = _sound(1, 400)
    clip = _compressed_fingerprint(song[:60])
    assert _audio_groups([_compressed_fingerprint(song), clip]) == []
    assert _audio_groups([_compressed_fingerprint(song), clip, clip]) == [[1, 2]]


def test_very_short_sounds_are_duplicates_only_when_equal() -> None:
    note = _sound(1, 10)
    similar = note.copy()
    similar[0] ^= np.uint32(0xFFFF)
    assert _audio_groups([_compressed_fingerprint(note), _compressed_fingerprint(similar)]) == []
    assert _audio_groups([_compressed_fingerprint(note)] * 2) == [[0, 1]]


def test_the_compressed_fingerprint_is_read_as_chromaprint_reads_it() -> None:
    chromaprint = pytest.importorskip("chromaprint", exc_type=ImportError)
    for seed in range(5):
        text = _compressed_fingerprint(_sound(seed, 50))
        words = chromaprint.decode_fingerprint(text.encode())[0]
        assert duplicates._chromaprint_words(text).tolist() == [word & 0xFFFFFFFF for word in words]
