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


def _certificate_filter() -> str:
    """The pipeline the sign job runs on `apksigner verify --print-certs`."""
    run = next(
        step["run"]
        for step in yaml.safe_load((WORKFLOWS / "android-release.yml").read_text())["jobs"]["sign"]["steps"]
        if step.get("name") == "Sign and check the certificate"
    )
    match = re.search(r"--print-certs \"\$apk\" \\\n\s*\| (.+?)\)\"", run)
    assert match, "the certificate check no longer reads apksigner's output"
    return match.group(1)


def test_the_certificate_check_reads_every_apksigner_output_format():
    import subprocess

    digest = "54416ef8064792d91f31b40360e6579e6c94e07591b30d12b8d027fb5a01d39d"
    other = "0" * 64
    outputs = {
        # build-tools 35 and earlier
        "old": f"Signer #1 certificate DN: CN=Iris\nSigner #1 certificate SHA-256 digest: {digest}\n",
        # build-tools 37: the release that failed to publish 0.12.0
        "new": f"V3.0 Signer: certificate DN: CN=Iris\nV3.0 Signer: certificate SHA-256 digest: {digest}\n"
        f"V3.0 Signer: public key SHA-256 digest: {other}\n",
        "two": f"Signer #1 certificate SHA-256 digest: {digest}\nSigner #2 certificate SHA-256 digest: {other}\n",
    }
    pipeline = _certificate_filter()

    def certificate(text: str) -> str:
        return subprocess.run(["bash", "-c", pipeline], input=text, capture_output=True, text=True, check=True).stdout.strip()

    assert certificate(outputs["old"]) == digest
    assert certificate(outputs["new"]) == digest
    assert certificate(outputs["two"]) != digest, "a second certificate must not pass"
