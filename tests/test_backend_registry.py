import threading
import time
from pathlib import Path

from pytest import MonkeyPatch

from core.accounts.users_db import create_user
from core.ai.embedding_models import DEFAULT_MODEL
from core.catalog.indexer_db import init_db
from core.search.backend_registry import BackendRegistry, cache_size_from


def test_registry_keeps_backends_separate_and_evicts_lru(tmp_path: Path, monkeypatch):
    users_db = tmp_path / "users.db"
    first = create_user(users_db, tmp_path, username="ana", password_hash="hash-ana")
    second = create_user(users_db, tmp_path, username="bia", password_hash="hash-bia")
    third = create_user(users_db, tmp_path, username="cai", password_hash="hash-cai")
    created: list[tuple[str, str]] = []

    def fake_backend(*, db_path, media_root, **_kwargs):
        result = object()
        created.append((db_path, media_root))
        return result

    monkeypatch.setattr("core.search.backend_registry.create_backend", fake_backend)
    registry = BackendRegistry(users_db, cache_size=2, load_model=False)
    first_backend = registry.get(first.id)
    second_backend = registry.get(second.id)
    assert first_backend is not second_backend
    assert created == [(str(first.db_path), str(first.media_root)), (str(second.db_path), str(second.media_root))]

    registry.get(first.id)  # first is most recently used; second becomes LRU
    registry.get(third.id)
    new_second_backend = registry.get(second.id)
    assert new_second_backend is not second_backend


def test_environment_model_overrides_existing_user_model(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    users_db = tmp_path / "users.db"
    user = create_user(
        users_db,
        tmp_path,
        username="ana",
        password_hash="hash-ana",
        model_name=DEFAULT_MODEL,
    )
    selected_models: list[str] = []

    def fake_backend(**kwargs: object) -> object:
        selected_models.append(str(kwargs["model_name"]))
        return object()

    monkeypatch.setenv("IRIS_MODEL", "google/siglip2-base-patch16-224")
    monkeypatch.setattr("core.search.backend_registry.create_backend", fake_backend)

    BackendRegistry(users_db, load_model=False).get(user.id)

    assert selected_models == ["google/siglip2-base-patch16-224"]


def _counting_registry(tmp_path: Path, monkeypatch: MonkeyPatch):
    users_db = tmp_path / "users.db"
    user = create_user(users_db, tmp_path, username="ana", password_hash="hash-ana")
    built: list[object] = []
    lock = threading.Lock()

    def fake_backend(**_kwargs):
        result = object()
        with lock:
            built.append(result)
        return result

    monkeypatch.setattr("core.search.backend_registry.create_backend", fake_backend)
    registry = BackendRegistry(users_db, load_model=False, refresh_delay=0.05)
    return registry, user, built


def _wait_until(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_refresh_keeps_serving_the_current_backend_until_the_new_one_is_ready(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    release = threading.Event()
    registry, user, built = _counting_registry(tmp_path, monkeypatch)
    first = registry.get(user.id)

    def held_backend(**_kwargs):
        release.wait(5)
        result = object()
        built.append(result)
        return result

    monkeypatch.setattr("core.search.backend_registry.create_backend", held_backend)
    registry.refresh(user.id)
    # The rebuild is held: requests are answered by the backend they had, without waiting.
    assert registry.get(user.id) is first

    release.set()
    _wait_until(lambda: registry.get(user.id) is not first)
    assert registry.get(user.id) is built[-1]


def test_a_burst_of_refreshes_rebuilds_once(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    registry, user, built = _counting_registry(tmp_path, monkeypatch)
    registry.get(user.id)

    for _ in range(20):  # one phone batch: an upload finished after another
        registry.refresh(user.id)
    _wait_until(lambda: len(built) == 2)
    time.sleep(0.3)
    assert len(built) == 2


def test_an_invalidation_discards_a_rebuild_already_running(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    started, release = threading.Event(), threading.Event()
    registry, user, built = _counting_registry(tmp_path, monkeypatch)
    registry.get(user.id)

    def slow_backend(**_kwargs):
        started.set()
        release.wait(5)
        result = object()
        built.append(result)
        return result

    monkeypatch.setattr("core.search.backend_registry.create_backend", slow_backend)
    registry.refresh(user.id)
    assert started.wait(5)
    stale_build = len(built)

    # The person renames a photo meanwhile: the build that started before must not win.
    def quick_backend(**_kwargs):
        result = object()
        built.append(result)
        return result

    monkeypatch.setattr("core.search.backend_registry.create_backend", quick_backend)
    registry.invalidate(user.id)
    fresh = registry.get(user.id)
    release.set()
    _wait_until(lambda: len(built) == stale_build + 2)
    time.sleep(0.2)
    assert registry.get(user.id) is fresh


def test_refresh_without_a_cached_backend_builds_nothing(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    registry, user, built = _counting_registry(tmp_path, monkeypatch)
    registry.refresh(user.id)
    time.sleep(0.2)
    assert built == []

def test_records_for_background_work_never_evict_the_cached_backend(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    users_db = tmp_path / "users.db"
    busy = create_user(users_db, tmp_path, username="ana", password_hash="hash-ana")
    other = create_user(users_db, tmp_path, username="bia", password_hash="hash-bia")

    class FakeBackend:
        def __init__(self, name: str):
            self.name = name

        def get_all_records(self):
            return [self.name]

    monkeypatch.setattr(
        "core.search.backend_registry.create_backend", lambda *, db_path, **_k: FakeBackend(db_path)
    )
    registry = BackendRegistry(users_db, cache_size=1, load_model=False)
    in_use = registry.get(busy.id)

    assert registry.records_of(busy.id) == [str(busy.db_path)]
    assert registry.records_of(other.id) is None  # not built: read from its database instead
    # The account being browsed keeps its backend: nothing was rebuilt for it.
    assert registry.get(busy.id) is in_use


def test_building_a_backend_never_reads_the_model(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """The model lives in core/model_host, shared and loaded by the first search:
    a rebuild (every sync batch, every AI result) does not read it again."""
    from types import SimpleNamespace

    users_db = tmp_path / "users.db"
    user = create_user(users_db, tmp_path, username="ana", password_hash="hash-ana")
    built: list[dict] = []

    def fake_backend(**kwargs):
        built.append(kwargs)
        return SimpleNamespace(engine=SimpleNamespace())

    monkeypatch.setattr("core.search.backend_registry.create_backend", fake_backend)
    monkeypatch.setattr("core.search.backend_registry.compute_device.resolve", lambda _requested: "cpu")
    registry = BackendRegistry(users_db, load_model=True, refresh_delay=0.01)
    first = registry.get(user.id)
    registry.refresh(user.id)
    _wait_until(lambda: registry.get(user.id) is not first)

    assert [(kw["load_model"], kw.get("encoder")) for kw in built] == [(True, None), (True, None)]


def test_the_engine_uses_a_given_encoder_without_loading_one(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    from core.search.search_engine import IrisEngine

    db = tmp_path / "iris.db"
    init_db(db).close()

    def no_load(*_args, **_kwargs):
        raise AssertionError("the model was read from disk again")

    monkeypatch.setattr("core.ai.model_host.load_tower", no_load)
    shared = object()
    engine = IrisEngine(db_path=db, media_root=tmp_path, weights_path=tmp_path / "w.json", encoder=shared, device="cpu")
    assert engine.model is shared


def test_preload_builds_the_most_recently_active_library_before_its_first_request(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    import sqlite3

    from core.accounts.users_db import create_device, recently_active_user_ids, revoke_device

    users_db = tmp_path / "users.db"
    idle = create_user(users_db, tmp_path, username="ana", password_hash="hash-ana")
    active = create_user(users_db, tmp_path, username="bia", password_hash="hash-bia")
    gone = create_user(users_db, tmp_path, username="cai", password_hash="hash-cai")
    create_device(users_db, idle.id, "phone", "android", "h1")
    create_device(users_db, active.id, "browser", "web", "h2")
    revoked = create_device(users_db, gone.id, "phone", "android", "h3")
    revoke_device(users_db, gone.id, revoked.id)
    with sqlite3.connect(users_db) as conn:
        conn.execute("UPDATE devices SET last_seen_at = '2026-01-01T00:00:00' WHERE user_id = ?", (idle.id,))
        conn.execute("UPDATE devices SET last_seen_at = '2026-02-01T00:00:00' WHERE user_id = ?", (active.id,))
        conn.execute("UPDATE devices SET last_seen_at = '2026-03-01T00:00:00' WHERE user_id = ?", (gone.id,))

    assert recently_active_user_ids(users_db, 5) == [active.id, idle.id]

    built: list[str] = []

    def fake_backend(*, db_path, **_kwargs):
        built.append(db_path)
        return object()

    monkeypatch.setattr("core.search.backend_registry.create_backend", fake_backend)
    registry = BackendRegistry(users_db, cache_size=1, load_model=False)
    registry.preload(recently_active_user_ids(users_db, registry.cache_size))

    assert built == [str(active.db_path)]
    preloaded = registry.get(active.id)
    assert built == [str(active.db_path)]  # the request found it ready
    registry.preload([active.id])
    assert registry.get(active.id) is preloaded and len(built) == 1


def test_a_failed_preload_leaves_the_library_to_its_first_request(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    users_db = tmp_path / "users.db"
    user = create_user(users_db, tmp_path, username="ana", password_hash="hash-ana")
    calls = {"n": 0}

    def flaky_backend(**_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk not ready")
        return object()

    monkeypatch.setattr("core.search.backend_registry.create_backend", flaky_backend)
    registry = BackendRegistry(users_db, load_model=False)
    registry.preload([user.id])
    assert registry.get(user.id) is not None and calls["n"] == 2


def test_a_request_during_a_preload_waits_for_it_instead_of_loading_a_second_copy(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    users_db = tmp_path / "users.db"
    user = create_user(users_db, tmp_path, username="ana", password_hash="hash-ana")
    started, release = threading.Event(), threading.Event()
    built: list[object] = []

    def slow_backend(**_kwargs):
        started.set()
        release.wait(5)
        built.append(object())
        return built[-1]

    monkeypatch.setattr("core.search.backend_registry.create_backend", slow_backend)
    registry = BackendRegistry(users_db, load_model=False)
    preload = threading.Thread(target=registry.preload, args=([user.id],))
    preload.start()
    assert started.wait(5)
    got: list[object] = []
    request = threading.Thread(target=lambda: got.append(registry.get(user.id)))
    request.start()
    time.sleep(0.1)
    assert not got  # waiting for the preload, not building its own
    release.set()
    preload.join(5)
    request.join(5)
    assert len(built) == 1 and got == built


def test_a_request_after_an_invalidated_preload_builds_its_own(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    users_db = tmp_path / "users.db"
    user = create_user(users_db, tmp_path, username="ana", password_hash="hash-ana")
    started, release = threading.Event(), threading.Event()
    built: list[object] = []

    def backend(**_kwargs):
        if not built:
            started.set()
            release.wait(5)
        built.append(object())
        return built[-1]

    monkeypatch.setattr("core.search.backend_registry.create_backend", backend)
    registry = BackendRegistry(users_db, load_model=False)
    preload = threading.Thread(target=registry.preload, args=([user.id],))
    preload.start()
    assert started.wait(5)
    registry.invalidate(user.id)  # what the preload read may be outdated
    got: list[object] = []
    request = threading.Thread(target=lambda: got.append(registry.get(user.id)))
    request.start()
    release.set()
    preload.join(5)
    request.join(5)
    assert len(built) == 2 and got == [built[1]]


def test_database_manager_closes_thread_local_connections_on_gc_and_sets_busy_timeout(tmp_path: Path) -> None:
    import gc
    import sqlite3
    import weakref

    from core.catalog.db_manager import DatabaseManager

    db_path = tmp_path / "catalog.db"
    init_db(db_path).close()

    manager = DatabaseManager(db_path)
    opened: list[sqlite3.Connection] = []

    def touch(mgr: DatabaseManager) -> None:
        conn = mgr.get_connection()
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert timeout == 15000
        opened.append(conn)

    threads = [threading.Thread(target=touch, args=(manager,)) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    threads.clear()
    assert len(opened) == 3

    ref = weakref.ref(manager)
    del manager
    gc.collect()
    assert ref() is None

    for conn in opened:
        try:
            conn.execute("SELECT 1")
            raise AssertionError("Expected SQLite connection to be closed when DatabaseManager was collected")
        except sqlite3.ProgrammingError:
            pass


def test_face_search_by_stored_embedding_works_when_load_model_is_disabled(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    script = r'''
import json
import sqlite3
from pathlib import Path
import numpy as np
from fastapi.testclient import TestClient
from core.accounts.auth import hash_password
from core.features.faces import create_face_tables
from core.catalog.indexer_db import init_db
from core.accounts.users_db import create_user

data = Path("data")
alice = create_user(data / "users.db", data, username="alice", password_hash=hash_password("senha segura 123"))
conn = init_db(alice.db_path)
create_face_tables(conn)
emb = np.ones(512, dtype=np.float32)
emb /= np.linalg.norm(emb)
for idx in (1, 2):
    conn.execute(
        "INSERT INTO media (arquivo, caminho, file_mtime) VALUES (?, ?, ?)",
        (f"IMG_{idx:04d}.jpg", str(alice.media_root / f"IMG_{idx:04d}.jpg"), 1_700_000_000.0 + idx),
    )
    conn.execute(
        "INSERT INTO faces (meme_id, bbox, det_score, embedding, created_at) VALUES (?, ?, ?, ?, ?)",
        (idx, json.dumps([0, 0, 10, 10]), 0.99, emb.tobytes(), "2026-01-01T00:00:00Z"),
    )
conn.commit()
conn.close()

import server
with TestClient(server.app) as client:
    assert client.post("/api/auth/login", data={"username": "alice", "password": "senha segura 123"}).status_code == 200
    by_face = client.get("/api/search/face/by-face/1")
    assert by_face.status_code == 200, by_face.text
    assert by_face.json()["total"] == 2
    by_record = client.get("/api/search/face/by-record/0")
    assert by_record.status_code == 200, by_record.text
    assert by_record.json()["total"] == 2
'''
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]), IRIS_LOAD_MODEL="0")
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_every_account_keeps_its_library_when_no_size_is_chosen(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    """With fewer places than people, each one's next request read a whole catalogue again."""
    users_db = tmp_path / "users.db"
    built: list[str] = []

    def fake_backend(*, db_path, **_kwargs):
        built.append(db_path)
        return object()

    monkeypatch.setattr("core.search.backend_registry.create_backend", fake_backend)
    registry = BackendRegistry(users_db, cache_size=cache_size_from(""), load_model=False)
    people = [create_user(users_db, tmp_path, username=f"conta{n}", password_hash="hash") for n in range(9)]
    for _round in range(3):
        for person in people:
            registry.get(person.id)
    assert len(built) == 9


def test_the_installers_cache_size_is_kept() -> None:
    assert [cache_size_from(v) for v in ("2", "", None, "0", "muitas")] == [2, None, None, None, None]
