"""scripts/staging.sh: it must only ever touch its own staging installation.

Each test builds a throwaway "GitHub" repository (main plus pull request refs),
a staging checkout cloned from it, and fake docker/curl commands that record
every call. Nothing here talks to a real Docker daemon or server.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "staging.sh"
FORBIDDEN = ("down", " rm", "prune", "volume", "--force", "kill")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def staging(tmp_path: Path):
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "app.txt").write_text("base\n")
    (seed / "Dockerfile").write_text("FROM scratch\n")
    (seed / "docker-compose.staging-code.yml").write_text("services: {}\n")
    (seed / "scripts").mkdir()
    (seed / "scripts" / "staging.sh").write_text(SCRIPT.read_text())
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "base")
    # PR 7 changes another file; PR 8 conflicts with PR 9.
    prs = {7: ("feature.txt", "seven\n"), 8: ("app.txt", "eight\n"), 9: ("app.txt", "nine\n")}
    for number, (name, content) in prs.items():
        git(seed, "checkout", "-q", "-b", f"pr{number}", "main")
        (seed / name).write_text(content)
        git(seed, "add", name)
        git(seed, "commit", "-q", "-m", f"pr {number}")
        git(seed, "checkout", "-q", "main")
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    for number in (7, 8, 9):
        sha = git(seed, "rev-parse", f"pr{number}")
        git(origin, "update-ref", f"refs/pull/{number}/head", sha)

    checkout = tmp_path / "Iris-staging"
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    (checkout / ".env").write_text(
        "COMPOSE_PROJECT_NAME=iris-staging\nIRIS_PORT=8502\nIRIS_BIND=127.0.0.1\n"
    )

    fake = tmp_path / "fake"
    fake.mkdir()
    log = tmp_path / "docker.log"
    config = {
        "services": {"iris": {
            "image": "ghcr.io/miguellopesdel/iris:dev",
            "volumes": [
                {"type": "bind", "source": "/srv/staging/data", "target": "/app/data"},
                {"type": "bind", "source": "/srv/staging/media", "target": "/app/media"},
            ],
            "ports": [{"published": "8502"}],
        }}
    }
    (fake / "config.json").write_text(json.dumps(config))
    (fake / "ps-a.txt").write_text("abc\tiris\nown\tiris-staging\n")
    (fake / "ps-ports.txt").write_text("iris\t0.0.0.0:8501->8501/tcp\n")
    (fake / "inspect-abc.txt").write_text("/srv/production/data\n/srv/production/media\n")
    docker = fake / "docker"
    docker.write_text(f"""#!/usr/bin/env bash
echo "$*" >> {log}
F={fake}
printf '%s\t%s\n' "$COMPOSE_FILE" "$IRIS_COMMIT" >> $F/compose-env.txt
case "$*" in
  info) [ -e $F/needs-sudo ] && exit 1; exit 0 ;;
  "image inspect "*) cat $F/image-key.txt 2>/dev/null || true ;;
  *"config --format json"*) cat $F/config.json ;;
  "ps -a "*) cat $F/ps-a.txt ;;
  "ps --format"*) cat $F/ps-ports.txt ;;
  inspect*)
    shift 3  # inspect --format FORMAT, then the container ids
    for id in "$@"; do
      [ -f "$F/inspect-$id.txt" ] && sed "s/^/$id\t/" "$F/inspect-$id.txt"
    done
    true ;;
  *" build iris")
    status="${{FAKE_BUILD_STATUS:-0}}"
    [ "$status" = 0 ] && printf '%s\n' "$IRIS_STAGING_DEPS_KEY" > $F/image-key.txt
    exit "$status" ;;
  *) exit 0 ;;
esac
""")
    docker.chmod(0o755)
    # Like the real one, sudo starts the command with a clean environment.
    sudo = fake / "sudo"
    sudo.write_text(f'#!/usr/bin/env bash\n[ "$1" = -n ] && shift\nexec env -i PATH="{fake}:/usr/bin:/bin" "$@"\n')
    sudo.chmod(0o755)
    curl = fake / "curl"
    curl.write_text('#!/usr/bin/env bash\necho \'{"status":"ok"}\'\n')
    curl.chmod(0o755)

    def run(*args: str, **env: str) -> subprocess.CompletedProcess:
        environment = {
            **os.environ,
            "IRIS_STAGING_DOCKER": str(docker),
            "PATH": f"{fake}:{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
            **env,
        }
        return subprocess.run(
            ["bash", str(checkout / "scripts" / "staging.sh"), *args],
            cwd=checkout, env=environment, capture_output=True, text=True,
        )

    def calls() -> list[str]:
        return log.read_text().splitlines() if log.exists() else []

    return checkout, fake, run, calls


def head(checkout: Path) -> str:
    return git(checkout, "rev-parse", "HEAD")


def assert_nothing_destructive(calls: list[str]) -> None:
    for call in calls:
        assert not any(word in f" {call}" for word in FORBIDDEN), call


def test_update_with_a_pr_builds_and_restarts_only_its_own_project(staging):
    checkout, _, run, calls = staging
    before = head(checkout)

    result = run("update", "--pr", "7")

    assert result.returncode == 0, result.stderr
    assert (checkout / "feature.txt").read_text() == "seven\n"
    changing = [c for c in calls() if " build " in f" {c} " or " up " in f" {c} "]
    assert changing == [
        "compose -p iris-staging build iris",
        "compose -p iris-staging up -d --no-build iris",
    ]
    assert git(checkout, "rev-parse", "refs/staging/previous") == before
    assert_nothing_destructive(calls())


def test_refuses_without_a_staging_project_name(staging):
    checkout, _, run, calls = staging
    for env_text in ("IRIS_PORT=8502\n", "COMPOSE_PROJECT_NAME=iris\n"):
        (checkout / ".env").write_text(env_text)
        result = run("update")
        assert result.returncode != 0
        assert "refusing" in result.stderr
    assert calls() == []


def test_refuses_when_its_data_directory_belongs_to_another_installation(staging):
    _, fake, run, calls = staging
    (fake / "inspect-abc.txt").write_text("/srv/staging/data\n")
    before = calls()

    result = run("update")

    assert result.returncode != 0
    assert "/srv/staging/data" in result.stderr and "another installation" in result.stderr
    assert not any(" build " in f" {c} " for c in calls()[len(before):])


def test_refuses_when_its_port_is_published_by_another_installation(staging):
    _, fake, run, calls = staging
    (fake / "ps-ports.txt").write_text("iris\t0.0.0.0:8502->8501/tcp\n")

    result = run("update")

    assert result.returncode != 0 and "port 8502" in result.stderr
    assert not any(" build " in f" {c} " for c in calls())


def test_refuses_when_tracked_files_have_local_changes(staging):
    checkout, _, run, calls = staging
    (checkout / "app.txt").write_text("edited on the server\n")

    result = run("update")

    assert result.returncode != 0 and "local changes" in result.stderr
    assert (checkout / "app.txt").read_text() == "edited on the server\n"
    assert calls() == []


def test_dry_run_checks_everything_and_changes_nothing(staging):
    checkout, _, run, calls = staging
    before = head(checkout)

    result = run("update", "--pr", "7", "--dry-run")

    assert result.returncode == 0, result.stderr
    assert "dry run" in result.stdout
    assert head(checkout) == before
    assert not any(" build " in f" {c} " or " up " in f" {c} " for c in calls())


def test_a_conflicting_pr_puts_the_checkout_back_and_builds_nothing(staging):
    checkout, _, run, calls = staging
    before = head(checkout)

    result = run("update", "--pr", "8", "--pr", "9")

    assert result.returncode != 0 and "does not merge cleanly" in result.stderr
    assert head(checkout) == before
    assert git(checkout, "status", "--porcelain", "--untracked-files=no") == ""
    assert not any(" build " in f" {c} " for c in calls())


def test_a_failed_build_puts_the_checkout_back_and_leaves_the_container(staging):
    checkout, _, run, calls = staging
    before = head(checkout)

    result = run("update", "--pr", "7", FAKE_BUILD_STATUS="1")

    assert result.returncode != 0 and "build failed" in result.stderr
    assert head(checkout) == before
    assert not any(" up " in f" {c} " for c in calls())


def test_rollback_returns_to_the_previous_deployment(staging):
    checkout, _, run, _ = staging
    first = head(checkout)
    assert run("update", "--pr", "7").returncode == 0
    with_pr = head(checkout)

    result = run("rollback")

    assert result.returncode == 0, result.stderr
    assert head(checkout) == first
    # And back again: the PR deployment is kept even though it is on no branch.
    assert run("rollback").returncode == 0
    assert head(checkout) == with_pr


def test_rejects_a_pr_that_is_not_a_number(staging):
    _, _, run, calls = staging
    result = run("update", "--pr", "7;rm -rf /")
    assert result.returncode != 0 and "PR number" in result.stderr
    assert calls() == []


# --- refresh-data: staging takes a copy of a production backup. -------------


@pytest.fixture
def refreshable(staging, tmp_path: Path):
    """Staging with real data folders, and a verified backup of a "production"."""
    checkout, fake, run, calls = staging
    import shutil

    from core import instance_backup

    # The command verifies the backup with the checkout's own code.
    shutil.copytree(Path(__file__).resolve().parents[1] / "core", checkout / "core")

    live = tmp_path / "staging-disk"
    for name, files in {
        "data": {"accounts.txt": "staging accounts", "identity_key.pem": "staging key",
                 "instance_id": "staging-id", "tls/local-ca.key": "staging ca"},
        "media": {"old.jpg": "staging photo"},
    }.items():
        for relative, text in files.items():
            (live / name / relative).parent.mkdir(parents=True, exist_ok=True)
            (live / name / relative).write_text(text)
    config = json.loads((fake / "config.json").read_text())
    config["services"]["iris"]["volumes"] = [
        {"type": "bind", "source": str(live / "data"), "target": "/app/data"},
        {"type": "bind", "source": str(live / "media"), "target": "/app/media"},
    ]
    (fake / "config.json").write_text(json.dumps(config))

    production = tmp_path / "production"
    for relative, text in {
        "data/accounts.txt": "production accounts", "data/identity_key.pem": "production key",
        "data/instance_id": "production-id", "data/secret_key": "production secret",
        "data/tls/local-ca.key": "production ca", "media/new.jpg": "production photo",
    }.items():
        (production / relative).parent.mkdir(parents=True, exist_ok=True)
        (production / relative).write_text(text)
    import sqlite3

    with sqlite3.connect(production / "data" / "users.db") as connection:  # no accounts yet
        connection.execute("CREATE TABLE users (id INTEGER, db_path TEXT, media_root TEXT)")
    backups = tmp_path / "backups"
    backups.mkdir()
    snapshot = instance_backup.create(
        {"data": production / "data", "media": production / "media"}, backups
    ).snapshot
    return checkout, run, calls, live, snapshot


def test_refresh_data_copies_the_backup_and_keeps_staging_itself(refreshable):
    _, run, calls, live, snapshot = refreshable

    result = run("refresh-data", "--from", str(snapshot))

    assert result.returncode == 0, result.stderr
    assert (live / "data" / "accounts.txt").read_text() == "production accounts"
    assert (live / "media" / "new.jpg").read_text() == "production photo"
    assert not (live / "media" / "old.jpg").exists()
    # Its own identity, never production's.
    assert (live / "data" / "identity_key.pem").read_text() == "staging key"
    assert (live / "data" / "instance_id").read_text() == "staging-id"
    assert (live / "data" / "tls" / "local-ca.key").read_text() == "staging ca"
    assert not (live / "data" / "secret_key").exists()
    aside = next(live.glob("data.production-identity-*"))
    assert (aside / "secret_key").read_text() == "production secret"
    # Copies are writable; the previous data is kept.
    (live / "data" / "accounts.txt").write_text("written by staging")
    assert (next(live.glob("data.before-refresh-*")) / "accounts.txt").read_text() == "staging accounts"
    assert (next(live.glob("media.before-refresh-*")) / "old.jpg").is_file()
    changing = [c for c in calls() if " stop " in f" {c} " or " up " in f" {c} "]
    assert changing == [
        "compose -p iris-staging stop iris",
        "compose -p iris-staging up -d --no-build iris",
    ]
    assert_nothing_destructive(calls())


def test_refresh_data_rebuilds_the_databases_a_backup_keeps_as_pages(refreshable, monkeypatch):
    import hashlib

    from core import instance_backup

    _, run, _, live, snapshot = refreshable
    production = snapshot.parent.parent / "production"
    # A backup disk without reflink keeps the databases beside the snapshots.
    monkeypatch.setattr(instance_backup, "_clone", lambda source, destination: False)
    paged = instance_backup.create(
        {"data": production / "data", "media": production / "media"}, snapshot.parent
    ).snapshot
    assert not (paged / "data" / "users.db").exists()

    result = run("refresh-data", "--from", str(paged))

    assert result.returncode == 0, result.stderr
    entry = next(e for e in json.loads((paged / "manifest.json").read_text())["files"]
                 if e["path"] == "users.db")
    users_db = live / "data" / "users.db"
    assert hashlib.sha256(users_db.read_bytes()).hexdigest() == entry["sha256"]
    assert os.access(users_db, os.W_OK)


def test_refresh_data_dry_run_changes_nothing(refreshable):
    _, run, calls, live, snapshot = refreshable

    result = run("refresh-data", "--from", str(snapshot), "--dry-run")

    assert result.returncode == 0, result.stderr
    assert (live / "data" / "accounts.txt").read_text() == "staging accounts"
    assert sorted(path.name for path in live.iterdir()) == ["data", "media"]
    assert not [c for c in calls() if " stop " in f" {c} " or " up " in f" {c} "]


def test_refresh_data_refuses_a_damaged_backup(refreshable):
    _, run, calls, live, snapshot = refreshable
    damaged = snapshot / "media" / "new.jpg"
    damaged.chmod(0o644)
    damaged.write_text("bit rot")

    result = run("refresh-data", "--from", str(snapshot))

    assert result.returncode != 0
    assert "failed verification" in result.stderr
    assert (live / "data" / "accounts.txt").read_text() == "staging accounts"
    assert sorted(path.name for path in live.iterdir()) == ["data", "media"]


def test_refresh_data_needs_a_backup_folder(refreshable):
    _, run, _, live, _ = refreshable
    for args in ((), ("--from", str(live / "data"))):
        result = run("refresh-data", *args)
        assert result.returncode != 0
        assert (live / "data" / "accounts.txt").read_text() == "staging accounts"


def test_refresh_data_checks_it_can_write_next_to_the_data_before_reading_the_backup(refreshable):
    _, run, calls, live, snapshot = refreshable
    live.chmod(0o555)
    try:
        result = run("refresh-data", "--from", str(snapshot))
    finally:
        live.chmod(0o755)

    assert result.returncode != 0
    assert "cannot create folders" in result.stderr
    assert "checking" not in result.stdout  # failed before the long verification
    assert sorted(path.name for path in live.iterdir()) == ["data", "media"]


def builds(calls: list[str]) -> list[str]:
    return [c for c in calls if c.endswith(" build iris")]


def test_a_code_only_update_restarts_without_building(staging):
    checkout, fake, run, calls = staging
    assert run("update").returncode == 0
    assert len(builds(calls())) == 1

    # PR 8 only changes code that the staging overlay mounts.
    result = run("update", "--pr", "8")

    assert result.returncode == 0, result.stderr
    assert "no image build" in result.stdout
    assert len(builds(calls())) == 1
    assert calls()[-1] == "compose -p iris-staging up -d --no-build iris"
    files, commit = (fake / "compose-env.txt").read_text().splitlines()[-1].split("\t")
    assert files.split(":")[-1] == "docker-compose.staging-code.yml"
    assert commit == git(checkout, "rev-parse", "--short", "HEAD")
    assert_nothing_destructive(calls())


def test_a_dependency_change_builds_the_image(staging):
    checkout, _, run, calls = staging
    assert run("update").returncode == 0
    origin = Path(git(checkout, "remote", "get-url", "origin"))
    seed = origin.parent / "seed"
    (seed / "Dockerfile").write_text("FROM scratch\nRUN true\n")
    git(seed, "commit", "-q", "-am", "deps")
    git(seed, "push", "-q", str(origin), "main")

    result = run("update")

    assert result.returncode == 0, result.stderr
    assert len(builds(calls())) == 2


def test_a_new_top_level_entry_builds_the_image(staging):
    _, _, run, calls = staging
    assert run("update").returncode == 0

    # PR 7 adds feature.txt at the root: not mounted, so the image must carry it.
    result = run("update", "--pr", "7")

    assert result.returncode == 0, result.stderr
    assert len(builds(calls())) == 2


def test_rebuild_builds_even_when_dependencies_are_unchanged(staging):
    _, _, run, calls = staging
    assert run("update").returncode == 0

    result = run("update", "--rebuild")

    assert result.returncode == 0, result.stderr
    assert len(builds(calls())) == 2


def test_a_checkout_without_the_code_overlay_always_builds(staging):
    checkout, fake, run, calls = staging
    origin = Path(git(checkout, "remote", "get-url", "origin"))
    seed = origin.parent / "seed"
    git(seed, "rm", "-q", "docker-compose.staging-code.yml")
    git(seed, "commit", "-q", "-m", "old layout")
    git(seed, "push", "-q", str(origin), "main")

    assert run("update").returncode == 0
    assert run("update").returncode == 0

    assert len(builds(calls())) == 2
    files = (fake / "compose-env.txt").read_text().splitlines()[-1].split("\t")[0]
    assert "staging-code" not in files


def test_compose_settings_survive_sudo(staging):
    checkout, fake, run, calls = staging
    (fake / "needs-sudo").write_text("")

    assert run("update", IRIS_STAGING_DOCKER="").returncode == 0
    result = run("update", "--pr", "8", IRIS_STAGING_DOCKER="")

    assert result.returncode == 0, result.stderr
    assert len(builds(calls())) == 1, "the image key was lost on the way through sudo"
    files, commit = (fake / "compose-env.txt").read_text().splitlines()[-1].split("\t")
    assert files.endswith("docker-compose.staging-code.yml")
    assert commit == git(checkout, "rev-parse", "--short", "HEAD")
