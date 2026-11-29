"""Members processing their own photos on their own computers (ADR 0002, decision 5).

A member's computer works on that member's library only, whatever the
instance does itself, while the administrator accepts members' results and
the member allows AI. An administrator's computer still follows the
instance's mode.
"""
from __future__ import annotations

from tests.test_ai_jobs import PASSWORD, iris_ai_worker, iris_sync
from tests.test_ai_result_producers import _client, instance  # noqa: F401


def _claim(client) -> tuple[list[str], str]:
    status, body = client.request("POST", "/api/ai-jobs/claim?limit=10")
    assert status == 200, body
    return sorted(job["filename"] for job in body["jobs"]), body.get("paused", "")


def _settings(admin, **values) -> None:
    status, body = admin.request("PUT", "/api/admin/settings", json_body=values)
    assert status == 200, body


def test_a_member_processes_her_photos_even_when_the_instance_processes_nothing(instance, tmp_path, monkeypatch):  # noqa: F811
    base, _data = instance
    ana = _client(base, "ana", tmp_path / "ana", monkeypatch)
    bia = _client(base, "bia", tmp_path / "bia", monkeypatch)
    _settings(ana, ai_processing="off")

    assert _claim(ana) == ([], "")  # the instance's own computer follows its mode
    assert _claim(bia) == (["bia_0.jpg", "bia_1.jpg"], "")  # never anyone else's items


def test_the_administrator_may_refuse_members_computers(instance, tmp_path, monkeypatch):  # noqa: F811
    base, _data = instance
    ana = _client(base, "ana", tmp_path / "ana", monkeypatch)
    bia = _client(base, "bia", tmp_path / "bia", monkeypatch)
    status, body = bia.request("POST", "/api/ai-jobs/claim?limit=1")
    leased = body["jobs"][0]

    _settings(ana, ai_member_workers="off")

    assert _claim(bia) == ([], "not_accepted")
    # A refused computer's results are not taken, even for work handed out before.
    status, _ = bia.request("POST", f"/api/ai-jobs/{leased['id']}/result", json_body={})
    assert status == 404
    said: list[str] = []
    iris_ai_worker.work_once(bia, log=said.append)
    assert said == [iris_ai_worker.PAUSED["not_accepted"]]
    # The instance's own computers are not affected; the item her computer had
    # leased comes back when the lease runs out.
    assert _claim(ana)[0] == sorted({"ana_0.jpg", "ana_1.jpg", "bia_0.jpg", "bia_1.jpg"} - {leased["filename"]})


def test_a_member_who_turned_ai_off_is_told_why(instance, tmp_path, monkeypatch):  # noqa: F811
    base, _data = instance
    bia = _client(base, "bia", tmp_path / "bia", monkeypatch)

    bia.request("PUT", "/api/me/ai", json_body={"enabled": False})

    assert _claim(bia) == ([], "consent_off")


def test_a_member_sees_her_own_processing_computers(instance, tmp_path, monkeypatch):  # noqa: F811
    base, _data = instance
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "bia-worker"))
    worker = iris_sync.login(base, "bia", PASSWORD, "PC da Bia", iris_ai_worker.WorkerConfig, platform="ai-worker")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "ana-worker"))
    iris_sync.login(base, "ana", PASSWORD, "PC da Ana", iris_ai_worker.WorkerConfig, platform="ai-worker")
    bia = _client(base, "bia", tmp_path / "bia", monkeypatch)

    status, body = bia.request("GET", "/api/me/ai/workers")
    assert status == 200
    assert body["accepted"] is True
    assert [(w["name"], w["paused"]) for w in body["workers"]] == [("PC da Bia", False)]

    bia.request("POST", f"/api/me/ai/workers/{worker.device_id}/pause", json_body={"paused": True})
    status, body = bia.request("GET", "/api/me/ai/workers")
    assert body["workers"][0]["paused"] is True
    status, state = bia.request("GET", "/api/me/ai")
    assert state["member_workers"] is True
