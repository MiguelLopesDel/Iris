"""Web UI matrix, responsive layout invariants, and state-machine validation.

Runs against an isolated temporary Iris server with synthetic data (never touching
real libraries). Captures layout invariant checks and screenshots into
``IRIS_UI_REPORT_DIR`` when set so ``scripts/ui_report.py`` can build a unified
HTML report alongside Android results.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from scripts.ui_report import write_manifest

REQUIRED = os.environ.get("IRIS_REQUIRE_BROWSER_TESTS") == "1"
if REQUIRED:
    from playwright import sync_api
else:
    sync_api = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_PASSWORD = "synthetic-ui-matrix-password"


@dataclass(frozen=True)
class ViewportSpec:
    name: str
    width: int
    height: int
    device_scale_factor: int = 1
    full_only: bool = False

    @property
    def label(self) -> str:
        return f"{self.name} ({self.width}x{self.height})"


VIEWPORTS: tuple[ViewportSpec, ...] = (
    ViewportSpec("mobile_compact", 360, 640, device_scale_factor=2),
    ViewportSpec("mobile_modern", 390, 844, device_scale_factor=2, full_only=True),
    ViewportSpec("tablet_portrait", 768, 1024, device_scale_factor=2),
    ViewportSpec("desktop_hd", 1280, 800, device_scale_factor=1),
    ViewportSpec("desktop_wide", 1920, 1080, device_scale_factor=1, full_only=True),
)


def active_viewports() -> list[ViewportSpec]:
    full = os.environ.get("IRIS_UI_MATRIX_FULL") == "1"
    return [vp for vp in VIEWPORTS if full or not vp.full_only]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _report_dir() -> Path | None:
    raw = os.environ.get("IRIS_UI_REPORT_DIR", "").strip()
    return Path(raw).resolve() if raw else None


@pytest.fixture(scope="module")
def ui_checks_collector():
    checks: list[dict[str, Any]] = []
    yield checks
    report_dir = _report_dir()
    if report_dir is not None and checks:
        write_manifest(report_dir, "web", checks)


@pytest.fixture(scope="module")
def synthetic_server(tmp_path_factory: pytest.TempPathFactory):
    tmp_path = tmp_path_factory.mktemp("iris-web-ui-matrix")
    env = dict(
        os.environ,
        PYTHONPATH=str(ROOT),
        IRIS_SERVER_MODE="private",
        IRIS_SESSION_HTTPS_ONLY="false",
        IRIS_LOAD_MODEL="0",
        IRIS_THUMBNAIL_WARMUP="0",
        IRIS_BACKEND_PRELOAD="0",
    )
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sqlite3\n"
                "from pathlib import Path\n"
                "from PIL import Image\n"
                "from core.accounts.auth import hash_password\n"
                "from core.catalog.indexer_db import init_db\n"
                "from core.accounts.users_db import create_user\n"
                f"alice = create_user(Path('data/users.db'), Path('data'), username='alice', is_admin=True,"
                f" password_hash=hash_password({SYNTHETIC_PASSWORD!r}))\n"
                "init_db(alice.db_path).close()\n"
                "alice.media_root.mkdir(parents=True, exist_ok=True)\n"
                "labels = ['alpha beach sunset', 'beta mountain road', 'gamma city rain', 'delta forest trail']\n"
                "with sqlite3.connect(alice.db_path) as conn:\n"
                "    for i in range(16):\n"
                "        name = f'IMG_{i:04}.jpg'\n"
                "        color = ((i * 29) % 255, (i * 53 + 60) % 255, (i * 89 + 90) % 255)\n"
                "        Image.new('RGB', (320, 240), color).save(alice.media_root / name)\n"
                "        note = labels[i % len(labels)]\n"
                "        conn.execute(\n"
                "            'INSERT INTO media (arquivo, caminho, file_mtime, texto_extraido, descricao_ia) '\n"
                "            'VALUES (?, ?, ?, ?, ?)',\n"
                "            (name, str(alice.media_root / name), 1_700_000_000.0 + i * 86400, note, f'Visual: {note}'),\n"
                "        )\n"
            ),
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=60,
    )
    port = _free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "server:app",
            "--app-dir",
            str(ROOT),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(200):
            try:
                urllib.request.urlopen(base_url + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("synthetic Iris server did not become ready")
        yield base_url
    finally:
        process.terminate()
        process.wait(timeout=20)


_LAYOUT_AUDIT_JS = """
() => {
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const scrollWidth = document.documentElement.scrollWidth;
  const horizontalOverflow = scrollWidth - vw;

  function isVisible(el) {
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0.5 && rect.height > 0.5;
  }

  function insideHorizontalScroller(el) {
    let cur = el.parentElement;
    while (cur && cur !== document.body) {
      const style = window.getComputedStyle(cur);
      if ((style.overflowX === 'auto' || style.overflowX === 'scroll') && cur.scrollWidth > cur.clientWidth + 2) {
        return true;
      }
      cur = cur.parentElement;
    }
    return false;
  }

  function isOffCanvasClosed(el, rect) {
    if (rect.right > 0) return false;
    let cur = el;
    while (cur && cur !== document.body) {
      if (cur.getAttribute && cur.getAttribute('aria-hidden') === 'true') return true;
      const style = window.getComputedStyle(cur);
      if (style.transform && style.transform !== 'none') return true;
      cur = cur.parentElement;
    }
    return false;
  }

  function labelFor(el) {
    const id = el.id ? '#' + el.id : '';
    const txt = (el.getAttribute('aria-label') || el.innerText || el.getAttribute('placeholder') || '').trim().slice(0, 32);
    return `${el.tagName.toLowerCase()}${id}${txt ? `[${txt}]` : ''}`;
  }

  const controls = [...document.querySelectorAll('button, a, input, select, [role="tab"], [role="button"]')];
  let visibleControls = 0;
  const clipped = [];
  for (const el of controls) {
    if (!isVisible(el)) continue;
    const rect = el.getBoundingClientRect();
    // Skip elements entirely scrolled above/below viewport, off-canvas closed drawers, or horizontal scrollers.
    if (rect.bottom < 0 || rect.top > vh) continue;
    if (isOffCanvasClosed(el, rect)) continue;
    visibleControls += 1;
    if (insideHorizontalScroller(el)) continue;
    if (rect.left < -2 || rect.right > vw + 2) {
      clipped.push(`${labelFor(el)} (left=${Math.round(rect.left)}, right=${Math.round(rect.right)}, vw=${vw})`);
    }
  }

  const overlaps = [];
  const barContainers = [...document.querySelectorAll('nav, header, .topbar, .search-modes-options, .settings-nav')];
  for (const bar of barContainers) {
    if (!isVisible(bar)) continue;
    const items = [...bar.querySelectorAll(':scope > button, :scope > a, :scope > .btn')].filter(isVisible);
    for (let i = 0; i < items.length; i++) {
      const a = items[i].getBoundingClientRect();
      for (let j = i + 1; j < items.length; j++) {
        const b = items[j].getBoundingClientRect();
        const ox = Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left));
        const oy = Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
        if (ox * oy > 25) {
          overlaps.push(`${labelFor(items[i])} <-> ${labelFor(items[j])} (${Math.round(ox)}x${Math.round(oy)}px)`);
        }
      }
    }
  }

  return {
    vw,
    vh,
    scrollWidth,
    horizontalOverflow,
    visibleControls,
    clipped,
    overlaps,
  };
}
"""


def _launch_browser(playwright):
    try:
        return playwright.chromium.launch()
    except Exception as exc:
        if REQUIRED:
            raise
        pytest.skip(f"Chromium unavailable: {exc}")


def _capture_and_audit(
    *,
    page,
    screen: str,
    state: str,
    viewport: ViewportSpec,
    expected_selector: str,
    page_errors: list[str],
    server_5xx: list[str],
    checks: list[dict[str, Any]],
    started: float,
) -> dict[str, Any]:
    sync_api.expect(page.locator(expected_selector).first).to_be_visible(timeout=10_000)
    audit = page.evaluate(_LAYOUT_AUDIT_JS)

    invariants = [
        {
            "name": "no_page_errors",
            "passed": len(page_errors) == 0,
            "detail": "0 uncaught JS errors" if not page_errors else "; ".join(page_errors[:3]),
        },
        {
            "name": "no_http_5xx",
            "passed": len(server_5xx) == 0,
            "detail": "0 HTTP 5xx responses" if not server_5xx else "; ".join(server_5xx[:3]),
        },
        {
            "name": "no_horizontal_overflow",
            "passed": audit["horizontalOverflow"] <= 2,
            "detail": f"scrollWidth={audit['scrollWidth']}px, innerWidth={audit['vw']}px",
        },
        {
            "name": "controls_within_viewport",
            "passed": len(audit["clipped"]) == 0,
            "detail": (
                f"{audit['visibleControls']} visible controls inside viewport"
                if not audit["clipped"]
                else f"clipped: {', '.join(audit['clipped'][:4])}"
            ),
        },
        {
            "name": "no_overlapping_bar_controls",
            "passed": len(audit["overlaps"]) == 0,
            "detail": "no overlapping toolbar controls" if not audit["overlaps"] else "; ".join(audit["overlaps"][:3]),
        },
    ]

    screenshot_rel: str | None = None
    report_dir = _report_dir()
    if report_dir is not None:
        shots_dir = report_dir / "screenshots" / "web"
        shots_dir.mkdir(parents=True, exist_ok=True)
        safe_name = f"{screen}__{state}__{viewport.name}.png".replace("/", "_")
        shot_path = shots_dir / safe_name
        page.screenshot(path=str(shot_path), full_page=False)
        screenshot_rel = f"screenshots/web/{safe_name}"

    passed = all(item["passed"] for item in invariants)
    failures = [f"{item['name']}: {item['detail']}" for item in invariants if not item["passed"]]
    entry = {
        "id": f"web/{screen}/{state}/{viewport.name}",
        "platform": "web",
        "category": "screen",
        "screen": screen,
        "state": state,
        "viewport": viewport.label,
        "width": viewport.width,
        "height": viewport.height,
        "theme": "dark",
        "font_scale": 1.0,
        "passed": passed,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "screenshot": screenshot_rel,
        "invariants": invariants,
        "transitions": [],
        "error": "\n".join(failures) if failures else None,
    }
    checks.append(entry)
    return entry


def _login(page, base_url: str) -> None:
    page.goto(base_url + "/login", wait_until="networkidle")
    page.fill("input[name=username]", "alice")
    page.fill("input[name=password]", SYNTHETIC_PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_url(base_url + "/", timeout=10_000)


@pytest.mark.parametrize("viewport", active_viewports(), ids=lambda vp: vp.name)
def test_web_screens_layout_matrix(synthetic_server: str, ui_checks_collector, viewport: ViewportSpec) -> None:
    """Validate key Iris web screens across viewports for overflow, clipping, overlaps, and errors."""
    with sync_api.sync_playwright() as playwright:
        browser = _launch_browser(playwright)
        context = browser.new_context(
            viewport={"width": viewport.width, "height": viewport.height},
            device_scale_factor=viewport.device_scale_factor,
            locale="pt-BR",
        )
        page = context.new_page()
        page_errors: list[str] = []
        server_5xx: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("response", lambda resp: server_5xx.append(f"{resp.status} {resp.url}") if resp.status >= 500 else None)

        results: list[dict[str, Any]] = []
        try:
            # 1. Login screen (initial + invalid password error state)
            t0 = time.monotonic()
            page.goto(synthetic_server + "/login", wait_until="networkidle")
            results.append(
                _capture_and_audit(
                    page=page,
                    screen="login",
                    state="idle",
                    viewport=viewport,
                    expected_selector="form button[type=submit]",
                    page_errors=page_errors,
                    server_5xx=server_5xx,
                    checks=ui_checks_collector,
                    started=t0,
                )
            )

            t0 = time.monotonic()
            page.fill("input[name=username]", "alice")
            page.fill("input[name=password]", "wrong-password")
            page.click("button[type=submit]")
            page.wait_for_load_state("networkidle")
            results.append(
                _capture_and_audit(
                    page=page,
                    screen="login",
                    state="error_invalid_credentials",
                    viewport=viewport,
                    expected_selector="form button[type=submit]",
                    page_errors=page_errors,
                    server_5xx=server_5xx,
                    checks=ui_checks_collector,
                    started=t0,
                )
            )

            # Sign in cleanly for authenticated screens
            _login(page, synthetic_server)

            # 2. Home
            t0 = time.monotonic()
            page.evaluate("window.location.hash = 'home'")
            results.append(
                _capture_and_audit(
                    page=page,
                    screen="home",
                    state="populated",
                    viewport=viewport,
                    expected_selector="#tab-home.active",
                    page_errors=page_errors,
                    server_5xx=server_5xx,
                    checks=ui_checks_collector,
                    started=t0,
                )
            )

            # 3. Gallery (populated + search results + empty search + viewer modal)
            t0 = time.monotonic()
            page.evaluate("window.location.hash = 'gallery'")
            sync_api.expect(page.locator("#gallery-grid .media-card").first).to_be_visible(timeout=10_000)
            results.append(
                _capture_and_audit(
                    page=page,
                    screen="gallery",
                    state="populated",
                    viewport=viewport,
                    expected_selector="#gallery-grid .media-card",
                    page_errors=page_errors,
                    server_5xx=server_5xx,
                    checks=ui_checks_collector,
                    started=t0,
                )
            )

            t0 = time.monotonic()
            page.evaluate("window.location.hash = 'search'")
            sync_api.expect(page.locator("#gallery-search")).to_be_visible(timeout=10_000)
            with page.expect_response(lambda r: "/api/search/words" in r.url and r.status == 200, timeout=10_000):
                page.fill("#gallery-search", "alpha")
            sync_api.expect(page.locator("#gallery-grid .media-card").first).to_be_visible(timeout=10_000)
            results.append(
                _capture_and_audit(
                    page=page,
                    screen="search",
                    state="quick_results",
                    viewport=viewport,
                    expected_selector="#gallery-grid .media-card",
                    page_errors=page_errors,
                    server_5xx=server_5xx,
                    checks=ui_checks_collector,
                    started=t0,
                )
            )

            t0 = time.monotonic()
            with page.expect_response(lambda r: "/api/search/words" in r.url and r.status == 200, timeout=10_000):
                page.fill("#gallery-search", "xyznonexistentterm999")
            sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(0, timeout=10_000)
            results.append(
                _capture_and_audit(
                    page=page,
                    screen="search",
                    state="empty_results",
                    viewport=viewport,
                    expected_selector="#tab-gallery.active",
                    page_errors=page_errors,
                    server_5xx=server_5xx,
                    checks=ui_checks_collector,
                    started=t0,
                )
            )

            # Clear search to restore populated gallery, then open the detail viewer modal
            page.locator("#gallery-clear-search").click()
            page.evaluate("window.location.hash = 'gallery'")
            sync_api.expect(page.locator("#gallery-grid .media-card").first).to_be_visible(timeout=10_000)
            t0 = time.monotonic()
            page.locator("#gallery-grid .media-card img").first.click()
            results.append(
                _capture_and_audit(
                    page=page,
                    screen="viewer_modal",
                    state="open",
                    viewport=viewport,
                    expected_selector="#detail-modal:not([hidden])",
                    page_errors=page_errors,
                    server_5xx=server_5xx,
                    checks=ui_checks_collector,
                    started=t0,
                )
            )
            page.keyboard.press("Escape")
            sync_api.expect(page.locator("#detail-modal")).to_be_hidden(timeout=5_000)

            # 4. Secondary tabs: Collections, Spaces, Persons, Trash, System
            for tab_name in ("collections", "spaces", "persons", "trash"):
                t0 = time.monotonic()
                page.evaluate(f"window.location.hash = '{tab_name}'")
                page.wait_for_timeout(250)
                results.append(
                    _capture_and_audit(
                        page=page,
                        screen=tab_name,
                        state="default",
                        viewport=viewport,
                        expected_selector=f"#tab-{tab_name}.active",
                        page_errors=page_errors,
                        server_5xx=server_5xx,
                        checks=ui_checks_collector,
                        started=t0,
                    )
                )

            # 5. Settings subpages
            page.evaluate("window.location.hash = 'system'")
            sync_api.expect(page.locator("#tab-system.active")).to_be_visible(timeout=10_000)
            for subpage in ("general", "ai", "server"):
                t0 = time.monotonic()
                page.locator(f'.settings-nav [data-page="{subpage}"]').click()
                page.wait_for_timeout(200)
                results.append(
                    _capture_and_audit(
                        page=page,
                        screen=f"settings_{subpage}",
                        state="default",
                        viewport=viewport,
                        expected_selector="#tab-system.active",
                        page_errors=page_errors,
                        server_5xx=server_5xx,
                        checks=ui_checks_collector,
                        started=t0,
                    )
                )
        finally:
            context.close()
            browser.close()

    failed = [item for item in results if not item["passed"]]
    assert not failed, "\n".join(f"{item['id']}:\n  {item['error']}" for item in failed)


def test_web_ui_state_machine(synthetic_server: str, ui_checks_collector) -> None:
    """Model-based verification of Web UI navigation, modal, and search state transitions."""
    started = time.monotonic()
    transitions: list[str] = []
    invariants: list[dict[str, Any]] = []
    page_errors: list[str] = []
    server_5xx: list[str] = []

    with sync_api.sync_playwright() as playwright:
        browser = _launch_browser(playwright)
        context = browser.new_context(viewport={"width": 1280, "height": 800}, locale="pt-BR")
        page = context.new_page()
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("response", lambda resp: server_5xx.append(f"{resp.status} {resp.url}") if resp.status >= 500 else None)

        def assert_single_active_tab(expected_tab: str, step: str) -> None:
            active_ids = page.evaluate(
                "() => [...document.querySelectorAll('.tab-pane.active')].map((el) => el.id)"
            )
            ok = active_ids == [f"tab-{expected_tab}"]
            invariants.append({
                "name": f"step:{step}",
                "passed": ok,
                "detail": f"active_panes={active_ids}, hash={page.evaluate('() => window.location.hash')}",
            })
            assert ok, f"At {step}: expected ['#tab-{expected_tab}'], got {active_ids}"

        try:
            # S0: Unauthenticated guard — opening '/' redirects to '/login'
            page.goto(synthetic_server + "/", wait_until="networkidle")
            transitions.append("unauthenticated: GET / -> redirect /login")
            invariants.append({
                "name": "auth_guard_redirects_to_login",
                "passed": "/login" in page.url,
                "detail": f"url={page.url}",
            })
            assert "/login" in page.url

            # S1: Invalid credentials stay in Unauthenticated state
            page.fill("input[name=username]", "alice")
            page.fill("input[name=password]", "invalid-pass")
            page.click("button[type=submit]")
            page.wait_for_load_state("networkidle")
            transitions.append("unauthenticated: bad credentials -> stays /login")
            invariants.append({
                "name": "invalid_login_stays_unauthenticated",
                "passed": "/login" in page.url,
                "detail": f"url={page.url}",
            })
            assert "/login" in page.url

            # S2: Valid login transitions to Authenticated(gallery)
            _login(page, synthetic_server)
            transitions.append("unauthenticated -> authenticated(gallery)")
            sync_api.expect(page.locator("#tab-gallery.active")).to_be_visible(timeout=10_000)
            assert_single_active_tab("gallery", "after_login")

            # S3: Deterministic tab traversal graph
            for tab in ("home", "collections", "spaces", "persons", "trash", "system", "gallery"):
                page.evaluate(f"window.location.hash = '{tab}'")
                sync_api.expect(page.locator(f"#tab-{tab}.active")).to_be_visible(timeout=10_000)
                transitions.append(f"navigate -> tab:{tab}")
                assert_single_active_tab(tab, f"goto_{tab}")

            # S4: Gallery -> ViewerOpen -> Escape -> Gallery
            sync_api.expect(page.locator("#gallery-grid .media-card img").first).to_be_visible(timeout=10_000)
            page.locator("#gallery-grid .media-card img").first.click()
            sync_api.expect(page.locator("#detail-modal")).to_be_visible(timeout=5_000)
            transitions.append("gallery -> viewer_modal(open)")
            invariants.append({
                "name": "viewer_opens_cleanly",
                "passed": page.locator("#detail-modal").is_visible(),
                "detail": "detail-modal visible after thumbnail click",
            })

            page.keyboard.press("Escape")
            sync_api.expect(page.locator("#detail-modal")).to_be_hidden(timeout=5_000)
            transitions.append("viewer_modal(open) --Escape--> gallery")
            invariants.append({
                "name": "escape_closes_viewer",
                "passed": not page.locator("#detail-modal").is_visible(),
                "detail": "detail-modal hidden after Escape",
            })

            # S5: Gallery -> SearchActive -> results narrowed -> Clear restores gallery
            page.evaluate("window.location.hash = 'search'")
            sync_api.expect(page.locator("#gallery-search")).to_be_visible(timeout=10_000)
            with page.expect_response(lambda r: "/api/search/words" in r.url and r.status == 200, timeout=10_000):
                page.fill("#gallery-search", "alpha")
            sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(4, timeout=10_000)
            match_count = page.locator("#gallery-grid .media-card").count()
            transitions.append(f"gallery -> search('alpha') [{match_count} matches]")
            invariants.append({
                "name": "search_narrows_gallery",
                "passed": match_count == 4,
                "detail": f"matched {match_count}/16 items for 'alpha'",
            })
            assert match_count == 4

            page.locator("#gallery-clear-search").click()
            sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(16, timeout=10_000)
            transitions.append("search('alpha') --clear--> gallery [16 items]")
            invariants.append({
                "name": "clear_search_restores_gallery",
                "passed": page.locator("#gallery-grid .media-card").count() == 16,
                "detail": "restored all 16 gallery items after clearing search",
            })

            # S6: Browser history back restores previous tab without duplicating active panes
            page.go_back()
            page.wait_for_timeout(300)
            transitions.append("history.back -> tab:gallery")
            assert_single_active_tab("gallery", "history_back")

            # S7: Runtime error invariants across the entire transition trace
            invariants.append({
                "name": "zero_runtime_errors",
                "passed": not page_errors and not server_5xx,
                "detail": f"page_errors={len(page_errors)}, server_5xx={len(server_5xx)}",
            })
            assert not page_errors, f"Page errors: {page_errors}"
            assert not server_5xx, f"Server 5xx errors: {server_5xx}"
        finally:
            context.close()
            browser.close()

    passed = all(i["passed"] for i in invariants)
    ui_checks_collector.append({
        "id": "web/state_machine/navigation_and_modals",
        "platform": "web",
        "category": "state_machine",
        "screen": "navigation",
        "state": "state_machine_trace",
        "viewport": "desktop_hd (1280x800)",
        "width": 1280,
        "height": 800,
        "theme": "dark",
        "font_scale": 1.0,
        "passed": passed,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "screenshot": None,
        "invariants": invariants,
        "transitions": transitions,
        "error": None if passed else "State machine invariant failed",
    })
