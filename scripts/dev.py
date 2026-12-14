#!/usr/bin/env python3
"""Local Iris development sandbox.

Commands:
  python scripts/dev.py start             # disposable accounts, hot reload, no model
  python scripts/dev.py start --with-model # enables real semantic search/import
  python scripts/dev.py test              # compile, lint and test the repository
  python scripts/dev.py reset --yes       # deletes only the marked .iris-dev sandbox
"""
from __future__ import annotations

import argparse
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = PROJECT_ROOT / ".iris-dev"
MARKER = ".iris-dev-sandbox"
CREDENTIALS_FILE = "credentials.txt"


def sandbox_passwords(root: Path) -> tuple[str, str]:
    """Resolve the sandbox account passwords without hardcoding any.

    Order: environment, then whatever a previous run generated, then fresh
    random values. They are persisted inside the sandbox (which is gitignored)
    so re-running still prints usable credentials, and `reset` discards them
    along with everything else.
    """
    stored: dict[str, str] = {}
    path = root / CREDENTIALS_FILE
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, _, value = line.partition("=")
                stored[key.strip()] = value.strip()

    admin = os.environ.get("IRIS_DEV_ADMIN_PASSWORD") or stored.get("admin") or secrets.token_urlsafe(12)
    member = os.environ.get("IRIS_DEV_MEMBER_PASSWORD") or stored.get("familia") or secrets.token_urlsafe(12)

    root.mkdir(parents=True, exist_ok=True)
    path.write_text(f"admin={admin}\nfamilia={member}\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return admin, member


def sandbox_root(value: str | None) -> Path:
    root = Path(value).expanduser().resolve() if value else DEFAULT_ROOT.resolve()
    if root == PROJECT_ROOT or PROJECT_ROOT not in root.parents:
        raise ValueError("sandbox must be inside the repository and cannot be its root")
    return root


def _demo_embedding(color: tuple[int, int, int]) -> bytes:
    """A unit vector of the real model's width (CLIP ViT-L/14), one per demo colour.

    The search screens and "similar" read these rows like real ones; a vector of
    another width is what a malformed catalogue looks like.
    """
    import numpy as np

    vector = np.random.default_rng(sum(color)).standard_normal(768).astype(np.float32)
    return (vector / np.linalg.norm(vector)).tobytes()


def seed_sandbox(root: Path) -> None:
    """Create a tiny, fully isolated two-account library if it does not exist."""
    marker = root / MARKER
    if marker.exists():
        return
    if root.exists() and any(root.iterdir()):
        raise RuntimeError(f"{root} exists but is not a recognized Iris sandbox")
    root.mkdir(parents=True, exist_ok=True)
    marker.write_text("Disposable data created by scripts/dev.py\n", encoding="utf-8")

    # Imports occur only after the sandbox is known to be safe to initialize.
    sys.path.insert(0, str(PROJECT_ROOT))
    from PIL import Image

    from core.accounts.auth import hash_password
    from core.accounts.users_db import create_user
    from core.catalog import media_vectors
    from core.catalog.indexer_db import init_db

    data_dir = root / "data"
    admin_password, member_password = sandbox_passwords(root)
    accounts = (
        ("admin", admin_password, "Admin local", True, (61, 99, 184)),
        ("familia", member_password, "Família local", False, (31, 132, 77)),
    )
    for username, password, display_name, is_admin, color in accounts:
        user = create_user(
            data_dir / "users.db",
            data_dir,
            username=username,
            password_hash=hash_password(password),
            display_name=display_name,
            is_admin=is_admin,
        )
        init_db(user.db_path).close()
        image_path = user.media_root / f"demo-{username}.jpg"
        Image.new("RGB", (640, 420), color=color).save(image_path, "JPEG")
        with sqlite3.connect(user.db_path) as conn:
            cursor = conn.execute(
                "INSERT INTO media (arquivo, caminho, file_size) VALUES (?, ?, ?)",
                (image_path.name, str(image_path), image_path.stat().st_size),
            )
            media_vectors.store(conn, cursor.lastrowid, {"embedding": _demo_embedding(color)})
    print(f"Sandbox created at {root}")
    print(f"  admin / {admin_password}   (administrator)")
    print(f"  familia / {member_password} (regular user)")
    print(f"  (also saved to {root / CREDENTIALS_FILE})")


def start(root: Path, *, with_model: bool, host: str, port: int) -> int:
    seed_sandbox(root)
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
            "IRIS_DATA_DIR": str(root / "data"),
            "IRIS_SERVER_MODE": "private",
            "IRIS_SESSION_HTTPS_ONLY": "false",
            "IRIS_LOAD_MODEL": "1" if with_model else "0",
            "IRIS_LOG_FORMAT": "text",
        }
    )
    print(f"Starting local Iris at http://{host}:{port}")
    if not with_model:
        print("Fast mode: gallery, login, accounts, and UI work; AI search/import require --with-model.")
    command = [
        sys.executable, "-m", "uvicorn", "server:app", "--host", host,
        "--port", str(port), "--reload",
    ]
    return subprocess.call(command, cwd=PROJECT_ROOT, env=env)


def run_tests() -> int:
    commands = (
        [sys.executable, "-m", "compileall", "-q", "core", "routers", "scripts", "tests", "server.py"],
        [sys.executable, "-m", "ruff", "check", "core", "routers", "scripts", "tests", "server.py"],
        # One worker per core, as in CI; the suite has no ordering between files.
        [sys.executable, "-m", "pytest", "-q", "-n", "auto"],
    )
    for command in commands:
        if subprocess.call(command, cwd=PROJECT_ROOT) != 0:
            return 1
    return 0


def reset(root: Path, *, confirmed: bool) -> int:
    if not confirmed:
        raise RuntimeError("reset requires --yes")
    marker = root / MARKER
    if not marker.is_file():
        raise RuntimeError(f"refusing to remove {root}: sandbox marker is missing")
    shutil.rmtree(root)
    print(f"Sandbox removed: {root}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", help="sandbox directory; default: .iris-dev")
    subparsers = parser.add_subparsers(dest="command", required=True)
    start_parser = subparsers.add_parser("start")
    start_parser.add_argument("--with-model", action="store_true")
    start_parser.add_argument("--host", default="127.0.0.1")
    start_parser.add_argument("--port", type=int, default=8501)
    reset_parser = subparsers.add_parser("reset")
    reset_parser.add_argument("--yes", action="store_true")
    subparsers.add_parser("test")
    args = parser.parse_args()
    try:
        root = sandbox_root(args.root)
        if args.command == "start":
            return start(root, with_model=args.with_model, host=args.host, port=args.port)
        if args.command == "reset":
            return reset(root, confirmed=args.yes)
        return run_tests()
    except (RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
