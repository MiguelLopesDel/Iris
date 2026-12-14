"""Pausing AI processing (ADR 0002, decision 3).

A pause stops handing out new work and keeps everything: what was computed
stays, a result for work already handed out is accepted, and resuming
continues where it stopped. It is not "no AI" (consent) nor "erase AI data".
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from core.accounts.auth import hash_password
from core.accounts.users_db import create_device, create_user, set_device_ai_paused
from core.ai import ai_policy
from tests.test_ai_jobs import MODEL, _result
from tests.test_ai_result_producers import _client, instance  # noqa: F401


def _users(tmp_path: Path):
    db = tmp_path / "users.db"
    ana = create_user(db, tmp_path, username="ana", password_hash=hash_password("senha segura 123"), is_admin=True)
    device = create_device(db, ana.id, "PC", "ai-worker", "x" * 64)
    return db, ana, device


def test_a_paused_computer_gets_no_new_work(tmp_path):
    db, _ana, device = _users(tmp_path)
    assert ai_policy.worker_pause(db, device.id) == ""

    set_device_ai_paused(db, device.id, True)
    assert ai_policy.worker_pause(db, device.id) == "computer"

    set_device_ai_paused(db, device.id, False)
    assert ai_policy.worker_pause(db, device.id) == ""


# ── End to end ──────────────────────────────────────────────────────────────

def _claim(client) -> tuple[list[str], str]:
    status, body = client.request("POST", "/api/ai-jobs/claim?limit=10")
    assert status == 200, body
    return sorted(job["filename"] for job in body["jobs"]), body.get("paused", "")


def _release(base_data: Path) -> None:
    """Let the next claim see every item again, as after the leases ran out."""
    for db in (base_data / "users").glob("*/iris.db"):
        with sqlite3.connect(db) as conn:
            conn.execute("DELETE FROM ai_jobs")


def test_pausing_the_instance_stops_work_and_resuming_continues(instance, tmp_path, monkeypatch):  # noqa: F811
    base, data = instance
    ana = _client(base, "ana", tmp_path / "ana", monkeypatch)

    status, _ = ana.request("PUT", "/api/admin/settings", json_body={"ai_paused": "on"})
    assert status == 200
    assert _claim(ana) == ([], "instance")
    status, body = ana.request("GET", "/api/ai-jobs/status")
    assert (body["paused"], body["pending"]) == ("instance", 0)

    ana.request("PUT", "/api/admin/settings", json_body={"ai_paused": "off"})
    assert _claim(ana) == (["ana_0.jpg", "ana_1.jpg", "bia_0.jpg", "bia_1.jpg"], "")


def test_work_already_handed_out_is_accepted_after_a_pause(instance, tmp_path, monkeypatch):  # noqa: F811
    base, data = instance
    ana = _client(base, "ana", tmp_path / "ana", monkeypatch)
    status, body = ana.request("POST", "/api/ai-jobs/claim?limit=1")
    job = body["jobs"][0]

    ana.request("PUT", "/api/admin/settings", json_body={"ai_paused": "on"})
    status, _ = ana.request("POST", f"/api/ai-jobs/{job['id']}/result",
                            json_body={**_result(), "sha256": job["sha256"], "model_name": MODEL})

    assert status == 200


def test_an_administrator_pauses_one_computer(instance, tmp_path, monkeypatch):  # noqa: F811
    base, data = instance
    ana = _client(base, "ana", tmp_path / "ana", monkeypatch)
    other = _client(base, "ana", tmp_path / "ana-2", monkeypatch)

    status, _ = ana.request("POST", f"/api/admin/ai/workers/{other.config.device_id}/pause", json_body={"paused": True})
    assert status == 200
    assert _claim(other) == ([], "computer")
    assert len(_claim(ana)[0]) == 4
    status, body = ana.request("GET", "/api/admin/ai")
    assert {w["id"]: w["paused"] for w in body["workers"]}.get(other.config.device_id, True) is True

    _release(data)
    ana.request("POST", f"/api/admin/ai/workers/{other.config.device_id}/pause", json_body={"paused": False})
    assert len(_claim(other)[0]) == 4


def test_a_member_pauses_her_library_and_her_own_computer(instance, tmp_path, monkeypatch):  # noqa: F811
    base, data = instance
    ana = _client(base, "ana", tmp_path / "ana", monkeypatch)
    bia = _client(base, "bia", tmp_path / "bia", monkeypatch)

    status, state = bia.request("PUT", "/api/me/ai/pause", json_body={"paused": True})
    assert (status, state["paused"], state["enabled"]) == (200, True, True)
    # The administrator's computer goes on with the other libraries.
    assert _claim(ana) == (["ana_0.jpg", "ana_1.jpg"], "")
    assert _claim(bia) == ([], "")

    bia.request("PUT", "/api/me/ai/pause", json_body={"paused": False})
    assert _claim(bia) == (["bia_0.jpg", "bia_1.jpg"], "")

    # Her own computer: she may pause it; not someone else's, and not through the admin route.
    status, _ = bia.request("POST", f"/api/me/ai/workers/{bia.config.device_id}/pause", json_body={"paused": True})
    assert status == 200
    assert _claim(bia)[1] == "computer"
    status, _ = bia.request("POST", f"/api/me/ai/workers/{ana.config.device_id}/pause", json_body={"paused": True})
    assert status == 404
    status, _ = bia.request("POST", f"/api/admin/ai/workers/{ana.config.device_id}/pause", json_body={"paused": True})
    assert status == 403


def test_the_worker_says_why_it_got_nothing(instance, tmp_path, monkeypatch):  # noqa: F811
    from tests.test_ai_jobs import iris_ai_worker

    base, _data = instance
    ana = _client(base, "ana", tmp_path / "ana", monkeypatch)
    ana.request("PUT", "/api/admin/settings", json_body={"ai_paused": "on"})
    said: list[str] = []

    totals = iris_ai_worker.work_once(ana, log=said.append)

    assert totals == {"done": 0, "failed": 0}
    assert said == [iris_ai_worker.PAUSED["instance"]]
