"""Device refresh-token rotation: a lost response must not sign a device out,
and a replaced token used later must end the device's session."""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import core.accounts.users_db as users_db
from core.accounts.auth import hash_password
from core.accounts.device_tokens import token_hash
from core.accounts.users_db import RefreshExchange, exchange_device_refresh_token
from routers import auth


def _device(root: Path, refresh: str = "first"):
    db = root / "users.db"
    user = users_db.create_user(db, root, username="alice", password_hash=hash_password("senha segura 123"))
    device = users_db.create_device(db, user.id, "phone", "android", token_hash(refresh))
    return db, device


def _age_rotation(db: Path, device_id: str, seconds: int) -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE devices SET refresh_rotated_at = ? WHERE id = ?",
            ((datetime.now(UTC) - timedelta(seconds=seconds)).isoformat(), device_id),
        )


def test_the_current_token_rotates_and_stops_being_current(tmp_path: Path):
    db, device = _device(tmp_path)

    assert exchange_device_refresh_token(db, device.id, token_hash("first"), token_hash("second")) is RefreshExchange.ROTATED
    assert users_db.get_device(db, device.id).refresh_token_hash == token_hash("second")
    assert exchange_device_refresh_token(db, device.id, token_hash("second"), token_hash("third")) is RefreshExchange.ROTATED


def test_a_device_that_lost_the_rotation_response_can_retry_with_the_old_token(tmp_path: Path):
    db, device = _device(tmp_path)
    exchange_device_refresh_token(db, device.id, token_hash("first"), token_hash("lost"))

    outcome = exchange_device_refresh_token(db, device.id, token_hash("first"), token_hash("retried"))

    assert outcome is RefreshExchange.ROTATED
    assert users_db.get_device(db, device.id).refresh_token_hash == token_hash("retried")
    assert users_db.get_device(db, device.id).revoked_at is None


def test_retrying_does_not_extend_the_grace_period(tmp_path: Path):
    db, device = _device(tmp_path)
    exchange_device_refresh_token(db, device.id, token_hash("first"), token_hash("lost"))
    _age_rotation(db, device.id, 100)

    exchange_device_refresh_token(db, device.id, token_hash("first"), token_hash("retried"), grace_seconds=120)
    _age_rotation(db, device.id, 130)

    assert exchange_device_refresh_token(
        db, device.id, token_hash("first"), token_hash("again"), grace_seconds=120,
    ) is RefreshExchange.REUSED


def test_a_replaced_token_after_the_grace_period_revokes_the_device(tmp_path: Path):
    db, device = _device(tmp_path)
    exchange_device_refresh_token(db, device.id, token_hash("first"), token_hash("second"))
    _age_rotation(db, device.id, users_db.REFRESH_REUSE_GRACE_SECONDS + 1)

    assert exchange_device_refresh_token(db, device.id, token_hash("first"), token_hash("stolen")) is RefreshExchange.REUSED

    revoked = users_db.get_device(db, device.id)
    assert revoked.revoked_at is not None
    assert revoked.token_version == device.token_version + 1, "its access tokens stop working too"
    assert exchange_device_refresh_token(db, device.id, token_hash("second"), token_hash("x")) is RefreshExchange.INVALID


def test_an_unknown_token_is_refused_without_revoking(tmp_path: Path):
    db, device = _device(tmp_path)

    assert exchange_device_refresh_token(db, device.id, token_hash("guess"), token_hash("x")) is RefreshExchange.INVALID
    assert exchange_device_refresh_token(db, "no-such-device", token_hash("first"), token_hash("x")) is RefreshExchange.INVALID
    assert users_db.get_device(db, device.id).revoked_at is None


def test_a_database_from_before_gains_the_rotation_columns(tmp_path: Path):
    db = tmp_path / "users.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE devices (id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL, "
            "platform TEXT NOT NULL DEFAULT '', refresh_token_hash TEXT NOT NULL, "
            "token_version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, "
            "last_seen_at TEXT NOT NULL, revoked_at TEXT)"
        )

    users_db.init_users_db(db)

    with sqlite3.connect(db) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(devices)")}
    assert {"previous_refresh_token_hash", "refresh_rotated_at"} <= columns


def _client(db: Path) -> TestClient:
    app = FastAPI()
    app.include_router(auth.router)
    app.state.users_db_path = db
    app.state.auth_secret = "s" * 64
    return TestClient(app)


def test_the_endpoint_answers_a_retry_with_the_old_token(tmp_path: Path):
    db, device = _device(tmp_path)
    client = _client(db)

    first = client.post("/api/auth/devices/refresh", data={"device_id": device.id, "refresh_token": "first"})
    assert first.status_code == 200, first.text
    # The phone gave up on that response and asks again with what it has.
    retry = client.post("/api/auth/devices/refresh", data={"device_id": device.id, "refresh_token": "first"})
    assert retry.status_code == 200, retry.text

    latest = retry.json()["refresh_token"]
    assert latest != first.json()["refresh_token"]
    after = client.post("/api/auth/devices/refresh", data={"device_id": device.id, "refresh_token": latest})
    assert after.status_code == 200, after.text


def test_the_endpoint_revokes_a_device_whose_old_token_comes_back_late(tmp_path: Path):
    db, device = _device(tmp_path)
    client = _client(db)
    current = client.post(
        "/api/auth/devices/refresh", data={"device_id": device.id, "refresh_token": "first"},
    ).json()["refresh_token"]
    _age_rotation(db, device.id, users_db.REFRESH_REUSE_GRACE_SECONDS + 1)

    late = client.post("/api/auth/devices/refresh", data={"device_id": device.id, "refresh_token": "first"})
    assert late.status_code == 401
    legit = client.post("/api/auth/devices/refresh", data={"device_id": device.id, "refresh_token": current})
    assert legit.status_code == 401, "the whole session ends, the copy and the original alike"


def test_a_device_signs_out_with_the_token_it_holds_even_after_a_lost_answer(tmp_path: Path):
    db, device = _device(tmp_path)
    assert not users_db.end_device_session(db, device.id, token_hash("someone else's"))
    assert not users_db.end_device_session(db, device.id, "")
    exchange_device_refresh_token(db, device.id, token_hash("first"), token_hash("lost"))

    assert users_db.end_device_session(db, device.id, token_hash("first"))
    assert users_db.get_device(db, device.id).revoked_at is not None
    assert not users_db.end_device_session(db, device.id, token_hash("first"))
