#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project_dir="$(cd -- "$script_dir/.." && pwd)"
cd "$project_dir"

usage() {
    echo "Usage: $0 {fast|build|device|device-smoke|device-gallery|compose-smoke|maestro-smoke|ui-matrix-jvm|ui-matrix-emulator|benchmark-sync}" >&2
    echo "  fast    Run deterministic JVM tests (no Android device required)." >&2
    echo "  build   Compile the debug APK after the fast tests." >&2
    echo "  device  Run instrumentation tests on an emulator; never use a personal phone." >&2
    echo "  device-smoke  Run UI smoke tests in the isolated .lab app on an emulator." >&2
    echo "  device-gallery  Scroll the gallery of a large synthetic library on an emulator; screenshots in build/screens." >&2
    echo "  compose-smoke Run isolated Compose semantics tests on an emulator." >&2
    echo "  maestro-smoke Run Compose semantics tests and checked-in Maestro flows." >&2
    echo "  ui-matrix-jvm Run Robolectric Compose layout matrix and UI state-machine tests." >&2
    echo "  ui-matrix-emulator Run .lab UI smoke suite across multiple emulator resolutions/densities." >&2
    echo "  benchmark-sync  Run the live-server photo/video benchmark on one emulator only." >&2
}

check_instrument_output() {
    local log_file="$1"
    local clean
    clean="$(tr -d '\r' < "$log_file")"

    if printf '%s\n' "$clean" | grep -Eq '^(FAILURES!!!|INSTRUMENTATION_FAILED:|INSTRUMENTATION_RESULT: shortMsg=|Error: )'; then
        return 1
    fi
    if printf '%s\n' "$clean" | grep -Eq '^Tests run: [0-9]+,[[:space:]]*Failures: [1-9][0-9]*'; then
        return 1
    fi
    if printf '%s\n' "$clean" | grep -Eq '^INSTRUMENTATION_STATUS_CODE: -(1|2)$'; then
        return 1
    fi
    if printf '%s\n' "$clean" | grep -Eq '^INSTRUMENTATION_CODE: 0$'; then
        return 1
    fi
    if ! printf '%s\n' "$clean" | grep -Eq '^OK \([1-9][0-9]* tests?\)$'; then
        return 1
    fi
    return 0
}

run_instrument() {
    local log_file status=0
    log_file="$(mktemp)"
    if ! "$adb_command" -s "$emulator_serial" shell am instrument -w -r "$@" | tee "$log_file"; then
        status=1
    elif ! check_instrument_output "$log_file"; then
        status=1
    fi
    rm -f "$log_file"
    return "$status"
}

case "${1:-fast}" in
    fast)
        ./gradlew testDebugUnitTest
        ;;
    build)
        ./gradlew testDebugUnitTest assembleDebug
        ;;
    device)
        if ! command -v adb >/dev/null 2>&1; then
            echo "adb is required for emulator tests." >&2
            exit 1
        fi
        adb_command="$(command -v adb)"
        emulator_serial="$($adb_command devices | awk '$1 ~ /^emulator-/ && $2 == "device" { print $1; exit }')"
        if [ -z "$emulator_serial" ]; then
            echo "Start an Android emulator first. This command intentionally refuses to run on a personal phone." >&2
            exit 1
        fi
        ./gradlew assembleLab assembleLabAndroidTest
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/lab/app-lab.apk
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/androidTest/lab/app-lab-androidTest.apk
        run_instrument \
            -e class com.iris.app.AuthenticatedMediaTransportTest,com.iris.app.MediaDownloaderTest,com.iris.app.InterfaceSmokeTest,com.iris.app.GalleryJumpTest,com.iris.app.GalleryRailTest,com.iris.app.AccountScopedUploadQueueTest,com.iris.app.AccountScopedSyncSettingsTest,com.iris.app.CloudSyncStatusRepositoryTest,com.iris.app.SyncRunHistoryTest \
            com.iris.app.lab.test/androidx.test.runner.AndroidJUnitRunner
        ;;
    device-smoke)
        if ! command -v adb >/dev/null 2>&1; then
            echo "adb is required for emulator tests." >&2
            exit 1
        fi
        adb_command="$(command -v adb)"
        emulator_serial="$("$adb_command" devices | awk '$1 ~ /^emulator-/ && $2 == "device" { print $1; exit }')"
        if [ -z "$emulator_serial" ]; then
            echo "Start an Android emulator first. This command refuses to run on a personal phone." >&2
            exit 1
        fi
        ./gradlew assembleLab assembleLabAndroidTest
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/lab/app-lab.apk
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/androidTest/lab/app-lab-androidTest.apk
        run_instrument \
            -e class com.iris.app.InterfaceSmokeTest \
            com.iris.app.lab.test/androidx.test.runner.AndroidJUnitRunner
        ;;
    device-gallery)
        if ! command -v adb >/dev/null 2>&1; then
            echo "adb is required for emulator tests." >&2
            exit 1
        fi
        adb_command="$(command -v adb)"
        emulator_serial="$("$adb_command" devices | awk '$1 ~ /^emulator-/ && $2 == "device" { print $1; exit }')"
        if [ -z "$emulator_serial" ]; then
            echo "Start an Android emulator first. This command refuses to run on a personal phone." >&2
            exit 1
        fi
        ./gradlew assembleLab assembleLabAndroidTest
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/lab/app-lab.apk
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/androidTest/lab/app-lab-androidTest.apk
        gallery_status=0
        run_instrument \
            -e class com.iris.app.GalleryRailTest,com.iris.app.GalleryJumpTest \
            com.iris.app.lab.test/androidx.test.runner.AndroidJUnitRunner || gallery_status=$?
        mkdir -p build
        "$adb_command" -s "$emulator_serial" pull /sdcard/Android/data/com.iris.app.lab/files/screens build/ || true
        exit "$gallery_status"
        ;;
    compose-smoke)
        if ! command -v adb >/dev/null 2>&1; then
            echo "adb is required for emulator tests." >&2
            exit 1
        fi
        adb_command="$(command -v adb)"
        emulator_serial="$("$adb_command" devices | awk '$1 ~ /^emulator-/ && $2 == "device" { print $1; exit }')"
        if [ -z "$emulator_serial" ]; then
            echo "Start an Android emulator first. This command refuses to run on a personal phone." >&2
            exit 1
        fi
        ./gradlew assembleLab assembleLabAndroidTest
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/lab/app-lab.apk
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/androidTest/lab/app-lab-androidTest.apk
        run_instrument \
            -e class com.iris.app.ui.screens.sync.DeviceMediaSourcePickerTest \
            com.iris.app.lab.test/androidx.test.runner.AndroidJUnitRunner
        ;;
    maestro-smoke)
        if ! command -v adb >/dev/null 2>&1; then
            echo "adb is required for emulator tests." >&2
            exit 1
        fi
        maestro_bin="$project_dir/../.tools/maestro/bin/maestro"
        if [[ ! -x "$maestro_bin" ]]; then
            echo "Maestro is not installed for this checkout. See docs/android-testing-workflow.md." >&2
            exit 1
        fi
        adb_command="$(command -v adb)"
        emulator_serial="$("$adb_command" devices | awk '$1 ~ /^emulator-/ && $2 == "device" { print $1; exit }')"
        if [[ -z "$emulator_serial" ]]; then
            echo "Start an Android emulator first. This command refuses to run on a personal phone." >&2
            exit 1
        fi
        ./scripts/test.sh compose-smoke
        mkdir -p "$project_dir/../.tools/maestro-home/.maestro"
        sdk_dir="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
        if [[ -z "$sdk_dir" && -f local.properties ]]; then
            sdk_dir="$(sed -n 's/^sdk\.dir=//p' local.properties | head -n 1)"
        fi
        if [[ -n "$sdk_dir" ]]; then
            export ANDROID_HOME="$sdk_dir" ANDROID_SDK_ROOT="$sdk_dir"
        fi
        export MAESTRO_CLI_NO_ANALYTICS=true
        export MAESTRO_CLI_ANALYSIS_NOTIFICATION_DISABLED=true
        export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }-Duser.home=$project_dir/../.tools/maestro-home"
        "$maestro_bin" test --device "$emulator_serial" \
            "$project_dir/maestro/flows"
        ;;
    ui-matrix-jvm)
        report_dir="${IRIS_UI_REPORT_DIR:-$project_dir/../.iris-ui-report}"
        extra_args=("-Diris.uiReportDir=$report_dir")
        if [ "${IRIS_UI_MATRIX_FULL:-0}" = "1" ]; then
            extra_args+=("-Diris.uiMatrixFull=true")
        fi
        ./gradlew testDebugUnitTest --tests "com.iris.app.ui.validation.*" "${extra_args[@]}"
        ;;
    ui-matrix-emulator)
        if ! command -v adb >/dev/null 2>&1; then
            echo "adb is required for emulator tests." >&2
            exit 1
        fi
        adb_command="$(command -v adb)"
        emulator_serial="$("$adb_command" devices | awk '$1 ~ /^emulator-/ && $2 == "device" { print $1; exit }')"
        if [ -z "$emulator_serial" ]; then
            echo "Start an Android emulator first. This command intentionally refuses to run on a personal phone." >&2
            exit 1
        fi
        report_dir="${IRIS_UI_REPORT_DIR:-$project_dir/../.iris-ui-report}"
        mkdir -p "$report_dir/screenshots/android-emulator" "$report_dir/manifests"
        ./gradlew assembleLab assembleLabAndroidTest
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/lab/app-lab.apk
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/androidTest/lab/app-lab-androidTest.apk

        restore_emulator_display() {
            "$adb_command" -s "$emulator_serial" shell wm size reset >/dev/null 2>&1 || true
            "$adb_command" -s "$emulator_serial" shell wm density reset >/dev/null 2>&1 || true
            "$adb_command" -s "$emulator_serial" shell settings put system font_scale 1.0 >/dev/null 2>&1 || true
        }
        trap restore_emulator_display EXIT

        profiles=(
            "compact_720p:720x1280:320:1.0"
            "phone_1080p:1080x2400:420:1.0"
            "tablet_1600p:1600x2560:320:1.0"
        )
        if [ "${IRIS_UI_MATRIX_FULL:-0}" = "1" ]; then
            profiles+=("large_font_1080p:1080x2400:420:1.5")
        fi

        results_jsonl="$report_dir/manifests/.android-emulator-tmp.jsonl"
        : > "$results_jsonl"
        matrix_status=0
        for entry in "${profiles[@]}"; do
            IFS=':' read -r profile_name wm_size wm_density font_scale <<< "$entry"
            width="${wm_size%x*}"
            height="${wm_size#*x}"
            echo "==> Emulator UI matrix: $profile_name ($wm_size @ ${wm_density}dpi, fontScale=$font_scale)"
            "$adb_command" -s "$emulator_serial" shell wm size "$wm_size"
            "$adb_command" -s "$emulator_serial" shell wm density "$wm_density"
            "$adb_command" -s "$emulator_serial" shell settings put system font_scale "$font_scale"
            sleep 1
            start_ms="$(date +%s%3N)"
            passed="true"
            err_msg=""
            if ! run_instrument \
                -e class com.iris.app.InterfaceSmokeTest \
                com.iris.app.lab.test/androidx.test.runner.AndroidJUnitRunner; then
                passed="false"
                err_msg="InterfaceSmokeTest failed under $profile_name ($wm_size @ ${wm_density}dpi)"
                matrix_status=1
            fi
            end_ms="$(date +%s%3N)"
            duration_ms=$((end_ms - start_ms))
            shot_file="$report_dir/screenshots/android-emulator/interface_smoke__${profile_name}.png"
            shot_rel=""
            if "$adb_command" -s "$emulator_serial" exec-out screencap -p > "$shot_file" 2>/dev/null && [ -s "$shot_file" ]; then
                shot_rel="screenshots/android-emulator/interface_smoke__${profile_name}.png"
            else
                rm -f "$shot_file"
            fi
            python3 - "$results_jsonl" "$profile_name" "$wm_size" "$width" "$height" "$font_scale" "$passed" "$duration_ms" "$shot_rel" "$err_msg" <<'PY'
import json, sys
out, name, size, w, h, fs, passed, dur, shot, err = sys.argv[1:]
ok = passed == "true"
row = {
    "id": f"android-emulator/interface_smoke/full_flow/{name}",
    "platform": "android-emulator",
    "category": "screen",
    "screen": "interface_smoke",
    "state": "full_flow",
    "viewport": f"{name} ({size})",
    "width": int(w),
    "height": int(h),
    "theme": "dark",
    "font_scale": float(fs),
    "passed": ok,
    "duration_ms": int(dur),
    "screenshot": shot or None,
    "invariants": [
        {"name": "interface_smoke_passed", "passed": ok, "detail": "all InterfaceSmokeTest checks passed" if ok else err},
    ],
    "transitions": [],
    "error": err or None,
}
with open(out, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
PY
        done
        python3 - "$report_dir" "$results_jsonl" <<'PY'
import json, sys
from pathlib import Path
report_dir, jsonl = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(Path.cwd().parent))
from scripts.ui_report import write_manifest
checks = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
write_manifest(report_dir, "android-emulator", checks)
jsonl.unlink(missing_ok=True)
PY
        exit "$matrix_status"
        ;;
    benchmark-sync)
        if ! command -v adb >/dev/null 2>&1; then
            echo "adb is required for emulator tests." >&2
            exit 1
        fi
        : "${IRIS_BENCH_USERNAME:?Set IRIS_BENCH_USERNAME to a disposable lab account.}"
        : "${IRIS_BENCH_PASSWORD:?Set IRIS_BENCH_PASSWORD to its password.}"
        adb_command="$(command -v adb)"
        emulator_serial="$("$adb_command" devices | awk '$1 ~ /^emulator-/ && $2 == "device" { print $1; exit }')"
        if [ -z "$emulator_serial" ]; then
            echo "Start an Android emulator first; this benchmark never selects a physical phone." >&2
            exit 1
        fi
        ./gradlew assembleLab assembleLabAndroidTest
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/lab/app-lab.apk
        "$adb_command" -s "$emulator_serial" install -r -t app/build/outputs/apk/androidTest/lab/app-lab-androidTest.apk
        bench_status=0
        run_instrument \
            -e class com.iris.app.AccountScopedUploadQueueTest#isolated_real_server_upload_benchmark_measures_end_to_end_photo_video_payload_path,com.iris.app.BackgroundSyncServiceTest \
            -e irisBenchBaseUrl http://10.0.2.2:8851 \
            -e irisBenchUsername "$IRIS_BENCH_USERNAME" \
            -e irisBenchPassword "$IRIS_BENCH_PASSWORD" \
            com.iris.app.lab.test/androidx.test.runner.AndroidJUnitRunner || bench_status=$?
        # These runs log the lab app into a real server and change its settings
        # and catalog; reset it so the next suite starts from a clean app.
        "$adb_command" -s "$emulator_serial" shell pm clear com.iris.app.lab
        exit "$bench_status"
        ;;
    *)
        usage
        exit 2
        ;;
esac
