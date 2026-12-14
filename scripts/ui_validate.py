#!/usr/bin/env python3
"""Unified runner for Iris UI matrix, resolution, and state-machine validation.

Runs any combination of:
- Web (Playwright across viewports, screens, and state-machine transitions)
- Android JVM (Robolectric + Compose UI matrix and state-machine tests)
- Android Emulator (real emulator resolution/density matrix on the isolated .lab app)

All suites write manifests and screenshots into one report directory and this
script renders a single interactive ``index.html`` report.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ui_report import build_report, load_manifests, summarize_checks  # noqa: E402


def _python_for_tests() -> str:
    venv_python = ROOT / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return str(venv_python)
    return sys.executable


def _run_step(name: str, cmd: list[str], cwd: Path, env: dict[str, str]) -> int:
    print(f"\n==> [{name}] {' '.join(cmd)}", flush=True)
    completed = subprocess.run(cmd, cwd=cwd, env=env)
    return completed.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Iris UI layout matrix and state-machine validation suites."
    )
    parser.add_argument("--web", action="store_true", help="Run Web Playwright matrix and state machine.")
    parser.add_argument(
        "--android-jvm",
        action="store_true",
        help="Run Android JVM Compose matrix and state machine (Robolectric).",
    )
    parser.add_argument(
        "--android-emulator",
        action="store_true",
        help="Run Android emulator resolution matrix against the isolated .lab app.",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Run the full resolution/screen matrix instead of the fast subset.",
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        default=ROOT / ".iris-ui-report",
        help="Directory for manifests, screenshots, and index.html.",
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="Only rebuild index.html from existing manifests.",
    )
    args = parser.parse_args(argv)

    report_dir = args.report_dir.resolve()
    report_dir.mkdir(parents=True, exist_ok=True)

    if not args.report_only:
        run_web = args.web
        run_android_jvm = args.android_jvm
        run_android_emulator = args.android_emulator
        if not (run_web or run_android_jvm or run_android_emulator):
            run_web = True
            run_android_jvm = True

        env = dict(os.environ)
        env["IRIS_UI_REPORT_DIR"] = str(report_dir)
        if args.full:
            env["IRIS_UI_MATRIX_FULL"] = "1"

        failures: list[str] = []

        if run_web:
            rc = _run_step(
                "web",
                [_python_for_tests(), "-m", "pytest", "tests/test_web_ui_matrix.py", "-v"],
                cwd=ROOT,
                env=env,
            )
            if rc != 0:
                failures.append(f"web (exit {rc})")

        if run_android_jvm:
            gradle_cmd = [
                "./gradlew",
                "testDebugUnitTest",
                "--tests",
                "com.iris.app.ui.validation.*",
                f"-Diris.uiReportDir={report_dir}",
            ]
            if args.full:
                gradle_cmd.append("-Diris.uiMatrixFull=true")
            rc = _run_step("android-jvm", gradle_cmd, cwd=ROOT / "android", env=env)
            if rc != 0:
                failures.append(f"android-jvm (exit {rc})")

        if run_android_emulator:
            rc = _run_step(
                "android-emulator",
                ["./scripts/test.sh", "ui-matrix-emulator"],
                cwd=ROOT / "android",
                env=env,
            )
            if rc != 0:
                failures.append(f"android-emulator (exit {rc})")
    else:
        failures = []

    report_html = build_report(report_dir)
    manifests = load_manifests(report_dir)
    checks = [c for m in manifests for c in m.get("checks", [])]
    summary = summarize_checks(checks)
    print(
        f"\n==> UI Validation Summary: {summary['passed']}/{summary['total']} passed "
        f"({summary['failed']} failed)"
    )
    print(f"==> HTML report: {report_html}")

    if failures:
        print(f"==> Failed suites: {', '.join(failures)}", file=sys.stderr)
        return 1
    if summary["failed"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
