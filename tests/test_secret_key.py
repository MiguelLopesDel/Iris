"""The server's signing key is created once, even by processes starting together."""
from __future__ import annotations

import os
import stat
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from core.accounts.auth import load_or_create_secret


def _load(path: str) -> str:
    return load_or_create_secret(Path(path))


def test_processes_starting_together_share_one_key(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("IRIS_SECRET_KEY", raising=False)
    path = tmp_path / "data" / "secret_key"

    with ProcessPoolExecutor(max_workers=4) as pool:
        keys = list(pool.map(_load, [str(path)] * 16))

    assert len(set(keys)) == 1
    assert keys[0] == path.read_text(encoding="utf-8")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["secret_key"], "no temporary file is left behind"


def test_an_existing_key_is_kept(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("IRIS_SECRET_KEY", raising=False)
    path = tmp_path / "secret_key"
    path.write_text("kept\n", encoding="utf-8")

    assert load_or_create_secret(path) == "kept"


def test_the_environment_wins(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("IRIS_SECRET_KEY", "from-env")

    assert load_or_create_secret(tmp_path / "secret_key") == "from-env"
    assert not os.path.exists(tmp_path / "secret_key")
