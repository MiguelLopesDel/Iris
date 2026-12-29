"""Release checks and the request channel to the host update agent."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from core.instance import updates
from core.instance.updates import UpdateChecker, newest_stable, parse_version, request_update
from routers.admin import router as admin_router


def test_only_stable_tags_count_and_the_highest_wins():
    tags = ["v0.8.0", "v0.10.0-rc.1", "v0.9.0", "v0.10.0", "latest", "v1.0", "v0.9.12"]
    assert newest_stable(tags) == "0.10.0"
    assert newest_stable(["v1.0.0-rc.2", "nightly"]) is None
    # Numeric, not alphabetical: 0.10.0 is newer than 0.9.12.
    assert parse_version("0.10.0") > parse_version("v0.9.12")


def test_a_newer_release_is_reported_as_available():
    checker = UpdateChecker("0.9.0", fetch=lambda repo: ["v0.9.0", "v0.10.0"], clock=lambda: 0, enabled=True)
    info = checker.check()
    assert (info.current, info.latest, info.available, info.error) == ("0.9.0", "0.10.0", True, None)
    assert info.checked_at == "1970-01-01T00:00:00+00:00"


def test_the_running_release_or_an_older_one_is_not_an_update():
    same = UpdateChecker("0.9.0", fetch=lambda repo: ["v0.9.0"], enabled=True).check()
    older = UpdateChecker("0.9.0", fetch=lambda repo: ["v0.8.0"], enabled=True).check()
    assert not same.available and not older.available
    # A development checkout ahead of every tag is not offered a downgrade either.
    assert not UpdateChecker("1.0.0", fetch=lambda repo: ["v0.9.0"], enabled=True).check().available


def test_a_failed_check_keeps_the_last_answer_and_says_why():
    answers = iter([["v0.10.0"]])

    def fetch(repo):
        try:
            return next(answers)
        except StopIteration:
            raise OSError("network down") from None

    checker = UpdateChecker("0.9.0", fetch=fetch, enabled=True)
    checker.check()
    info = checker.check()
    assert info.latest == "0.10.0" and info.available
    assert info.error


def test_disabled_checks_never_call_out():
    def fetch(repo):
        raise AssertionError("must not be called")

    info = UpdateChecker("0.9.0", fetch=fetch, enabled=False).check()
    assert info.enabled is False and info.latest is None


def _install_agent(data_dir: Path) -> Path:
    folder = data_dir / updates.UPDATER_DIR
    folder.mkdir(parents=True)
    (folder / updates.AGENT_FILE).write_text("{}")
    return folder


def test_a_request_needs_the_host_agent(tmp_path: Path):
    with pytest.raises(updates.UpdateRequestError, match="updater install"):
        request_update(tmp_path, requested_by="alice")
    assert not (tmp_path / updates.UPDATER_DIR / updates.REQUEST_FILE).exists()


def test_a_request_is_written_whole_and_carries_no_command(tmp_path: Path):
    folder = _install_agent(tmp_path)
    request_update(tmp_path, requested_by="alice", clock=lambda: 0)
    body = json.loads((folder / updates.REQUEST_FILE).read_text())
    assert body == {"requested_by": "alice", "requested_at": "1970-01-01T00:00:00+00:00"}
    assert not list(folder.glob(".*.tmp"))


def test_a_folder_the_server_cannot_write_says_how_to_fix_it(tmp_path: Path):
    """An older agent left data/updater to root: a clear refusal, not a server error."""
    folder = _install_agent(tmp_path)
    folder.chmod(0o555)
    try:
        if os.access(folder, os.W_OK):
            pytest.skip("running as root: every folder is writable")
        with pytest.raises(updates.UpdateRequestError, match="updater install"):
            request_update(tmp_path, requested_by="alice")
    finally:
        folder.chmod(0o755)


def test_a_second_request_is_refused_while_one_is_pending_or_running(tmp_path: Path):
    folder = _install_agent(tmp_path)
    request_update(tmp_path, requested_by="alice")
    with pytest.raises(updates.UpdateRequestError, match="andamento"):
        request_update(tmp_path, requested_by="alice")
    (folder / updates.REQUEST_FILE).unlink()
    (folder / updates.STATUS_FILE).write_text(json.dumps({"state": "running"}))
    with pytest.raises(updates.UpdateRequestError, match="andamento"):
        request_update(tmp_path, requested_by="alice")


def test_an_update_cut_short_by_the_host_does_not_block_the_next_ones(tmp_path: Path):
    folder = _install_agent(tmp_path)
    started = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    (folder / updates.STATUS_FILE).write_text(
        json.dumps({"state": "running", "started_at": "2026-09-01T12:00:00Z"})
    )

    soon = (started + timedelta(hours=1)).timestamp()
    assert updates.updater_state(tmp_path, clock=lambda: soon).status["state"] == "running"
    with pytest.raises(updates.UpdateRequestError, match="andamento"):
        request_update(tmp_path, requested_by="alice", clock=lambda: soon)

    next_day = (started + timedelta(days=1)).timestamp()
    assert updates.updater_state(tmp_path, clock=lambda: next_day).status["state"] == "failed"
    request_update(tmp_path, requested_by="alice", clock=lambda: next_day)
    assert (folder / updates.REQUEST_FILE).exists()


# -- API ---------------------------------------------------------------------------


def _client(tmp_path: Path, *, admin: bool) -> TestClient:
    app = FastAPI()
    app.state.multiuser_enabled = True
    app.state.data_dir = tmp_path
    app.state.update_checker = UpdateChecker("0.9.0", fetch=lambda repo: ["v0.10.0"], enabled=True)

    @app.middleware("http")
    async def sign_in(request: Request, call_next):
        request.state.iris_user = SimpleNamespace(username="alice", is_admin=admin)
        return await call_next(request)

    app.include_router(admin_router)
    return TestClient(app)


def test_admins_see_and_refresh_the_release_status(tmp_path: Path):
    client = _client(tmp_path, admin=True)
    assert client.get("/api/admin/update").json()["latest"] is None
    body = client.post("/api/admin/update/check").json()
    assert (body["current"], body["latest"], body["available"]) == ("0.9.0", "0.10.0", True)
    assert body["updater"] == {"installed": False, "pending": False, "status": None}


def test_applying_without_the_agent_explains_how_to_enable_it(tmp_path: Path):
    response = _client(tmp_path, admin=True).post("/api/admin/update/apply")
    assert response.status_code == 409
    assert "updater install" in response.json()["detail"]


def test_applying_leaves_a_request_for_the_agent(tmp_path: Path):
    _install_agent(tmp_path)
    response = _client(tmp_path, admin=True).post("/api/admin/update/apply")
    assert response.status_code == 202
    assert response.json()["updater"]["pending"] is True


def test_other_accounts_cannot_see_or_trigger_updates(tmp_path: Path):
    _install_agent(tmp_path)
    client = _client(tmp_path, admin=False)
    assert client.get("/api/admin/update").status_code == 403
    assert client.post("/api/admin/update/apply").status_code == 403
    assert not (tmp_path / updates.UPDATER_DIR / updates.REQUEST_FILE).exists()


# -- the newest Android app, asked once for every phone ----------------------------


def _github_release(tag: str = "v0.14.0", *, apk: bool = True, **flags) -> dict:
    assets = [{"name": "iris-0.14.0-mapping.txt", "browser_download_url": "https://example.com/m"}]
    if apk:
        assets.append({"name": "iris-0.14.0.apk", "browser_download_url": "https://example.com/iris.apk"})
    return {"tag_name": tag, "assets": assets, **flags}


def test_only_a_stable_release_with_an_https_apk_is_offered():
    assert updates.parse_app_release(_github_release()) == updates.AppRelease(
        "0.14.0", "https://example.com/iris.apk"
    )
    assert updates.parse_app_release(_github_release(apk=False)) is None
    assert updates.parse_app_release(_github_release(prerelease=True)) is None
    assert updates.parse_app_release(_github_release("v1.0.0-rc.1")) is None
    insecure = {"tag_name": "v0.14.0", "assets": [{"name": "a.apk", "browser_download_url": "http://x/a.apk"}]}
    assert updates.parse_app_release(insecure) is None


def test_a_release_without_an_apk_leaves_the_newest_one_that_has_it():
    """A release that changed nothing in the app has no APK; phones behind still update."""
    releases = [
        _github_release("v0.19.0", apk=False),
        _github_release("v0.20.0-rc.1"),
        {**_github_release("v0.18.0"), "assets": [
            {"name": "iris-0.18.0.apk", "browser_download_url": "https://example.com/0.18.apk"}]},
        _github_release("v0.17.0"),
    ]
    assert updates.parse_app_release(releases) == updates.AppRelease(
        "0.18.0", "https://example.com/0.18.apk"
    )
    assert updates.parse_app_release([_github_release(apk=False)]) is None
    assert updates.parse_app_release([]) is None


def test_phones_share_one_question_to_github_and_repeat_it_with_the_etag():
    now = [0.0]
    asked: list[str | None] = []

    def fetch(_repo, etag):
        asked.append(etag)
        return (None, etag) if etag else (_github_release(), '"e1"')

    checker = updates.AppReleaseChecker(fetch=fetch, clock=lambda: now[0], enabled=True, every=900)
    for _ in range(50):  # every phone opening the app within the interval
        assert checker.latest().version == "0.14.0"
    now[0] = 901
    assert checker.latest().version == "0.14.0"  # a 304 keeps the answer

    assert asked == [None, '"e1"']


def test_a_release_whose_apk_is_not_attached_yet_is_asked_for_again_in_full():
    now = [0.0]
    answers = iter([(_github_release(apk=False), '"no-apk"'), (_github_release(), '"e2"')])
    asked: list[str | None] = []

    def fetch(_repo, etag):
        asked.append(etag)
        return next(answers)

    checker = updates.AppReleaseChecker(fetch=fetch, clock=lambda: now[0], enabled=True, every=900)
    assert checker.latest() is None
    now[0] = 901
    assert checker.latest().version == "0.14.0"
    assert asked == [None, None]


def test_a_failed_question_keeps_the_last_app_release():
    now = [0.0]
    calls = iter([(_github_release(), '"e"')])

    def fetch(_repo, _etag):
        return next(calls)  # the second call raises StopIteration, like a network error

    checker = updates.AppReleaseChecker(fetch=fetch, clock=lambda: now[0], enabled=True, every=900)
    checker.latest()
    now[0] = 901
    assert checker.latest().version == "0.14.0"


def test_signed_in_phones_read_the_app_release_from_the_server():
    from routers.app_release import router

    app = FastAPI()
    app.state.app_release_checker = updates.AppReleaseChecker(
        fetch=lambda _repo, _etag: (_github_release(), None), enabled=True
    )
    app.include_router(router)
    body = TestClient(app).get("/api/app/latest-release").json()
    assert body == {"version": "0.14.0", "apk_url": "https://example.com/iris.apk"}

    app.state.app_release_checker = updates.AppReleaseChecker(enabled=False)
    assert TestClient(app).get("/api/app/latest-release").json() == {"version": None, "apk_url": None}
