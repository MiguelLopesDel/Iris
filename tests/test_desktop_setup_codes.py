"""The one-time code a computer's installer signs in with works once."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

from core.accounts.users_db import create_device, create_user, init_users_db, revoke_device
from core.sync import desktop_agents


def test_a_code_claimed_many_times_at_once_signs_in_one_computer(tmp_path) -> None:
    users_db = tmp_path / "users.db"
    claims = 12
    for _ in range(5):  # the claims must really meet
        code = desktop_agents.create_setup_code(users_db, 7)
        together = threading.Barrier(claims)

        def claim(_: int, code: str = code, together: threading.Barrier = together) -> int | None:
            together.wait(timeout=30)
            return desktop_agents.claim_setup_code(users_db, code)

        with ThreadPoolExecutor(claims) as pool:
            answers = list(pool.map(claim, range(claims)))
        assert [answer for answer in answers if answer is not None] == [7]
        assert desktop_agents.claim_setup_code(users_db, code) is None


def test_signing_out_the_session_that_made_a_code_ends_it(tmp_path) -> None:
    users_db = tmp_path / "users.db"
    init_users_db(users_db)
    user = create_user(users_db, tmp_path, username="alice", password_hash="x")
    browser = create_device(users_db, user.id, "Navegador", "browser", "1" * 64)
    other = create_device(users_db, user.id, "Outro navegador", "browser", "2" * 64)
    ended, kept = (desktop_agents.create_setup_code(users_db, user.id, made_by=d.id) for d in (browser, other))

    assert revoke_device(users_db, user.id, browser.id)

    assert desktop_agents.claim_setup_code(users_db, ended) is None
    assert desktop_agents.claim_setup_code(users_db, kept) == user.id


def test_a_table_from_an_earlier_release_takes_new_codes(tmp_path) -> None:
    users_db = tmp_path / "users.db"
    with sqlite3.connect(users_db) as conn:
        conn.execute(
            "CREATE TABLE desktop_setup_codes (code_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,"
            " expires_at TEXT NOT NULL, used_at TEXT)"
        )
    code = desktop_agents.create_setup_code(users_db, 7)
    assert desktop_agents.claim_setup_code(users_db, code) == 7
