# UI matrix and state-machine validation

Iris includes an automated validation system that checks both the **Web client**
and the **Android app** across multiple screens, resolutions/viewports, font
scales, themes, and state-machine transitions, and generates a single
interactive HTML report with screenshots.

## Quick start

From the repository root:

```bash
# Default: Web (Playwright) + Android JVM (Robolectric + Compose) + HTML report
python scripts/ui_validate.py

# Full viewport/resolution matrix (adds extra phone, wide desktop, and light theme specs)
python scripts/ui_validate.py --full

# Run individual layers
python scripts/ui_validate.py --web
python scripts/ui_validate.py --android-jvm
python scripts/ui_validate.py --android-emulator
```

The unified report is written to `.iris-ui-report/index.html` (ignored by Git).
Open it in any browser to filter by platform, screen, viewport, status, or
inspect state-machine transition traces and layout invariants side by side.

## Layers

### 1. Web UI matrix and state machine (`tests/test_web_ui_matrix.py`)
- Boots an isolated temporary Iris server with synthetic media (`alice`, no personal data).
- Checks key screens (`login`, `home`, `gallery`, `search`, `viewer_modal`, `collections`, `spaces`, `persons`, `trash`, `settings_*`) across viewports:
  - `mobile_compact` (`360x640`), `tablet_portrait` (`768x1024`), `desktop_hd` (`1280x800`)
  - Plus `mobile_modern` (`390x844`) and `desktop_wide` (`1920x1080`) with `--full`
- Enforces automated invariants per screen: zero uncaught JS errors, zero HTTP 5xx, no horizontal page overflow, visible controls inside viewport, and no overlapping toolbar buttons.
- Validates the Web navigation and modal state machine (`unauthenticated -> login -> tabs -> viewer modal -> Escape -> search -> clear -> history.back`).

### 2. Android JVM Compose matrix and state machines (`android/app/src/test/java/com/iris/app/ui/validation/`)
- Runs without an emulator via Robolectric + Compose UI Test (`./scripts/test.sh ui-matrix-jvm`).
- Exercises production Compose surfaces across `compact_phone` (`320x568dp`), `large_font_phone` (`360x780dp`, `1.5x` font scale), `landscape_phone` (`800x360dp`), `tablet_portrait` (`840x1180dp`), plus `standard_phone` and light theme with `--full`.
- Verifies root bounds, no clipped clickable controls, no overlapping sibling controls, and mutually exclusive state markers (loading / empty / error / populated).
- Validates core Android state machines (`UiStateMachineTest`):
  - Search modes, capability degradation, visual search, query cancellation, and account-switch isolation
  - Gallery selection involution and backup status precedence
  - Navigation route argument encoding round-trips
  - Backup progress bar bounds and resting states

### 3. Android emulator resolution matrix (`./scripts/test.sh ui-matrix-emulator`)
- Runs `InterfaceSmokeTest` in the isolated `com.iris.app.lab` package against a synthetic `MockWebServer` across multiple real display configurations (`720x1280`, `1080x2400`, `1600x2560`, and `1.5x` font scale in `--full`).
- Refuses physical devices (selects `emulator-*` only) and always restores `wm size`, `wm density`, and `font_scale` on exit.
