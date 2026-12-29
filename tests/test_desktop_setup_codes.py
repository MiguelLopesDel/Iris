"""The one-time code a computer's installer signs in with works once."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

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
