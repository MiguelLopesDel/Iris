"""The APK signing key may only reach one small job. These checks fail on any
change that would hand it to more code: see .github/workflows/android-release.yml."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
SIGNING = WORKFLOWS / "android-release.yml"
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


def _workflow(path: Path) -> dict:
    data = yaml.safe_load(path.read_text())
    # YAML reads the bare key `on` as True.
    data["on"] = data.pop(True, data.get("on"))
    return data


def _jobs() -> dict:
    return _workflow(SIGNING)["jobs"]


def test_no_other_workflow_mentions_the_signing_secrets() -> None:
    for path in WORKFLOWS.glob("*.y*ml"):
        if path != SIGNING:
            assert "IRIS_RELEASE_" not in path.read_text(), path.name


def test_only_the_sign_job_gets_secrets() -> None:
    for name, job in _jobs().items():
        text = yaml.safe_dump(job)
        if name == "sign":
            assert job["environment"] == "release"
        else:
            assert "secrets." not in text and "environment" not in job, name


def test_the_sign_job_runs_no_project_code() -> None:
    sign = _jobs()["sign"]
    uses = [step["uses"].split("@")[0] for step in sign["steps"] if "uses" in step]
    assert uses == ["actions/download-artifact"]
    script = yaml.safe_dump(sign)
    assert "gradlew" not in script and "checkout" not in script


def test_it_runs_only_for_tags() -> None:
    assert _workflow(SIGNING)["on"] == {"push": {"tags": ["v*.*.*"]}}


def test_every_action_is_pinned_to_a_commit() -> None:
    for job in _jobs().values():
        for step in job["steps"]:
            if "uses" in step:
                assert PINNED.match(step["uses"]), step["uses"]


def test_no_workflow_runs_fork_code_with_secrets() -> None:
    for path in WORKFLOWS.glob("*.y*ml"):
        assert "pull_request_target" not in _workflow(path)["on"], path.name


def test_passwords_never_go_on_a_command_line() -> None:
    script = "\n".join(step.get("run", "") for step in _jobs()["sign"]["steps"])
    assert "--ks-pass env:" in script and "--key-pass env:" in script
    assert "set -x" not in script and "echo \"$KEY" not in script
