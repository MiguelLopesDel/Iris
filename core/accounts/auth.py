"""Password hashing and session payload helpers for Iris accounts."""
from __future__ import annotations

import os
import secrets
from pathlib import Path

from pwdlib import PasswordHash

from core.accounts.password_policy import check_length

_password_hash = PasswordHash.recommended()
_DUMMY_HASH = _password_hash.hash("iris-not-a-real-password")


def hash_password(password: str) -> str:
    """Hashes a password of at least the minimum length.

    Choosing a password also goes through
    :func:`core.accounts.password_policy.check_new_password`, which refuses common ones.
    """
    check_length(password)
    return _password_hash.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    # Always execute one verification to make unknown usernames less distinguishable.
    return _password_hash.verify(password, password_hash or _DUMMY_HASH)


def load_or_create_secret(path: Path) -> str:
    configured = os.environ.get("IRIS_SECRET_KEY")
    if configured:
        return configured
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_urlsafe(48)
    # Written whole under a private name, then linked into place: the link
    # fails if another process got there first, and then its key is the one.
    # Creating the file itself with O_EXCL let a second process fail, or read
    # it before the first had written the key.
    pending = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(secret)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(pending, path)
        except FileExistsError:
            return path.read_text(encoding="utf-8").strip()
    finally:
        pending.unlink(missing_ok=True)
    return secret
