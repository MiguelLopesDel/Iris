"""Tests for android/scripts/test.sh instrumentation exit-code handling."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "android" / "scripts" / "test.sh"


def _make_harness(tmp_path: Path, instrument_output: str, adb_exit: int = 0) -> tuple[Path, Path, dict[str, str]]:
    project = tmp_path / "android"
    scripts_dir = project / "scripts"
    scripts_dir.mkdir(parents=True)
    script_copy = scripts_dir / "test.sh"
    shutil.copy2(SCRIPT, script_copy)

    gradlew = project / "gradlew"
    gradlew.write_text("#!/usr/bin/env bash\nexit 0\n")
    gradlew.chmod(gradlew.stat().st_mode | stat.S_IXUSR)

    output_file = tmp_path / "instrument.out"
    output_file.write_bytes(instrument_output.encode("utf-8"))
    adb_log = tmp_path / "adb.log"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    adb = bin_dir / "adb"
    adb.write_text(
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> {str(adb_log)!r}
if [[ "$1" == "devices" ]]; then
    printf 'List of devices attached\\nemulator-5554\\tdevice\\n'
    exit 0
fi
if [[ "$*" == *"shell am instrument"* ]]; then
    cat {str(output_file)!r}
    exit {adb_exit}
fi
exit 0
"""
    )
    adb.chmod(adb.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    return script_copy, adb_log, env


@pytest.mark.parametrize("mode", ["device", "device-smoke", "compose-smoke"])
@pytest.mark.parametrize(
    "transcript",
    [
        "INSTRUMENTATION_STATUS_CODE: 1\r\nINSTRUMENTATION_STATUS_CODE: 0\r\nOK (1 test)\r\nINSTRUMENTATION_CODE: -1\r\n",
        "INSTRUMENTATION_STATUS_CODE: 0\nTime: 1.2\nOK (12 tests)\nINSTRUMENTATION_CODE: -1\n",
        "INSTRUMENTATION_STATUS_CODE: -3\nOK (2 tests)\nINSTRUMENTATION_CODE: -1\n",
    ],
)
def test_passing_instrumentation_exits_zero(tmp_path: Path, mode: str, transcript: str):
    script, _log, env = _make_harness(tmp_path, transcript)
    result = subprocess.run([str(script), mode], env=env, capture_output=True, text=True)
    assert result.returncode == 0
    assert "OK (" in result.stdout


@pytest.mark.parametrize("mode", ["device", "device-smoke", "compose-smoke"])
@pytest.mark.parametrize(
    "transcript",
    [
        "INSTRUMENTATION_STATUS_CODE: -2\r\nFAILURES!!!\r\nTests run: 3,  Failures: 1\r\nINSTRUMENTATION_CODE: -1\r\n",
        "INSTRUMENTATION_RESULT: shortMsg=Process crashed.\r\nINSTRUMENTATION_CODE: 0\r\n",
        "INSTRUMENTATION_FAILED: com.iris.app.lab.test/androidx.test.runner.AndroidJUnitRunner\n",
        "Error: Instrumentation run failed due to 'java.lang.RuntimeException'\n",
        "Time: 0.001\n\nOK (0 tests)\n\nINSTRUMENTATION_CODE: -1\n",
        "",
        "INSTRUMENTATION_STATUS_CODE: -1\nOK (1 test)\nINSTRUMENTATION_CODE: -1\n",
    ],
)
def test_failing_or_incomplete_instrumentation_exits_nonzero(
    tmp_path: Path, mode: str, transcript: str
):
    script, _log, env = _make_harness(tmp_path, transcript)
    result = subprocess.run([str(script), mode], env=env, capture_output=True, text=True)
    assert result.returncode != 0


def test_benchmark_sync_clears_app_and_preserves_failure_exit_code(tmp_path: Path):
    script, adb_log, env = _make_harness(
        tmp_path,
        "FAILURES!!!\nTests run: 2,  Failures: 1\nINSTRUMENTATION_CODE: -1\n",
    )
    env["IRIS_BENCH_USERNAME"] = "alice"
    env["IRIS_BENCH_PASSWORD"] = "test-pass"

    result = subprocess.run([str(script), "benchmark-sync"], env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "shell pm clear com.iris.app.lab" in adb_log.read_text()
