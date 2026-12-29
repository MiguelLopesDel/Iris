"""Static wiring guards for the web UI.

Regression net for the bug class where JS references a DOM element that no longer
exists (``getElementById('x').addEventListener`` on ``null`` throws at module
load and silently kills every listener registered afterwards -- "clicking does
nothing"), and for broken static asset references.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "templates" / "index.html"
APP_JS = ROOT / "static" / "app.js"


def _html_ids() -> set[str]:
    return set(re.findall(r'id="([^"]+)"', INDEX.read_text(encoding="utf-8")))


def test_addeventlistener_targets_exist_in_html() -> None:
    """Every ``getElementById('x').addEventListener`` must have a matching id in
    the HTML -- otherwise the module throws on load and the whole UI breaks."""
    app = APP_JS.read_text(encoding="utf-8")
    targets = re.findall(r"""getElementById\(['"]([^'"]+)['"]\)\.addEventListener""", app)
    ids = _html_ids()

    missing = sorted(t for t in targets if t not in ids)
    assert not missing, f"app.js liga listeners a ids inexistentes no HTML: {missing}"


def test_referenced_static_assets_exist() -> None:
    """Every /static asset referenced in index.html must exist on disk."""
    html = INDEX.read_text(encoding="utf-8")
    refs = re.findall(r'(?:href|src)="(/static/[^"?]+)', html)
    missing = [r for r in refs if not (ROOT / r.lstrip("/")).is_file()]
    assert not missing, f"index.html referencia assets inexistentes: {missing}"


def test_local_scripts_are_cache_busted() -> None:
    """Local JS/CSS includes carry a ?v= query so the browser fetches new
    versions (a stale cache served an old app.js and broke the UI)."""
    html = INDEX.read_text(encoding="utf-8")
    refs = re.findall(r'(?:href|src)="(/static/[^"]+\.(?:js|css)[^"]*)"', html)
    unversioned = [r for r in refs if "?v=" not in r]
    assert not unversioned, f"assets locais sem cache-busting ?v=: {unversioned}"


def test_every_module_binds_listeners_to_existing_ids() -> None:
    """Same guard as above, for every module loaded at startup: a missing id in
    spaces.js or system.js breaks its whole tab just as surely."""
    ids = _html_ids()
    missing: dict[str, list[str]] = {}
    for module in sorted((ROOT / "static").glob("*.js")):
        source = module.read_text(encoding="utf-8")
        targets = re.findall(
            r"""(?:getElementById|\$)\(['"]([^'"]+)['"]\)\.addEventListener""", source
        )
        absent = sorted({target for target in targets if target not in ids})
        if absent:
            missing[module.name] = absent
    assert not missing, f"listeners ligados a ids inexistentes no HTML: {missing}"


def test_module_imports_agree_on_cache_versions() -> None:
    """A module imported as ./x.js?v=1 in one place and ?v=2 in another is two
    modules to the browser: one of them is stale, with its own copy of state."""
    versions: dict[str, set[str]] = {}
    for module in (ROOT / "static").glob("*.js"):
        for name, version in re.findall(
            r"""from\s+['"]\./([\w-]+\.js)\?v=(\d+)['"]""", module.read_text(encoding="utf-8")
        ):
            versions.setdefault(name, set()).add(version)
    disagreeing = {name: sorted(found) for name, found in versions.items() if len(found) > 1}
    assert not disagreeing, f"módulos importados com versões diferentes: {disagreeing}"


def test_shared_spaces_only_show_up_with_accounts() -> None:
    """Spaces exist between accounts; a single-user install must not offer them."""
    html = INDEX.read_text(encoding="utf-8")
    entries = re.findall(r"<[^>]*data-(?:primary|go)-tab=\"spaces\"[^>]*>", html)
    assert len(entries) >= 2  # desktop tab, Organizar card (phones reach it through "Mais")
    for entry in entries:
        assert "data-requires-accounts" in entry and " hidden" in entry, entry
    assert re.search(r'id="btn-space-selected"[^>]*data-requires-accounts[^>]*hidden', html)


PAGES = sorted([*(ROOT / "templates").glob("*.html"), *(ROOT / "static").glob("*.html")])


def test_every_page_asks_for_the_same_version_of_a_file() -> None:
    """The sign-in and setup pages kept old versions after the app's page moved on:
    a browser holding the old copy went on using it there."""
    versions: dict[str, set[str]] = {}
    for page in PAGES:
        for name, version in re.findall(r'(?:href|src)="/static/([^"?]+)\?v=(\d+)"', page.read_text(encoding="utf-8")):
            versions.setdefault(name, set()).add(version)
    disagreeing = {name: sorted(found) for name, found in versions.items() if len(found) > 1}
    assert versions and not disagreeing, f"files asked for in different versions: {disagreeing}"


# Requests outside static/api.js, which handles an expired session and a refusal
# in one place. These have a reason; a new one belongs in api.js.
_OWN_REQUESTS = {
    "ai_preview.js": 1,  # a page of its own, without the app's modules
    "app.js": 2,  # who is signed in (nobody is an answer), and signing out
    "desktop_folders.js": 2,  # its own wrapper, and the installer's download
    "login.js": 1,  # before there is a session
    "pairing.js": 1,  # its own wrapper
    "settings_ai.js": 1,  # /healthz, which needs no session
    "setup.js": 2,  # before there is an account
    "web_upload.js": 1,  # its own wrapper, with retries
}


def test_requests_go_through_the_api_module() -> None:
    found = {}
    for module in sorted((ROOT / "static").glob("*.js")):
        count = len(re.findall(r"(?<![\w.])fetch\(", module.read_text(encoding="utf-8")))
        if count and module.name != "api.js":
            found[module.name] = count
    assert found == _OWN_REQUESTS


def test_the_modules_parse() -> None:
    node = shutil.which("node")
    if node is None:
        assert not os.environ.get("IRIS_REQUIRE_BROWSER_TESTS"), "CI must have Node"
        pytest.skip("Node is not installed")
    broken = {}
    for module in sorted((ROOT / "static").rglob("*.js")):
        check = subprocess.run(
            [node, "--input-type=module", "--check"], input=module.read_text(encoding="utf-8"),
            capture_output=True, text=True, check=False,
        )
        if check.returncode:
            broken[module.name] = check.stderr[-400:]
    assert not broken, broken
