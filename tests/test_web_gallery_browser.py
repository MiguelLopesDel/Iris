"""The web gallery, in a real browser against a real server.

Skipped where Playwright and its Chromium are not installed, except when
IRIS_REQUIRE_BROWSER_TESTS=1 (as in CI), where a missing browser is a failure.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

REQUIRED = os.environ.get("IRIS_REQUIRE_BROWSER_TESTS") == "1"
if REQUIRED:
    from playwright import sync_api
else:
    sync_api = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "synthetic password 1"
ITEMS = 30  # fewer than one batch
BATCH = 120  # gallery.js BATCH_SIZE


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def server(tmp_path: Path, request):
    # Indirect parameters: {"items": n, "spacing": seconds between photos}.
    options = getattr(request, "param", {})
    items = options.get("items", ITEMS)
    spacing = options.get("spacing", 1)
    computer = options.get("computer", "")
    embeddings = bool(options.get("embeddings", False))
    env = dict(
        os.environ, PYTHONPATH=str(ROOT), IRIS_SERVER_MODE="private",
        IRIS_SESSION_HTTPS_ONLY="false", IRIS_LOAD_MODEL="0", IRIS_THUMBNAIL_WARMUP="0", IRIS_BACKEND_PRELOAD="0",
    )
    subprocess.run(
        [sys.executable, "-c", (
            "import sqlite3\n"
            "from pathlib import Path\n"
            "from PIL import Image\n"
            "from core.accounts.auth import hash_password\n"
            "from core.catalog.indexer_db import init_db\n"
            "from core.accounts.users_db import create_user\n"
            f"ana = create_user(Path('data/users.db'), Path('data'), username='ana', is_admin=True,"
            f" password_hash=hash_password({PASSWORD!r}))\n"
            "init_db(ana.db_path).close()\n"
            "from core.accounts.users_db import create_device\n"
            "for name in ('Celular antigo', 'Tablet antigo'):\n"
            "    device = create_device(Path('data/users.db'), ana.id, name, 'android', name)\n"
            "    with sqlite3.connect('data/users.db') as conn:\n"
            "        conn.execute(\"UPDATE devices SET last_seen_at = '2020-01-01T00:00:00+00:00' WHERE id = ?\", (device.id,))\n"
            f"if {computer!r}: create_device(Path('data/users.db'), ana.id, {computer!r}, 'desktop', {computer!r})\n"
            "ana.media_root.mkdir(parents=True, exist_ok=True)\n"
            "with sqlite3.connect(ana.db_path) as conn:\n"
            f"    for i in range({items}):\n"
            "        name = f'IMG_{i:04}.jpg'\n"
            "        Image.new('RGB', (8, 8), (i * 8 % 256, 80, 160)).save(ana.media_root / name)\n"
            "        cur = conn.execute('INSERT INTO media (arquivo, caminho, file_mtime)'\n"
            "                     ' VALUES (?, ?, ?)',"
            f" (name, str(ana.media_root / name), 1.7e9 + i * {spacing}))\n"
            f"        if {embeddings!r}:\n"
            "            import numpy as np\n"
            "            vec = np.zeros(16, dtype=np.float32); vec[0] = 1.0; vec[1] = 0.01 * i\n"
            "            conn.execute('INSERT INTO media_vectors (media_id, embedding) VALUES (?, ?)', (cur.lastrowid, vec.tobytes()))\n"
        )],
        cwd=tmp_path, env=env, check=True, timeout=60,
    )
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server:app", "--app-dir", str(ROOT),
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(200):
            try:
                urllib.request.urlopen(base + "/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("server did not start")
        yield base, tmp_path / "data" / "users" / "1" / "media"
    finally:
        process.terminate()
        process.wait(timeout=20)


def _signed_in_gallery(playwright, base: str):
    try:
        browser = playwright.chromium.launch()
    except Exception as exc:  # browser binaries missing
        if REQUIRED:
            raise
        pytest.skip(f"Chromium unavailable: {exc}")
    page = browser.new_page(viewport={"width": 1280, "height": 900}, locale="pt-BR")
    page.goto(base + "/login")
    page.fill("input[name=username]", "ana")
    page.fill("input[name=password]", PASSWORD)
    page.click("button[type=submit]")
    page.wait_for_url(base + "/")
    page.evaluate("window.location.hash = 'gallery'")
    return browser, page


def test_the_viewer_renames_and_moves_a_photo_to_the_trash(server) -> None:
    base, media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        tiles = page.locator("#gallery-grid .media-card")
        sync_api.expect(tiles).to_have_count(ITEMS)
        tiles.first.locator("img").click()

        aside = page.locator("#detail-aside")
        # Headed by when the photo was taken, as in the app; the file name is secondary.
        sync_api.expect(aside.locator(".detail-title")).to_contain_text(" · ")
        sync_api.expect(aside.locator(".detail-meta")).to_contain_text("IMG_0029.jpg")
        sync_api.expect(aside.get_by_role("link", name="Baixar")).to_have_attribute("download", "IMG_0029.jpg")

        aside.get_by_role("button", name="Renomear").click()
        page.locator(".app-modal input").fill("praia")
        page.locator(".app-modal").get_by_role("button", name="Renomear").click()
        sync_api.expect(aside.locator(".detail-meta")).to_contain_text("praia.jpg")
        assert (media / "praia.jpg").is_file() and not (media / "IMG_0029.jpg").exists()

        aside.get_by_role("button", name="Mover para a lixeira").click()
        page.locator(".app-modal").get_by_role("button", name="Mover para a lixeira").click()
        # The viewer moves on to the next photo, and the gallery behind it lost one.
        sync_api.expect(aside.locator(".detail-meta")).to_contain_text("IMG_0028.jpg")
        page.keyboard.press("Escape")
        sync_api.expect(page.locator("#gallery-page-info")).to_contain_text(f"{ITEMS - 1} itens")
        browser.close()


def test_after_the_trash_the_viewer_still_shows_and_acts_on_each_photo(server) -> None:
    base, media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        tiles = page.locator("#gallery-grid .media-card")
        sync_api.expect(tiles).to_have_count(ITEMS)
        tiles.nth(2).locator("img").click()
        aside = page.locator("#detail-aside")
        sync_api.expect(aside.locator(".detail-meta")).to_contain_text("IMG_0027.jpg")

        aside.get_by_role("button", name="Mover para a lixeira").click()
        page.locator(".app-modal").get_by_role("button", name="Mover para a lixeira").click()
        sync_api.expect(aside.locator(".detail-meta")).to_contain_text("IMG_0026.jpg")
        # Photos after the one that left moved up a place in the catalogue; the
        # viewer must still show IMG_0028 here, not its neighbour.
        page.keyboard.press("ArrowLeft")
        sync_api.expect(aside.locator(".detail-meta")).to_contain_text("IMG_0028.jpg")
        aside.get_by_role("button", name="Renomear").click()
        page.locator(".app-modal input").fill("praia")
        page.locator(".app-modal").get_by_role("button", name="Renomear").click()
        sync_api.expect(aside.locator(".detail-meta")).to_contain_text("praia.jpg")
        assert (media / "praia.jpg").is_file()
        assert (media / "IMG_0029.jpg").is_file() and not (media / "IMG_0028.jpg").exists()
        browser.close()


@pytest.mark.parametrize("server", [{"items": BATCH + 10, "spacing": 86_400}], indirect=True)
def test_the_gallery_scrolls_through_the_library_with_days_side_by_side(server) -> None:
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        tiles = page.locator("#gallery-grid .media-card")
        sync_api.expect(page.locator("#gallery-page-info")).to_have_text(f"{BATCH + 10} itens")
        sync_api.expect(tiles).to_have_count(BATCH)

        # One photo a day: days share a line instead of each taking a row.
        groups = page.locator("#gallery-grid .day-group")
        first, second = groups.nth(0).bounding_box(), groups.nth(1).bounding_box()
        assert abs(first["y"] - second["y"]) < 2 and second["x"] > first["x"]

        # Scrolling to the end brings the next batch, without a pager.
        page.locator("#gallery-sentinel").scroll_into_view_if_needed()
        sync_api.expect(tiles).to_have_count(BATCH + 10)
        sync_api.expect(page.locator("#gallery-sentinel")).to_contain_text("começo da biblioteca")
        # The viewer walks everything loaded, not one page of it.
        tiles.last.locator("img").click()
        sync_api.expect(page.locator("#detail-aside .detail-meta")).to_contain_text("IMG_0000.jpg")
        page.keyboard.press("Escape")

        # Adding photos starts from the gallery: a window offers the ways in,
        # and sending files now leads to Importar.
        page.get_by_role("button", name="+ Adicionar fotos").click()
        page.get_by_role("button", name="Enviar fotos agora").click()
        sync_api.expect(page.locator("#import-section")).to_be_in_viewport()
        browser.close()


def test_old_devices_are_folded_and_can_all_be_disconnected(server) -> None:
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.evaluate("window.location.hash = 'devices-panel'")
        devices = page.locator("#devices-list")
        # This browser stays in view; the two unused for years are folded together.
        sync_api.expect(devices).to_contain_text("este navegador")
        stale = devices.locator(".device-stale")
        sync_api.expect(stale.locator("summary")).to_have_text("2 aparelhos sem uso há mais de 30 dias")
        sync_api.expect(stale.get_by_text("Celular antigo")).to_be_hidden()

        stale.locator("summary").click()
        stale.get_by_role("button", name="Desconectar todos esses").click()
        page.locator(".app-modal").get_by_role("button", name="Desconectar todos").click()
        sync_api.expect(stale).to_have_count(0)
        sync_api.expect(devices).to_contain_text("este navegador")
        browser.close()


def test_an_open_gallery_follows_library_changes_without_a_reload(server) -> None:
    """Media a phone syncs (or another tab removes) shows up in the open page."""
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        first = page.locator("#gallery-grid .media-card").first
        sync_api.expect(first).to_have_attribute("title", "IMG_0029.jpg")
        page.evaluate("window.__irisNoReload = true")

        # Outside the page, with the same session: as another tab would.
        response = page.request.post(base + "/api/trash", multipart={"db_ids": "30"})
        assert response.status == 200

        sync_api.expect(first).to_have_attribute("title", "IMG_0028.jpg", timeout=20_000)
        # Same document: the change arrived without navigating.
        assert page.evaluate("window.__irisNoReload") is True
        browser.close()


def test_a_heart_in_the_viewer_puts_the_photo_under_favourites(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        tiles = page.locator("#gallery-grid .media-card")
        sync_api.expect(tiles).to_have_count(ITEMS)
        tiles.first.locator("img").click()

        heart = page.locator("#detail-aside [data-detail-action=favorite]")
        sync_api.expect(heart).to_have_attribute("aria-pressed", "false")
        heart.click()
        sync_api.expect(heart).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("Escape")

        # Favourites are a smart album, chosen in the Filters panel as in the app.
        page.locator("#gallery-filterbar").get_by_role("button", name="Filtros").click()
        page.locator(".app-modal").get_by_role("button", name="Favoritos").click()
        page.locator(".app-modal").get_by_role("button", name="Ver resultados").click()
        sync_api.expect(tiles).to_have_count(1)
        sync_api.expect(tiles.first).to_have_attribute("title", "IMG_0029.jpg")
        browser.close()


def test_the_home_page_shows_this_day_in_earlier_years(server) -> None:
    """The seeded photos were taken on 14 November 2023 (UTC)."""
    import datetime as dt

    base, _media = server
    with sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Exception as exc:  # browser binaries missing
            if REQUIRED:
                raise
            pytest.skip(f"Chromium unavailable: {exc}")
        page = browser.new_page(viewport={"width": 1280, "height": 900}, locale="pt-BR")
        taken = dt.datetime.fromtimestamp(1.7e9 + 29)
        page.clock.set_fixed_time(taken.replace(year=taken.year + 2, hour=12))
        page.goto(base + "/login")
        page.fill("input[name=username]", "ana")
        page.fill("input[name=password]", PASSWORD)
        page.click("button[type=submit]")
        page.wait_for_url(base + "/")
        page.evaluate("window.location.hash = 'home'")

        section = page.locator("#home-memories-section")
        sync_api.expect(section).to_be_visible()
        sync_api.expect(section.locator(".home-memory-year span")).to_have_text(f"Há 2 anos · {taken.year}")
        section.locator(".home-recent-card").first.click()
        sync_api.expect(page.locator("#detail-aside .detail-meta")).to_contain_text("IMG_00")
        page.keyboard.press("Escape")

        # The whole day opens as a grid, not one photo at a time.
        see_all = section.locator("[data-memory-all]")
        that_day = page.request.get(
            f"{base}/api/records?date_from={taken.date()}&date_to={taken.date()}").json()["total"]
        sync_api.expect(see_all).to_have_text(f"Ver todas ({that_day})")
        see_all.click()
        sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(that_day)
        sync_api.expect(page.locator("[data-clear-filter=period]")).to_be_visible()
        browser.close()


def test_a_tag_in_the_viewer_opens_the_photos_that_share_it(server) -> None:
    base, media = server
    with sqlite3.connect(next(media.parent.glob("*.db"))) as conn:
        conn.execute("UPDATE media SET tags = 'dog, park' WHERE arquivo IN ('IMG_0029.jpg', 'IMG_0003.jpg')")
        conn.execute("UPDATE media SET tags = 'park' WHERE arquivo = 'IMG_0004.jpg'")
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        tiles = page.locator("#gallery-grid .media-card")
        sync_api.expect(tiles).to_have_count(ITEMS)
        tiles.first.locator("img").click()
        page.locator("#detail-aside [data-subject=dog]").click()

        sync_api.expect(page.locator("#detail-aside")).to_be_hidden()
        sync_api.expect(tiles).to_have_count(2)
        page.locator("[data-clear-filter=subject]").click()
        sync_api.expect(tiles).to_have_count(ITEMS)
        browser.close()


def test_albums_show_their_cover_and_open_as_a_grid_of_photos(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        created = page.request.post(base + "/api/collections", multipart={"name": "Praia"})
        album = created.json()["collection_id"]
        page.request.post(f"{base}/api/collections/{album}/members", multipart={"db_ids": "3,4,5"})

        page.evaluate("window.location.hash = 'collections'")
        card = page.locator(".album-card", has_text="Praia")
        sync_api.expect(card.locator(".album-cover img")).to_be_visible()
        sync_api.expect(card.locator(".album-count")).to_have_text("3 itens")

        card.click()
        sync_api.expect(page.locator(".album-head h2")).to_have_text("Praia")
        photos = page.locator(".album-photos .media-card")
        sync_api.expect(photos).to_have_count(3)
        photos.first.locator("img").click()
        sync_api.expect(page.locator("#detail-aside .detail-meta")).to_contain_text("IMG_")
        page.keyboard.press("Escape")

        page.get_by_role("button", name="← Álbuns").click()
        sync_api.expect(card).to_be_visible()
        browser.close()


def test_a_photo_leads_to_its_albums_and_can_be_their_cover(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        ids = {}
        for name in ("Álbum Um", "Álbum Dois"):
            ids[name] = page.request.post(base + "/api/collections", multipart={"name": name}).json()["collection_id"]
        page.request.post(f"{base}/api/collections/{ids['Álbum Um']}/members", multipart={"db_ids": "29,30"})
        page.reload()
        page.locator("#gallery-grid .media-card img").first.click()

        albums = page.locator("#detail-cols")
        albums.get_by_text("+ Adicionar a um álbum").click()
        albums.get_by_role("button", name="+ Álbum Dois").click()
        leave = albums.get_by_role("button", name="Tirar do álbum Álbum Dois")
        sync_api.expect(leave).to_be_visible()
        leave.click()
        sync_api.expect(leave).to_have_count(0)

        # The name opens the album; it doesn't take the photo out of it.
        albums.get_by_role("button", name="Abrir Álbum Um").click()
        sync_api.expect(page.locator(".album-head h2")).to_have_text("Álbum Um")
        photos = page.locator(".album-photos .media-card")
        sync_api.expect(photos).to_have_count(2)

        for position in (0, 1):
            choose = photos.nth(position).locator("[data-album-cover]")
            chosen = int(choose.get_attribute("data-album-cover"))
            with page.expect_response("**/cover"):
                photos.nth(position).hover()
                choose.click()
            listed = page.request.get(base + "/api/collections").json()["collections"]
            album = next(c for c in listed if c["id"] == ids["Álbum Um"])
            members = page.request.get(f"{base}/api/collections/{ids['Álbum Um']}/members").json()["records"]
            photo = next(r for r in members if r["db_id"] == chosen)
            assert album["cover_url"] == photo["thumbnail_url"]
        browser.close()


def test_documents_are_browsed_by_kind_and_cannot_be_edited_as_albums(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        photos = page.request.get(base + "/api/records?per_page=12").json()["records"]
        page.route("**/api/documents?*", lambda route: route.fulfill(json={
            "total": 3, "kinds": [{"key": "receipt", "title": "Comprovantes", "count": 3, "cover": photos[0]}]}))

        def of_kind(route):
            second = "page=2" in route.request.url
            route.fulfill(json={"page": 2 if second else 1, "per_page": 500, "total": 3, "total_pages": 2,
                                "records": photos[2:3] if second else photos[:2]})

        page.route("**/api/documents/receipt?*", of_kind)
        page.evaluate("window.location.hash = 'collections'")
        kind = page.locator("#document-kinds .album-card", has_text="Comprovantes")
        kind.click()
        sync_api.expect(page.locator(".album-photos .media-card")).to_have_count(3)
        sync_api.expect(page.locator("[data-album-rename], [data-album-remove], [data-album-cover]")).to_have_count(0)
        page.get_by_role("button", name="← Álbuns").click()
        sync_api.expect(kind).to_be_visible()
        browser.close()


def test_a_taken_album_name_is_explained_where_it_was_typed(server) -> None:
    base, _media = server
    taken = "Já existe um álbum chamado “Praia”."
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        for name in ("Praia", "Campo"):
            page.request.post(base + "/api/collections", multipart={"name": name})
        toasts = page.locator("#toast-container .toast")

        # A new album for the selection.
        page.locator("#gallery-grid .media-checkbox").first.check()
        page.locator("#btn-collection-selected").click()
        sync_api.expect(page.locator("#collection-modal-list .collection-choice")).to_have_count(2)
        page.fill("#collection-modal-name", "Praia")
        page.locator("#collection-modal-create-form button").click()
        sync_api.expect(page.locator("#collection-modal-status")).to_have_text(taken)
        page.locator("#collection-modal-close").click()
        sync_api.expect(toasts).to_have_count(0)

        # "Novo álbum" on the albums page.
        page.evaluate("window.location.hash = 'collections'")
        page.locator("#btn-new-collection").click()
        page.locator(".app-modal input").fill("Praia")
        page.locator(".app-modal input").press("Enter")
        sync_api.expect(toasts).to_have_text([taken])
        sync_api.expect(toasts).to_have_count(0)

        # Renaming an open album.
        page.locator(".album-card", has_text="Campo").click()
        page.locator("[data-album-rename]").click()
        page.locator(".app-modal input").fill("Praia")
        page.locator(".app-modal input").press("Enter")
        sync_api.expect(toasts).to_have_text([taken])
        sync_api.expect(page.locator(".album-head h2")).to_have_text("Campo")
        browser.close()


def test_deleting_an_album_and_failed_suggestions_surface_errors(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        created = page.request.post(base + "/api/collections", multipart={"name": "Apagar"})
        album = created.json()["collection_id"]

        page.evaluate("window.location.hash = 'collections'")
        page.locator(".album-card", has_text="Apagar").click()
        sync_api.expect(page.locator(".album-head h2")).to_have_text("Apagar")

        # Remove the album behind the UI so the delete click hits 404.
        assert page.request.post(f"{base}/api/collections/{album}/delete").status == 200
        page.locator("[data-album-delete]").click()
        page.locator(".app-modal .btn-danger, .app-modal button.btn-primary").first.click()
        toasts = page.locator("#toast-container .toast")
        sync_api.expect(toasts).to_have_count(1)
        sync_api.expect(toasts.first).to_contain_text("não encontrado")

        # Suggestion modal: a failing creation keeps its error visible and does not reload.
        page.route(
            "**/api/collections/from-suggestion",
            lambda route: route.fulfill(
                status=409,
                content_type="application/json",
                body='{"detail":"Já existe um álbum chamado \\"Viagem\\""}',
            ),
        )
        page.evaluate(
            "() => import('/static/system.js?v=97').then((m) => m.showSuggestionModal("
            "[{ dimension: 'date', name: 'Viagem', count: 2, db_ids: [1, 2] }]))"
        )
        modal = page.locator(".suggest-modal")
        sync_api.expect(modal).to_be_visible()
        modal.locator('[data-act="create"]').click()
        sync_api.expect(modal.locator(".suggest-status")).to_contain_text("Viagem")
        page.wait_for_timeout(900)
        # Modal must still be open with the failure message (no 0.7s auto-reload).
        sync_api.expect(modal).to_be_visible()
        sync_api.expect(modal.locator(".suggest-status")).to_contain_text("Viagem")
        sync_api.expect(modal.locator('[data-act="create"]')).to_be_enabled()
        browser.close()


def test_shift_click_selects_a_range_and_escape_lets_go(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        tiles = page.locator("#gallery-grid .media-card")
        sync_api.expect(tiles).to_have_count(ITEMS)

        tiles.nth(0).locator(".media-checkbox").check()
        # While choosing, a click on a photo selects instead of opening it.
        tiles.nth(4).locator("img").click(modifiers=["Shift"])
        sync_api.expect(page.locator("#floating-count")).to_have_text("5 selecionado(s)")
        sync_api.expect(page.locator("#detail-modal")).to_be_hidden()
        tiles.nth(9).locator("img").click()
        sync_api.expect(page.locator("#floating-count")).to_have_text("6 selecionado(s)")

        page.keyboard.press("Escape")
        sync_api.expect(page.locator("#gallery-grid .media-checkbox:checked")).to_have_count(0)
        # With nothing chosen, a click opens the photo again.
        tiles.nth(1).locator("img").click()
        sync_api.expect(page.locator("#detail-modal")).to_be_visible()
        browser.close()


def test_viewer_shortcuts_favourite_and_fold_the_information(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.locator("#gallery-grid .media-card img").first.click()
        aside = page.locator("#detail-aside")
        heart = aside.locator("[data-detail-action=favorite]")
        sync_api.expect(heart).to_have_attribute("aria-pressed", "false")

        page.keyboard.press("f")
        sync_api.expect(heart).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("i")
        sync_api.expect(aside).to_be_hidden()
        page.keyboard.press("i")
        sync_api.expect(aside).to_be_visible()
        browser.close()


def test_files_dropped_on_the_page_are_sent_to_the_library(server) -> None:
    base, media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(ITEMS)
        page.evaluate("""() => {
            const canvas = document.createElement('canvas');
            canvas.width = canvas.height = 4;
            return new Promise((resolve) => canvas.toBlob((blob) => {
                const transfer = new DataTransfer();
                transfer.items.add(new File([blob], 'dropped.png', { type: 'image/png' }));
                document.body.dispatchEvent(new DragEvent('drop', {
                    dataTransfer: transfer, bubbles: true, cancelable: true,
                }));
                resolve();
            }, 'image/png'));
        }""")
        sync_api.expect(page.locator("#import-status")).to_contain_text("Enviados 1", timeout=30_000)
        browser.close()


def test_settings_let_the_admin_choose_where_ai_runs_and_anyone_opt_out(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.evaluate("window.location.hash = 'system'")
        nav = page.locator(".settings-nav")
        sync_api.expect(nav.get_by_role("link", name="IA e busca")).to_be_visible()
        # The stored settings arrive after the page; a choice made before them is overwritten.
        sync_api.expect(page.locator("#instance-storage-report")).not_to_be_empty()

        # Administrator: a card sets the mode, saved as soon as it is chosen.
        nav.get_by_role("link", name="IA e busca").click()
        panel = page.locator("#ai-settings")
        panel.locator('[data-ai-mode="off"]').click()
        sync_api.expect(panel.locator('[data-ai-mode="off"]')).to_have_attribute("aria-pressed", "true")
        sync_api.expect(panel.locator("[data-settings-status]")).to_contain_text("salvas")
        assert page.request.get(base + "/api/admin/ai").json()["mode"] == "off"

        # Anyone: their own photos' analysis, on by default.
        mine = page.locator("#my-ai")
        sync_api.expect(mine.locator("#my-ai-enabled")).to_be_checked()
        mine.get_by_text("Analisar minhas fotos com IA").click()
        sync_api.expect(mine.locator("#my-ai-status")).to_contain_text("desligada")
        assert page.request.get(base + "/api/me/ai").json()["enabled"] is False
        browser.close()


def test_each_account_picks_the_language_its_annotations_are_translated_into(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.evaluate("window.location.hash = 'system'")
        page.locator(".settings-nav").get_by_role("link", name="IA e busca").click()
        select = page.locator("#my-ai-annotation-language")
        # The interface's language until the account picks one.
        sync_api.expect(select).to_have_value("pt")
        sync_api.expect(select.locator("option")).to_contain_text(["Não traduzir (deixar em inglês)", "Espanhol"])

        select.select_option("es")
        sync_api.expect(page.locator("#my-ai-status")).to_contain_text("Idioma das anotações salvo")
        annotations = page.request.get(base + "/api/me/ai").json()["annotations"]
        assert (annotations["language"], annotations["source"]) == ("es", "chosen")
        browser.close()


def _boxes_overlap(a: dict, b: dict) -> bool:
    return not (a["x"] + a["width"] <= b["x"] or b["x"] + b["width"] <= a["x"]
                or a["y"] + a["height"] <= b["y"] or b["y"] + b["height"] <= a["y"])


def test_a_processing_computer_row_shows_its_buttons_side_by_side(server) -> None:
    base, _media = server
    worker = {"id": "w1", "name": "desktop", "account": "ana", "paused": False, "active": True,
              "last_seen_at": "2026-01-01T00:00:00Z", "done": 3, "per_hour": 1, "failed": 0}

    def with_a_worker(route):
        body = route.fetch().json()
        body["workers"] = [worker]
        route.fulfill(json=body)

    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.route("**/api/admin/ai", with_a_worker)
        page.evaluate("window.location.hash = 'ai-settings'")
        row = page.locator("#ai-workers .device-row")
        pause = row.get_by_role("button", name="Pausar")
        forget = row.get_by_role("button", name="Apagar o que processou")
        sync_api.expect(forget).to_be_visible()
        assert not _boxes_overlap(pause.bounding_box(), forget.bounding_box())
        browser.close()


def test_the_gallery_filters_by_kind_and_period_and_clears(server) -> None:
    """The chips and the Filters panel narrow the grid, as the app's do."""
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        tiles = page.locator("#gallery-grid .media-card")
        sync_api.expect(tiles).to_have_count(ITEMS)
        bar = page.locator("#gallery-filterbar")

        # Every synthetic item is a photo: videos only leaves nothing.
        bar.get_by_role("button", name="Vídeos").click()
        sync_api.expect(tiles).to_have_count(0)
        sync_api.expect(page.locator("#gallery-grid .empty-state")).to_be_visible()
        bar.get_by_role("button", name="Tudo").click()
        sync_api.expect(tiles).to_have_count(ITEMS)

        # The photos are from 2023, so "this year" leaves none, and its chip undoes it.
        bar.get_by_role("button", name="Filtros").click()
        panel = page.locator(".app-modal")
        panel.get_by_role("button", name="Este ano").click()
        panel.get_by_role("button", name="Ver resultados").click()
        sync_api.expect(tiles).to_have_count(0)
        sync_api.expect(bar.locator(".filter-count")).to_have_text("1")
        bar.locator("[data-clear-filter=period]").click()
        sync_api.expect(tiles).to_have_count(ITEMS)
        sync_api.expect(bar.locator(".filter-count")).to_have_count(0)
        browser.close()


def test_the_filters_panel_offers_the_users_own_albums(server) -> None:
    """Albums the user made sit beside the smart ones and narrow the grid to their photos."""
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        created = page.request.post(base + "/api/collections", multipart={"name": "Praia"})
        album = created.json()["collection_id"]
        page.request.post(f"{base}/api/collections/{album}/members", multipart={"db_ids": "3,4,5"})
        tiles = page.locator("#gallery-grid .media-card")
        sync_api.expect(tiles).to_have_count(ITEMS)
        bar = page.locator("#gallery-filterbar")

        bar.get_by_role("button", name="Filtros").click()
        panel = page.locator(".app-modal")
        panel.get_by_role("button", name="Praia · 3").click()
        panel.get_by_role("button", name="Ver resultados").click()
        sync_api.expect(tiles).to_have_count(3)
        sync_api.expect(bar.locator("[data-clear-filter=collection]")).to_contain_text("Praia")

        # A smart album replaces it: one album at a time.
        bar.get_by_role("button", name="Filtros").click()
        panel.get_by_role("button", name="Câmera", exact=True).click()
        sync_api.expect(panel.get_by_role("button", name="Praia · 3")).to_have_attribute("aria-pressed", "false")
        panel.get_by_role("button", name="Limpar").click()
        panel.get_by_role("button", name="Ver resultados").click()
        sync_api.expect(tiles).to_have_count(ITEMS)
        sync_api.expect(bar.locator(".filter-count")).to_have_count(0)
        browser.close()


def test_a_smart_album_opens_whole_and_a_search_stays_inside_it(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        for record in page.request.get(f"{base}/api/records?per_page=100").json()["records"]:
            if record["arquivo"] in ("IMG_0003.jpg", "IMG_0014.jpg"):
                page.request.post(
                    f"{base}/api/records/{record['index']}/favorite",
                    multipart={"favorite": "true", "db_id": str(record["db_id"])},
                )
        tiles = page.locator("#gallery-grid .media-card")
        bar = page.locator("#gallery-filterbar")
        bar.get_by_role("button", name="Vídeos").click()
        sync_api.expect(tiles).to_have_count(0)

        # The kind chosen before does not hide the album's photos.
        page.evaluate("window.location.hash = 'collections'")
        page.locator("[data-smart-album=favorites]").click()
        sync_api.expect(tiles).to_have_count(2)

        # A search finds the album's photos and leaves the others out.
        page.evaluate("window.location.hash = 'search'")
        page.locator("#gallery-search").fill("IMG_0014")
        page.locator("#gallery-search").press("Enter")
        sync_api.expect(tiles).to_have_count(1)
        page.locator("#gallery-search").fill("IMG_0005")
        page.locator("#gallery-search").press("Enter")
        sync_api.expect(tiles).to_have_count(0)
        browser.close()


def test_the_interface_follows_the_chosen_language(server) -> None:
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.evaluate("localStorage.setItem('iris-lang', 'en')")
        page.reload()
        page.evaluate("window.location.hash = 'gallery'")
        sync_api.expect(page.locator("#gallery-filterbar").get_by_role("button", name="Videos")).to_be_visible()
        sync_api.expect(page.locator("#gallery-page-info")).to_have_text(f"{ITEMS} items")
        assert page.evaluate("document.documentElement.lang") == "en"
        browser.close()


@pytest.mark.parametrize("server", [{"computer": "Notebook"}], indirect=True)
def test_a_computer_without_folders_invites_the_first_one(server) -> None:
    """One panel per computer: its state, an invitation to the first folder, its AI."""
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.evaluate("window.location.hash = 'computadores'")
        card = page.locator(".dsk").filter(has_text="Notebook")
        sync_api.expect(card.locator(".dsk-head")).to_contain_text("Desligado")
        empty = card.locator(".dsk-empty")
        sync_api.expect(empty).to_contain_text("Escolha sua primeira pasta")
        # Off: nothing to choose from until the computer answers.
        sync_api.expect(empty.locator("[data-add-folder]")).to_be_disabled()
        # Never set up for the AI: a quiet line that points to how, not a form.
        ai = card.locator(".dsk-foot.muted")
        sync_api.expect(ai).to_contain_text("IA das fotos")
        sync_api.expect(ai.get_by_role("link", name="Ver como")).to_be_visible()
        browser.close()


@pytest.mark.parametrize("server", [{"computer": "Notebook"}], indirect=True)
def test_backup_and_sync_opens_from_the_top_bar_with_a_menu_of_computers(server) -> None:
    """Always one click away, named as the desktop apps name it; each folder shows its path."""
    base, _ = server
    folder = "/home/alice/Imagens/Capturas de tela"
    computers = {"ai_hours": {}, "computers": [
        {"key": "a", "name": "Notebook", "os": "linux", "online": True, "ai": None, "sync": {
            "device_id": "a", "name": "Notebook", "online": True, "roots": [], "folders": [folder],
            "covers": {}, "status": {"folders": [{"path": folder, "files": 3, "in_iris": 3}]}}},
        {"key": "b", "name": "Desktop", "os": "windows", "online": False, "ai": None, "sync": None},
    ]}
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.route("**/api/sync/desktop/computers", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(computers)))
        page.get_by_role("button", name="Backup e sincronização").click()
        window = page.get_by_role("dialog", name="Seus computadores")
        menu = window.get_by_role("navigation")
        sync_api.expect(menu.locator("[aria-current=page]")).to_contain_text("Notebook")
        # Two folders called the same are told apart by the path under the name.
        row = window.locator(".dsk-row").filter(has_text="Capturas de tela")
        sync_api.expect(row.locator(".dsk-row-path")).to_have_text(folder)
        # The menu goes to the other computer, and to connecting one more.
        menu.get_by_role("button", name=re.compile("Desktop")).click()
        sync_api.expect(window.locator(".dsk-head")).to_contain_text("Desktop")
        menu.get_by_role("button", name="Conectar outro computador").click()
        sync_api.expect(window.locator(".desktop-wizard")).to_be_visible()
        page.keyboard.press("Escape")
        sync_api.expect(window).to_have_count(0)
        browser.close()


@pytest.mark.parametrize("server", [{"computer": "Notebook"}], indirect=True)
def test_the_backup_window_pauses_in_a_hidden_browser_tab_and_resumes_on_return(server) -> None:
    """No polling while the browser tab is hidden; back on it, the window refreshes again."""
    base, _ = server
    computers = {"ai_hours": {}, "computers": [
        {"key": "a", "name": "Notebook", "os": "linux", "online": True, "ai": None, "sync": {
            "device_id": "a", "name": "Notebook", "online": True, "roots": [], "folders": [],
            "covers": {}, "status": {}}},
    ]}
    asked: list[str] = []

    def answer(route):
        asked.append(route.request.url)
        route.fulfill(status=200, content_type="application/json", body=json.dumps(computers))

    def set_hidden(page, hidden: bool) -> None:
        page.evaluate("""(hidden) => {
            Object.defineProperty(document, 'hidden', {configurable: true, get: () => hidden});
            Object.defineProperty(document, 'visibilityState', {configurable: true,
                get: () => hidden ? 'hidden' : 'visible'});
            document.dispatchEvent(new Event('visibilitychange'));
        }""", hidden)

    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.route("**/api/sync/desktop/computers", answer)
        page.get_by_role("button", name="Backup e sincronização").click()
        sync_api.expect(page.locator(".dsk-window .dsk-head")).to_contain_text("Notebook")

        set_hidden(page, True)
        page.wait_for_timeout(5600)  # past the 5 s refresh: it must not ask while hidden
        asked.clear()
        page.wait_for_timeout(5600)
        assert asked == []

        set_hidden(page, False)
        page.wait_for_timeout(800)
        assert len(asked) == 1
        browser.close()


def test_an_administrator_hears_of_a_new_release_from_any_page(server) -> None:
    """The server's periodic check is answered here with a newer release."""
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        state = {"current": "0.15.0", "latest": "9.0.0", "available": True, "enabled": True,
                 "checked_at": None, "error": None, "updater": {"installed": True, "pending": False}}
        page.route("**/api/admin/update", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(state)))
        page.reload()
        notice = page.locator(".update-notice")
        sync_api.expect(notice).to_contain_text("Iris 9.0.0 disponível")
        sync_api.expect(page.locator(".settings-shortcut")).to_have_class(re.compile("has-update"))

        # "Ver" opens Settings at the update, and the notice does not come back for this version.
        notice.get_by_role("button", name="Ver").click()
        sync_api.expect(page.locator("#update-settings")).to_be_in_viewport()
        sync_api.expect(page.locator("#update-available")).to_contain_text("9.0.0")
        page.reload()
        sync_api.expect(page.locator(".settings-shortcut")).to_have_class(re.compile("has-update"))
        sync_api.expect(page.locator(".update-notice")).to_have_count(0)
        browser.close()


def test_a_settings_link_followed_before_the_page_loads_stays_in_settings(server) -> None:
    """A slow server used to leave the section links unbound: the browser followed
    #update-settings, which no tab is called, and the app fell back to home."""
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        held = []
        page.route("**/api/info", lambda route: held.append(route))
        page.evaluate("window.location.hash = 'system'")
        page.locator(".settings-nav").get_by_role("link", name="Servidor").click()
        sync_api.expect(page.locator("body")).to_have_attribute("data-view", "system")
        assert held, "the test meant to click before /api/info answered"
        for route in held:
            route.continue_()
        page.unroute("**/api/info")

        # The same address typed or bookmarked opens Settings at that section.
        page.goto(base + "/#update-settings")
        sync_api.expect(page.locator("body")).to_have_attribute("data-view", "system")
        sync_api.expect(page.locator("#update-settings")).to_be_in_viewport()
        browser.close()


def test_an_update_shows_on_every_tab_and_the_page_reloads_into_the_new_version(server) -> None:
    """The host agent is simulated: requested, running, server away, back on 9.0.0."""
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        phase = {"now": "available", "applies": 0}

        def status(route):
            if phase["now"] == "away":
                route.abort()
                return
            running = phase["now"] == "running"
            back = phase["now"] == "back"
            route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "current": "9.0.0" if back else "0.15.0", "latest": "9.0.0", "available": not back,
                "enabled": True, "checked_at": None, "error": None,
                "updater": {"installed": True, "pending": running, "status":
                            {"state": "done", "from": "0.15.0", "to": "9.0.0"} if back else None}}))

        def apply(route):
            phase["applies"] += 1
            phase["now"] = "running"
            route.fulfill(status=202, content_type="application/json", body="{}")

        page.route("**/api/admin/update", status)
        page.route("**/api/admin/update/apply", apply)
        page.on("dialog", lambda dialog: dialog.accept())
        page.reload()
        page.evaluate("window.location.hash = 'system'")
        page.locator(".settings-nav").get_by_role("link", name="Servidor").click()
        button = page.get_by_role("button", name="Atualizar agora")
        button.click()

        bar = page.locator("#update-progress-bar")
        sync_api.expect(bar).to_contain_text("Atualizando o Iris")
        sync_api.expect(button).to_be_disabled()
        page.evaluate("window.location.hash = 'gallery'")  # still told on another tab
        sync_api.expect(bar).to_be_visible()

        phase["now"] = "away"
        sync_api.expect(bar).to_contain_text("reiniciando", timeout=15000)
        phase["now"] = "back"
        sync_api.expect(page.locator(".toast")).to_contain_text("Iris atualizado para 9.0.0", timeout=15000)
        sync_api.expect(page.locator("#update-progress-bar")).to_have_count(0)
        assert phase["applies"] == 1
        browser.close()


def _found(indices: list[int]) -> str:
    results = [
        {"index": i, "id": i, "arquivo": f"IMG_{i:04}.jpg", "thumbnail_url": "", "media_type": "image",
         "score": 0.9}
        for i in indices
    ]
    return json.dumps({"source_index": 1, "total": len(results), "results": results})


def _start_similar(page, index: int) -> None:
    # Started, not awaited: an answer held back would keep evaluate waiting.
    page.evaluate(f"() => {{ import('/static/gallery.js?v=63').then((m) => m.runGallerySimilar({index})); }}")


def test_similar_items_come_quickly_and_the_exact_answer_only_moves_what_is_below_the_screen(server) -> None:
    base, _media = server
    first = list(range(100, 160))
    exact = [500, *reversed(first)]
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.set_default_timeout(15000)
        page.wait_for_selector("#gallery-grid .media-card")
        held: list = []

        def answer(route) -> None:
            url = route.request.url
            if "/similar/7" in url and "stage=first" not in url:
                held.append(route)  # the first search's exact answer comes last
            elif "stage=first" in url:
                route.fulfill(content_type="application/json", body=_found(first if "/similar/1" in url else [7, 8]))
            else:
                route.fulfill(content_type="application/json", body=_found(exact))

        page.route("**/api/search/similar/**", answer)
        _start_similar(page, 1)
        page.wait_for_function("document.querySelectorAll('#gallery-grid .media-card').length === 61")
        shown = page.evaluate("""() => [...document.querySelectorAll('#gallery-grid .media-card')]
            .map((card) => [Number(card.dataset.index), card.getBoundingClientRect().top < window.innerHeight])""")
        in_view = [index for index, visible in shown if visible]
        assert 0 < len(in_view) < len(first)
        # What was in view stays in place, in the order first shown...
        assert [index for index, _ in shown][: len(in_view)] == first[: len(in_view)]
        # ...and below it the exact order, without repeating anything.
        below = [index for index, _ in shown][len(in_view):]
        assert below == [i for i in exact if i not in in_view]

        # An exact answer that arrives after another search started is dropped.
        _start_similar(page, 7)
        page.wait_for_function("document.querySelectorAll('#gallery-grid .media-card').length === 2")
        _start_similar(page, 1)
        page.wait_for_function("document.querySelectorAll('#gallery-grid .media-card').length === 61")
        held[0].fulfill(content_type="application/json", body=_found([900]))
        page.wait_for_timeout(300)
        assert page.locator('#gallery-grid .media-card[data-index="900"]').count() == 0
        browser.close()


@pytest.mark.parametrize("server", [{"items": 300}], indirect=True)
def test_switching_tabs_does_not_double_fire_or_cascade_hidden_gallery(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.set_default_timeout(15000)
        page.wait_for_selector("#gallery-grid .media-card")

        # Clicking the Settings tab once must fire /api/info and /api/admin/settings once, not twice.
        system_requests: list[str] = []
        page.on("request", lambda req: system_requests.append(req.url) if "/api/admin/settings" in req.url else None)
        page.click('.settings-shortcut[data-go-tab="system"]')
        page.wait_for_selector("#tab-system.active")
        page.wait_for_timeout(400)
        assert len(system_requests) == 1

        # Invalidating the gallery cache while on another tab must not cascade through every page.
        record_pages: list[str] = []
        page.on("request", lambda req: record_pages.append(req.url) if "/api/records?" in req.url else None)
        page.evaluate("() => window.dispatchEvent(new CustomEvent('iris:library-changed'))")
        page.wait_for_timeout(600)
        assert record_pages == []

        browser.close()


@pytest.mark.parametrize("server", [{"items": 65}], indirect=True)
def test_search_load_more_and_instant_cached_filters_and_group_presets(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.set_default_timeout(15000)
        page.wait_for_selector("#gallery-grid .media-card")

        # 1. Filters panel opens immediately with local options, requests named_only persons, and caches on re-open.
        facet_calls: list[str] = []
        person_calls: list[str] = []
        page.on("request", lambda req: facet_calls.append(req.url) if "/api/search/facets" in req.url else None)
        page.on("request", lambda req: person_calls.append(req.url) if "/api/persons" in req.url else None)
        page.click("[data-open-filters]")
        sync_api.expect(page.locator(".filters-panel .filter-option").first).to_be_visible()
        sync_api.expect(page.locator(".filters-panel .filter-empty")).to_have_count(0)
        assert len(facet_calls) == 1
        assert len(person_calls) == 1 and "named_only=true" in person_calls[0]
        page.keyboard.press("Escape")

        page.click("[data-open-filters]")
        sync_api.expect(page.locator(".filters-panel .filter-option").first).to_be_visible()
        sync_api.expect(page.locator(".filters-panel .filter-empty")).to_have_count(0)
        page.wait_for_timeout(300)
        assert len(facet_calls) == 1  # served from client cache
        assert len(person_calls) == 1  # served from client cache
        page.keyboard.press("Escape")

        # 2. Search hitting the initial 50-result ceiling offers "Mostrar mais resultados".
        page.evaluate("window.location.hash = 'search'")
        sync_api.expect(page.locator("#gallery-search")).to_be_visible()
        with page.expect_response(lambda r: "/api/search/words" in r.url and r.status == 200):
            page.fill("#gallery-search", "IMG")
        sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(50)
        sync_api.expect(page.locator("#gallery-page-info")).to_contain_text("50+")
        load_more = page.locator("#gallery-load-more-search")
        sync_api.expect(load_more).to_be_visible()

        with page.expect_response(lambda r: "/api/search/words" in r.url and "top_k=150" in r.url):
            load_more.click()
        sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(65)
        sync_api.expect(load_more).to_have_count(0)

        # 3. Grouping panel exposes model-calibrated presets without raw 0.90 slider or singletons switch.
        assert page.locator("#image-group-mode option").count() == 3
        assert page.locator("#image-group-threshold").count() == 0
        assert page.locator("#image-group-singletons").count() == 0

        browser.close()


def test_gallery_tab_is_labeled_midia_and_caches_media_type_and_albums(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.set_default_timeout(15000)
        page.wait_for_selector("#gallery-grid .media-card")

        # 1. Gallery navigation tab and page heading say "Mídia", while the chip keeps "Fotos".
        sync_api.expect(page.locator('.tab-btn[data-primary-tab="gallery"]')).to_have_text("Mídia")
        sync_api.expect(page.locator("#view-title")).to_have_text("Mídia")
        sync_api.expect(page.locator('[data-media-type="image"]')).to_have_text("Fotos")

        # 2. Switching between media-type chips caches the first page so returning is instant (0 requests).
        record_calls: list[str] = []
        page.on("request", lambda req: record_calls.append(req.url) if "/api/records?" in req.url else None)

        page.click('[data-media-type="video"]')
        sync_api.expect(page.locator("#gallery-grid .empty-state")).to_be_visible()
        assert len(record_calls) == 1

        page.click('[data-media-type="all"]')
        sync_api.expect(page.locator("#gallery-grid .media-card").first).to_be_visible()
        assert len(record_calls) == 1  # served from client cache

        page.click('[data-media-type="video"]')
        sync_api.expect(page.locator("#gallery-grid .empty-state")).to_be_visible()
        assert len(record_calls) == 1  # served from client cache

        # 3. Revisiting the Albums tab serves cached smart albums and collections without refetching.
        smart_calls: list[str] = []
        col_calls: list[str] = []
        page.on("request", lambda req: smart_calls.append(req.url) if "/api/albums/smart" in req.url else None)
        page.on("request", lambda req: col_calls.append(req.url) if "/api/collections" in req.url else None)

        page.evaluate("window.location.hash = 'collections'")
        sync_api.expect(page.locator("#tab-collections.active")).to_be_visible()
        page.wait_for_timeout(400)
        assert len(smart_calls) == 1
        assert len(col_calls) == 1

        page.evaluate("window.location.hash = 'gallery'")
        page.evaluate("window.location.hash = 'collections'")
        sync_api.expect(page.locator("#tab-collections.active")).to_be_visible()
        page.wait_for_timeout(300)
        assert len(smart_calls) == 1
        assert len(col_calls) == 1

        browser.close()


@pytest.mark.parametrize("server", [{"items": 6, "embeddings": True}], indirect=True)
def test_detail_shows_similar_section_even_when_search_model_is_off(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.set_default_timeout(15000)
        page.wait_for_selector("#gallery-grid .media-card")

        # Even with IRIS_LOAD_MODEL=0 (image_search=false), stored vectors enable similar_search.
        caps = page.evaluate("window.__irisCapabilities")
        assert caps["image_search"] is False
        assert caps["similar_search"] is True

        # Opening Detail Info shows both the action button and the inline Similares thumbnail strip.
        page.locator("#gallery-grid .media-card img").first.click()
        sync_api.expect(page.locator("#detail-aside [data-detail-action='similar']").first).to_be_visible()
        similar_section = page.locator("#detail-similar-section")
        sync_api.expect(similar_section).to_be_visible()
        thumbs = similar_section.locator(".detail-similar-thumb")
        sync_api.expect(thumbs.first).to_be_visible()
        assert thumbs.count() >= 2

        # Clicking a similar thumbnail navigates inside the detail modal.
        thumbs.first.click()
        sync_api.expect(page.locator("#detail-modal")).to_be_visible()

        browser.close()


WORDS = re.compile(r"/api/search/words\?")
BY_CONTENT = re.compile(r"/api/search\?")


def _counting(page, pattern, answer: dict | None = None, status: int = 200) -> list[str]:
    seen: list[str] = []

    def handle(route):
        seen.append(route.request.url)
        if answer is None:
            route.fulfill(status=status, body="")
        else:
            route.fulfill(status=status, content_type="application/json", body=json.dumps(answer))

    page.route(pattern, handle)
    return seen


def test_a_search_goes_out_when_the_user_pauses_at_their_own_rhythm_or_at_once_on_enter(server) -> None:
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Exception as exc:  # browser binaries missing
            if REQUIRED:
                raise
            pytest.skip(f"Chromium unavailable: {exc}")
        page = browser.new_page(viewport={"width": 1280, "height": 900}, locale="pt-BR")
        page.clock.install()
        page.goto(base + "/login")
        page.fill("input[name=username]", "ana")
        page.fill("input[name=password]", PASSWORD)
        page.click("button[type=submit]")
        page.wait_for_url(base + "/")
        page.evaluate("window.location.hash = 'gallery'")
        sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(ITEMS)
        page.evaluate("window.location.hash = 'search'")
        sync_api.expect(page.locator("#gallery-search")).to_be_visible()
        searches = _counting(page, WORDS,
                             {"query": "", "total": 0, "results": [], "untranslated": False})
        page.clock.pause_at(page.evaluate("Date.now()") + 1000)
        page.locator("#gallery-search").focus()

        # A quick typist: 80 ms between keys. Nothing goes out while typing.
        for key in "gato":
            page.keyboard.type(key)
            page.clock.run_for(80)
        assert searches == []
        # Learned: mean 80 ms plus four deviations, 170 ms, well under the
        # 350 ms the box waited before it knew the typist.
        page.clock.run_for(170 - 80 - 1)
        assert page.evaluate("1") == 1 and searches == []
        with page.expect_request(WORDS) as sent:
            page.clock.run_for(2)
        assert "q=gato&" in sent.value.url

        # Enter sends at once, without waiting for the pause.
        with page.expect_request(WORDS) as sent:
            page.keyboard.type(" preto")
            page.keyboard.press("Enter")
        assert "q=gato+preto&" in sent.value.url
        browser.close()


def test_focusing_the_search_box_starts_loading_the_model_once_per_search(server) -> None:
    base, _ = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(ITEMS)
        page.evaluate("window.location.hash = 'search'")
        sync_api.expect(page.locator("#gallery-search")).to_be_visible()
        warms = _counting(page, "**/api/search/warm", status=202)
        _counting(page, BY_CONTENT, {"query": "", "total": 0, "results": [], "untranslated": False})
        box = page.locator("#gallery-search")

        # Searching by words needs no model: focusing asks for nothing.
        box.focus()
        box.blur()
        assert page.evaluate("1") == 1 and warms == []

        # A search by content: the first focus asks, focusing again does not.
        page.evaluate("window.__irisCapabilities = {...window.__irisCapabilities, semantic_search: true};"
                      "localStorage.setItem('iris.searchMode', 'hybrid')")
        with page.expect_request("**/api/search/warm"):
            box.focus()
        for _ in range(3):
            box.blur()
            box.focus()
        page.wait_for_timeout(200)
        assert len(warms) == 1

        # After a search the model may be let go: the next focus asks again.
        page.locator("#search-mode").evaluate("(select, value) => { select.value = value; }", "hybrid")
        with page.expect_response(BY_CONTENT):
            box.fill("gato")
            box.press("Enter")
        sync_api.expect(page.locator("#gallery-page-info")).to_contain_text("0")
        box.blur()
        with page.expect_request("**/api/search/warm"):
            box.focus()
        browser.close()


def _trash_elsewhere(page, base: str, db_id: int) -> None:
    """As another tab or a phone with the same session would."""
    assert page.request.post(base + "/api/trash", multipart={"db_ids": str(db_id)}).status == 200


def test_the_viewer_acts_on_the_photo_shown_when_another_left_the_library(server) -> None:
    base, media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.locator('#gallery-grid .media-card[title="IMG_0010.jpg"] img').click()
        aside = page.locator("#detail-aside")
        sync_api.expect(aside.locator(".detail-meta")).to_contain_text("IMG_0010.jpg")
        # Every photo after this one moves up a place: IMG_0011 takes the position.
        _trash_elsewhere(page, base, 1)

        aside.get_by_role("button", name="Renomear").click()
        page.locator(".app-modal input").fill("praia")
        page.locator(".app-modal").get_by_role("button", name="Renomear").click()
        sync_api.expect(aside.locator(".detail-meta")).to_contain_text("praia.jpg")
        assert (media / "praia.jpg").is_file() and not (media / "IMG_0010.jpg").exists()
        assert (media / "IMG_0011.jpg").is_file()

        with page.expect_response("**/favorite"):
            page.keyboard.press("f")
        assert page.request.get(base + "/api/records/by-id/11").json()["favorite"] is True
        assert page.request.get(base + "/api/records/by-id/12").json()["favorite"] is False
        browser.close()


def test_the_selection_stays_on_its_photo_when_the_gallery_redraws(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        grid = page.locator("#gallery-grid")
        for name in ("IMG_0010.jpg", "IMG_0005.jpg"):
            grid.locator(f'.media-card[title="{name}"] .media-checkbox').check()
        # One of the two leaves, and an earlier photo: the positions shift.
        _trash_elsewhere(page, base, 6)
        _trash_elsewhere(page, base, 1)
        sync_api.expect(grid.locator(".media-card")).to_have_count(ITEMS - 2, timeout=20_000)

        checked = grid.locator(".media-card:has(.media-checkbox:checked)")
        sync_api.expect(checked).to_have_count(1)
        sync_api.expect(checked).to_have_attribute("title", "IMG_0010.jpg")
        assert sorted(page.evaluate("[...window.__irisSelection.values()]")) == [6, 11]
        browser.close()


def test_a_duplicates_list_opens_each_photo_after_another_was_trashed(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(ITEMS)
        # What a "Details" button of a list made before the change sends.
        _trash_elsewhere(page, base, 1)
        page.evaluate("window.dispatchEvent(new CustomEvent('iris:detail', {detail: {index: 10, db_id: 11}}))")
        sync_api.expect(page.locator("#detail-aside .detail-meta")).to_contain_text("IMG_0010.jpg")


def test_a_concept_is_edited_and_confirms_only_its_own_suggestions(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        ids = [
            page.request.post(base + "/api/concepts", multipart={"name": name}).json()["id"]
            for name in ('Bolo "de" festa', "Praia")
        ]
        # The match itself needs the AI: each concept is suggested its own photo.
        def suggest(photo: int):
            match = {"db_id": photo, "arquivo": f"IMG_{photo}.jpg", "media_type": "image"}
            return lambda route: route.fulfill(json={"matches": [match]})

        for concept, photo in zip(ids, (3, 4), strict=True):
            page.route(f"**/api/concepts/{concept}/matches*", suggest(photo))
        page.evaluate("window.location.hash = 'concepts'")
        first, second = (page.locator(f"#conc-panel-{concept}") for concept in ids)

        first.get_by_role("button", name="Editar").click()
        sync_api.expect(page.locator(f"#edit-name-{ids[0]}")).to_have_value('Bolo "de" festa')

        for concept in ids:
            page.evaluate(f"window.__autoMatch({concept}).then(() => window.__runAutoMatch({concept}))")
        sync_api.expect(page.locator(".match-confirm")).to_have_count(2)
        with page.expect_request(f"**/api/concepts/{ids[1]}/confirm") as sent:
            second.get_by_role("button", name="Confirmar seleção").click()
        body = sent.value.post_data or ""
        assert "\r\n4\r\n" in body and "3,4" not in body
        browser.close()


class _Held:
    """Requests to ``pattern`` that wait until released, as on a slow connection."""

    def __init__(self, page, pattern: str) -> None:
        self._page, self._pattern, self._routes = page, pattern, []
        page.route(pattern, lambda route: self._routes.append(route))

    def wait(self) -> None:
        for _ in range(100):
            if self._routes:
                return
            self._page.wait_for_timeout(50)
        pytest.fail(f"no request to {self._pattern}")

    def release(self) -> None:
        with self._page.expect_response(self._pattern):
            for route in self._routes:
                route.continue_()
        self._page.unroute(self._pattern)


def test_a_photo_moved_to_the_trash_slowly_does_not_take_the_next_one_with_it(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.locator('#gallery-grid .media-card[title="IMG_0020.jpg"] img').click()
        meta = page.locator("#detail-aside .detail-meta")
        sync_api.expect(meta).to_contain_text("IMG_0020.jpg")
        trash = _Held(page, "**/api/trash")
        page.locator("#detail-aside").get_by_role("button", name="Mover para a lixeira").click()
        page.locator(".app-modal").get_by_role("button", name="Mover para a lixeira").click()
        trash.wait()
        page.keyboard.press("ArrowRight")
        sync_api.expect(meta).to_contain_text("IMG_0019.jpg")
        trash.release()

        # The photo on screen stays, and only the one confirmed left the list.
        sync_api.expect(page.locator("#detail-counter")).to_have_text(f"10 / {ITEMS - 1}")
        sync_api.expect(meta).to_contain_text("IMG_0019.jpg")
        page.keyboard.press("ArrowLeft")
        sync_api.expect(meta).to_contain_text("IMG_0021.jpg")
        browser.close()


def test_a_photo_that_could_not_be_moved_to_the_trash_stays_in_the_viewer(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.locator('#gallery-grid .media-card[title="IMG_0020.jpg"] img').click()
        meta = page.locator("#detail-aside .detail-meta")
        sync_api.expect(meta).to_contain_text("IMG_0020.jpg")
        page.route("**/api/trash", lambda route: route.fulfill(json={"moved": 0, "failed": 1}))
        page.locator("#detail-aside").get_by_role("button", name="Mover para a lixeira").click()
        page.locator(".app-modal").get_by_role("button", name="Mover para a lixeira").click()
        sync_api.expect(page.get_by_text("1 não pôde ser movido.")).to_be_visible()
        sync_api.expect(meta).to_contain_text("IMG_0020.jpg")
        sync_api.expect(page.locator("#detail-counter")).to_have_text(f"10 / {ITEMS}")
        browser.close()


def _mark_new_person(page, name: str) -> None:
    page.locator("#detail-aside .detail-mark-person").click()
    page.locator(".person-pick-create input").fill(name)
    page.locator(".person-pick-create button").click()


def test_marking_a_person_keeps_the_panel_on_the_photo_shown(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        page.locator('#gallery-grid .media-card[title="IMG_0010.jpg"] img').click()
        meta = page.locator("#detail-aside .detail-meta")
        faces = page.locator("#detail-faces")
        sync_api.expect(meta).to_contain_text("IMG_0010.jpg")
        # IMG_0011 takes the position this photo was opened at.
        _trash_elsewhere(page, base, 1)
        _mark_new_person(page, "Pessoa Um")
        sync_api.expect(faces).to_contain_text("Pessoa Um")
        sync_api.expect(meta).to_contain_text("IMG_0010.jpg")

        # Saved slowly, with the user already on the next photo.
        marking = _Held(page, "**/media/add")
        _mark_new_person(page, "Pessoa Dois")
        marking.wait()
        page.keyboard.press("ArrowRight")
        sync_api.expect(meta).to_contain_text("IMG_0009.jpg")
        marking.release()
        sync_api.expect(page.get_by_text("Pessoa marcada").first).to_be_visible()
        page.wait_for_timeout(500)  # what a late refresh of the panel would need
        sync_api.expect(meta).to_contain_text("IMG_0009.jpg")
        sync_api.expect(faces).not_to_contain_text("Pessoa Dois")
        browser.close()


@pytest.mark.parametrize("server", [{"items": BATCH * 4, "spacing": 60}], indirect=True)
def test_a_new_order_shows_every_photo_after_several_batches(server) -> None:
    base, _media = server
    titles = "[...document.querySelectorAll('#gallery-grid .media-card')].map((card) => card.title)"
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        tiles = page.locator("#gallery-grid .media-card")
        sync_api.expect(tiles.first).to_be_visible()
        for _ in range(100):
            if tiles.count() >= BATCH * 3:
                break
            page.mouse.move(640, 500)
            page.mouse.wheel(0, 3000)
            page.wait_for_timeout(50)
        assert tiles.count() >= BATCH * 3

        page.evaluate("window.scrollTo(0, 0)")
        page.evaluate(
            "() => { const box = document.getElementById('gallery-sort-asc');"
            " box.checked = true; box.dispatchEvent(new Event('change')); }"
        )
        sync_api.expect(tiles.first).to_have_attribute("title", "IMG_0000.jpg")
        for _ in range(150):
            if tiles.count() >= BATCH * 4:
                break
            page.mouse.wheel(0, 3000)
            page.wait_for_timeout(50)
        assert page.evaluate(titles) == [f"IMG_{i:04}.jpg" for i in range(BATCH * 4)]
        browser.close()


def test_an_album_filter_works_while_the_concepts_are_still_loading(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        assert page.request.post(base + "/api/collections", multipart={"name": "Álbum Um"}).status == 200
        [album] = page.request.get(base + "/api/collections").json()["collections"]
        page.request.post(f"{base}/api/collections/{album['id']}/members", multipart={"db_ids": "3,4,5"})
        concepts = _Held(page, "**/api/concepts*")
        page.reload()
        box = page.locator(f'.collection-filter[value="{album["id"]}"]')
        sync_api.expect(box).to_be_attached()
        concepts.wait()
        box.evaluate("(box) => { box.checked = true; box.dispatchEvent(new Event('change', { bubbles: true })); }")
        sync_api.expect(page.locator("#gallery-grid .media-card")).to_have_count(3)
        browser.close()


def test_adding_photos_to_an_album_keeps_the_filters_ticked(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        for name in ("Álbum Um", "Álbum Dois"):
            assert page.request.post(base + "/api/collections", multipart={"name": name}).status == 200
        listed = page.request.get(base + "/api/collections").json()["collections"]
        first = next(album["id"] for album in listed if album["name"] == "Álbum Um")
        page.request.post(f"{base}/api/collections/{first}/members", multipart={"db_ids": "3,4,5"})
        page.reload()
        tiles = page.locator("#gallery-grid .media-card")
        album = page.locator(f'.collection-filter[value="{first}"]')
        sync_api.expect(album).to_be_attached()
        album.evaluate("(box) => { box.checked = true; box.dispatchEvent(new Event('change', { bubbles: true })); }")
        sync_api.expect(tiles).to_have_count(3)

        tiles.first.locator(".media-checkbox").check()
        page.locator("#btn-collection-selected").click()
        page.locator("#collection-modal-list").get_by_text("Álbum Dois").click()
        sync_api.expect(page.locator("#collections-list")).to_contain_text("Álbum Dois (1)")
        # The grid still shows that album alone, and so does the filter.
        sync_api.expect(album).to_be_checked()
        sync_api.expect(tiles).to_have_count(3)
        browser.close()


def test_a_group_shows_only_its_own_photos_when_another_answers_late(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        spaces = []
        for name, photo in (("Grupo Um", 1), ("Grupo Dois", 2)):
            space = page.request.post(base + "/api/spaces", data={"name": name}).json()["space"]["id"]
            sent = page.request.post(f"{base}/api/spaces/{space}/items", data={"record_id": photo})
            assert sent.ok, sent.text()
            spaces.append(space)
        held = []
        page.route(f"**/api/spaces/{spaces[0]}/items*", lambda route: held.append(route))
        page.evaluate("window.location.hash = 'spaces'")
        page.locator(f"[data-open-space='{spaces[0]}']").click()
        sync_api.expect(page.locator("#space-name")).to_have_text("Grupo Um")
        page.click("#space-back")
        page.locator(f"[data-open-space='{spaces[1]}']").click()
        cards = page.locator("#space-items .caption")
        sync_api.expect(cards).to_have_text(["IMG_0001.jpg"])

        with page.expect_response(f"**/api/spaces/{spaces[0]}/items*"):
            held[0].continue_()
        page.wait_for_timeout(300)
        sync_api.expect(cards).to_have_text(["IMG_0001.jpg"])
        browser.close()


def test_removing_a_concepts_last_page_shows_the_page_before(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        concept = page.request.post(base + "/api/concepts", multipart={"name": "Praia"}).json()["id"]
        photo = {"db_id": 1, "arquivo": "IMG_0000.jpg", "media_type": "image", "resolved_path": ""}

        # 31 photos until one is removed, 30 to a page.
        def pages(route):
            asked = 2 if "page=2" in route.request.url else 1
            total = 30 if removed else 31
            count = 30 if asked == 1 else total - 30
            route.fulfill(json={"page": asked, "per_page": 30, "total": total,
                                "total_pages": 1 if total == 30 else 2, "records": [photo] * count})

        removed = []
        page.route(f"**/api/concepts/{concept}/associations*", pages)
        page.evaluate("window.location.hash = 'concepts'")
        extras = page.locator(f"#conc-extras-{concept}")
        extras.wait_for(state="attached")
        page.evaluate(f"window.__viewAssoc({concept}, 2)")
        sync_api.expect(extras.locator(".assoc-reject")).to_have_count(1)
        removed.append(True)
        page.evaluate(f"window.__viewAssoc({concept})")
        sync_api.expect(extras.locator(".assoc-reject")).to_have_count(30)
        browser.close()


@pytest.mark.parametrize("server", [{"embeddings": True}], indirect=True)
def test_similar_items_are_of_the_photo_shown_when_another_left_the_library(server) -> None:
    base, _media = server
    with sync_api.sync_playwright() as playwright:
        browser, page = _signed_in_gallery(playwright, base)
        photo = page.locator('#gallery-grid .media-card[title="IMG_0010.jpg"]')
        sync_api.expect(photo).to_be_visible()
        # Every photo after this one moves up a place: IMG_0011 takes the position.
        _trash_elsewhere(page, base, 1)
        photo.hover()
        with page.expect_response("**/api/search/similar/**") as answer:
            photo.locator('[data-action="similar"]').click()
        source = answer.value.json()["source_index"]
        assert page.request.get(f"{base}/api/records/{source}").json()["arquivo"] == "IMG_0010.jpg"
        # One that left has nothing similar, rather than another photo's.
        assert page.request.get(base + "/api/search/similar/0", params={"db_id": 1}).status == 404
        browser.close()
