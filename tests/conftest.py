"""Shared test helpers."""

from __future__ import annotations

import atexit
import importlib.abc
import importlib.machinery
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

# The suite never asks GitHub for releases; tests drive UpdateChecker with a fake fetch.
os.environ.setdefault("IRIS_UPDATE_CHECK", "0")


# ── The in-process server keeps its data out of the checkout ────────────────
#
# server.py reads IRIS_DATA_DIR once, at import, and defaults to ./data: a test
# that imports it in this process would open the developer's data/users.db and
# migrate it (issue #186). Only that import gets a temporary directory; the
# variable is not left in os.environ, so a server a test starts in a subprocess
# still finds the data/ it was given.

TEST_SERVER_DATA = Path(tempfile.mkdtemp(prefix="iris-test-data-"))
atexit.register(shutil.rmtree, TEST_SERVER_DATA, ignore_errors=True)


class _IsolatedServerData(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name != "server":
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None:
            return spec
        run = spec.loader.exec_module

        def exec_module(module):
            previous = os.environ.get("IRIS_DATA_DIR")
            os.environ["IRIS_DATA_DIR"] = str(TEST_SERVER_DATA)
            try:
                run(module)
            finally:
                if previous is None:
                    os.environ.pop("IRIS_DATA_DIR", None)
                else:
                    os.environ["IRIS_DATA_DIR"] = previous

        spec.loader.exec_module = exec_module
        return spec


if "IRIS_DATA_DIR" not in os.environ:
    sys.meta_path.insert(0, _IsolatedServerData())

from core.features.concepts import create_concept_tables  # noqa: E402
from core.features.web_enrichment import create_web_enrichment_tables  # noqa: E402


def make_enrichment_conn(*, check_same_thread: bool = True) -> sqlite3.Connection:
    """In-memory SQLite with the meme + web-enrichment schema, for testing the
    enrichment job/endpoints without a real backend."""
    conn = sqlite3.connect(":memory:", check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE media (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            arquivo TEXT,
            caminho TEXT,
            tags TEXT DEFAULT '',
            descricao_ia TEXT DEFAULT '',
            style TEXT DEFAULT '',
            source_work TEXT DEFAULT '',
            context TEXT DEFAULT ''
        )
        """
    )
    create_concept_tables(conn)
    create_web_enrichment_tables(conn)
    conn.execute(
        "INSERT INTO media (id, arquivo, caminho) VALUES (1, 'x.jpg', '/x.jpg')"
    )
    conn.commit()
    return conn


# ── Guard: the test suite must never write to a real catalogue ──────────────
#
# A test once reached the developer's data/*.db through a code path that fell
# back to the configured database. Size and mtime of every real database are
# noted before the session and checked after it; any change fails the run.


_REAL_DATA = Path(__file__).resolve().parents[1] / "data"


def _real_databases() -> dict[str, tuple[int, int]]:
    if not _REAL_DATA.is_dir():
        return {}
    found = {}
    for path in _REAL_DATA.rglob("*.db"):
        try:
            stat = path.stat()
        except OSError:
            continue
        found[str(path)] = (stat.st_size, stat.st_mtime_ns)
    return found


def pytest_sessionstart(session) -> None:
    session.config._iris_real_databases = _real_databases()


def pytest_sessionfinish(session, exitstatus) -> None:
    before = getattr(session.config, "_iris_real_databases", {})
    changed = sorted(
        path for path, state in _real_databases().items() if before.get(path, state) != state
    )
    if changed:
        session.exitstatus = 1
        print(f"\nERRO: os testes alteraram bancos reais em data/: {changed}", flush=True)


# Inherited by every server the tests start in a process of their own.
os.environ["IRIS_GPU_RUNTIME"] = "off"


@pytest.fixture(autouse=True)
def _no_gpu_runtime_download(monkeypatch):
    """A test machine with an AMD GPU must never start a multi-gigabyte download
    (core/ai/gpu_runtime) because a test started the server."""
    from core.ai import gpu_runtime

    monkeypatch.setattr(gpu_runtime, "amd_gpus", lambda nodes=None: [])


@pytest.fixture(autouse=True)
def _no_search_just_ran():
    """A search another test ran leaves the process's foreground busy for a few
    seconds (core/polite.FOREGROUND), and background work in the next test would
    wait for it: each test starts with no search in progress or just ended."""
    from core.instance import polite

    polite.FOREGROUND._running = 0
    polite.FOREGROUND._ended = float("-inf")
    yield
