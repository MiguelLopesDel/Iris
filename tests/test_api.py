"""API smoke tests for the FastAPI server.

Verifies routing, parameter validation, response format, and static file serving.
DB-dependent tests are skipped unless TEST_DB env var is set.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import numpy as np
import pytest
from PIL import Image

from core.search.search_types import IndexRecord

os.environ["CUDA_VISIBLE_DEVICES"] = ""


# ── Mock backend fixture ────────────────────────────────────────────────────


class ASGITestClient:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs):
        async def run_request():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(run_request())

    def get(self, path: str, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs):
        return self.request("POST", path, **kwargs)


@pytest.fixture(scope="module")
def client():
    """ASGI client with a mocked backend so no CLIP/DB is loaded."""
    import server

    # Mock the backend singleton with a MagicMock that returns valid data
    mock = MagicMock()
    mock.get_total_records.return_value = 100
    mock.get_all_records.return_value = []
    mock.list_collections.return_value = []
    mock.list_concepts.return_value = []
    mock.has_concept_tables.return_value = False
    mock.has_face_tables.return_value = False
    mock.search_text.return_value = []
    mock.search_image.return_value = []
    mock.search_similar.return_value = []
    mock.random_results.return_value = []
    mock.find_duplicate_groups.return_value = []
    mock.get_record.return_value = None

    # Module-scoped, so monkeypatch is unavailable: restore by hand, or the mock
    # outlives this module and later tests open str(mock.engine.db_path) as a file.
    previous = server._backend
    server._backend = mock
    try:
        yield ASGITestClient(server.app)
    finally:
        server._backend = previous


# ── Smoke tests ──────────────────────────────────────────────────────────────


class TestPageServing:
    def test_index_html_loads(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert "<!DOCTYPE html>" in r.text
        assert "Iris" in r.text

    def test_static_css(self, client):
        css = Path("static/style.css").read_text(encoding="utf-8")
        assert "font-family" in css.lower() or "sans-serif" in css.lower()

    def test_static_js_served(self, client):
        for mod in ["api.js", "gallery.js", "app.js"]:
            assert (Path("static") / mod).is_file(), f"{mod} missing"


class TestInfoEndpoint:
    def test_info_json(self, client):
        r = client.get("/api/info")
        assert r.status_code == 200
        assert "total_records" in r.json()
        assert "missing_count" in r.json()
        assert "extension_counts" in r.json()
        assert isinstance(r.json()["capabilities"]["semantic_search"], bool)

    def test_missing_count_is_optin(self, client):
        # Default: no O(N) stat scan → missing_count is null (not computed).
        assert client.get("/api/info").json()["missing_count"] is None
        # Opt-in: the scan runs and returns a number (mock backend has 0 records).
        assert client.get("/api/info?check_missing=1").json()["missing_count"] == 0


class TestViewCaches:
    def test_sorted_records_is_cached_and_invalidated(self, monkeypatch):
        import server
        from core.search.search_types import IndexRecord

        def _mk(i):
            return IndexRecord(
                index=i, arquivo=f"{i}.jpg", caminho=f"/{i}.jpg", resolved_path=None,
                texto_extraido="", descricao_ia="", tags="",
                embedding=None, desc_embedding=None, db_id=i,
            )

        backend = MagicMock()
        backend.get_all_records.return_value = [_mk(3), _mk(1), _mk(2)]
        server._invalidate_view_caches()

        first = server._sorted_records(backend, "importacao", 1)
        second = server._sorted_records(backend, "importacao", 1)
        assert first is second  # served from cache, no re-sort
        assert first == [1, 2, 0]  # ascending positions, not retained records
        assert backend.get_all_records.call_count == 1  # only sorted once

        server._invalidate_view_caches()
        third = server._sorted_records(backend, "importacao", 1)
        assert third is not first  # cache cleared → recomputed
        server._invalidate_view_caches()

    def test_sorted_catalogue_caches_positions_without_materialising_every_record(self):
        import server
        from core.catalog.record_catalog import RecordCatalog, RecordColumns
        from core.search.search_types import SearchOptions

        class TrackingCatalog(RecordCatalog):
            materialisations = 0

            def record_at(self, index):
                self.materialisations += 1
                return super().record_at(index)

        columns = RecordColumns(
            arquivo=("z.jpg", "a.jpg"),
            caminho=("z.jpg", "a.jpg"),
            resolved_path=(None, None),
            relative_path=(None, None),
            content_hash=("", ""),
            file_size=np.asarray([-1, -1], dtype=np.int64),
            file_mtime=np.asarray([2.0, 1.0], dtype=np.float64),
            library_id=np.asarray([-1, -1], dtype=np.int64),
            storage_path=(None, None),
            source_path=(None, None),
            db_id=np.asarray([2, 1], dtype=np.int64),
            audio_fingerprint=("", ""),
            audio_embedding=(None, None),
            perceptual_hash=("", ""),
            thumb_hash=("", ""),
            eager_text=(None, None),
        )
        catalog = TrackingCatalog(
            columns,
            image_matrix=np.eye(2, dtype=np.float32),
            desc_matrix=None,
            desc_present=None,
            text_store=None,
        )
        backend = MagicMock()
        backend.get_all_records.return_value = catalog
        backend.engine.db_path = "catalogue.db"
        server._invalidate_view_caches()

        assert server._sorted_records(backend, "nome", 1) == [1, 0]
        assert catalog.materialisations == 0

        assert server._filter_records([0, 1], backend, SearchOptions()) == [0, 1]
        assert catalog.materialisations == 0
        server._invalidate_view_caches()

    def test_database_id_cache_keeps_positions_not_records(self, monkeypatch):
        import server
        from core.catalog.record_catalog import RecordCatalog, RecordColumns

        class TrackingCatalog(RecordCatalog):
            materialisations = 0

            def record_at(self, index):
                self.materialisations += 1
                return super().record_at(index)

        columns = RecordColumns(
            arquivo=("first.jpg", "second.jpg"),
            caminho=("first.jpg", "second.jpg"),
            resolved_path=(None, None),
            relative_path=(None, None),
            content_hash=("", ""),
            file_size=np.asarray([-1, -1], dtype=np.int64),
            file_mtime=np.asarray([1.0, 2.0], dtype=np.float64),
            library_id=np.asarray([-1, -1], dtype=np.int64),
            storage_path=(None, None),
            source_path=(None, None),
            db_id=np.asarray([41, 99], dtype=np.int64),
            audio_fingerprint=("", ""),
            audio_embedding=(None, None),
            perceptual_hash=("", ""),
            thumb_hash=("", ""),
            eager_text=(None, None),
        )
        catalog = TrackingCatalog(
            columns,
            image_matrix=np.eye(2, dtype=np.float32),
            desc_matrix=None,
            desc_present=None,
            text_store=None,
        )
        backend = MagicMock()
        backend.get_all_records.return_value = catalog
        backend.get_record.side_effect = catalog.record_at
        backend.engine.db_path = "catalogue.db"
        monkeypatch.setattr(server, "_get_backend", lambda: backend)
        server._invalidate_view_caches()

        assert server._record_positions_by_db_id() == {41: 0, 99: 1}
        assert catalog.materialisations == 0
        assert server._record_for_db_id(99).arquivo == "second.jpg"
        assert catalog.materialisations == 1
        server._invalidate_view_caches()


class TestCollectionMembersPerformance:
    def test_collection_members_scans_the_catalog_once(self, client):
        """Opening an album must be O(catalog + members), not O(catalog * members)."""
        import server
        from core.search.search_types import IndexRecord

        records = [
            IndexRecord(
                index=i,
                arquivo=f"{i}.jpg",
                caminho=f"/{i}.jpg",
                resolved_path=None,
                texto_extraido="",
                descricao_ia="",
                tags="",
                embedding=None,
                desc_embedding=None,
                db_id=i,
            )
            for i in range(1, 6)
        ]
        backend = MagicMock()
        backend.get_collection_members.return_value = [2, 4, 5]
        backend.get_all_records.return_value = records
        previous_backend = server._backend
        server._backend = backend
        try:
            response = client.get("/api/collections/7/members")
        finally:
            server._backend = previous_backend

        assert response.status_code == 200
        assert [record["db_id"] for record in response.json()["records"]] == [2, 4, 5]
        assert backend.get_all_records.call_count == 1


class TestThumbUrlCache:
    def test_stat_is_skipped_within_ttl(self, monkeypatch, tmp_path):
        import server

        src = tmp_path / "x.jpg"
        src.write_bytes(b"fake")
        server._thumb_url_cache.clear()

        calls = {"n": 0}
        real_compute = server._compute_thumbnail_url

        def _counting(fp):
            calls["n"] += 1
            return real_compute(fp)

        monkeypatch.setattr(server, "_compute_thumbnail_url", _counting)

        clock = {"t": 1000.0}
        monkeypatch.setattr(server.time, "monotonic", lambda: clock["t"])

        first = server._thumbnail_url_from_path(str(src))
        second = server._thumbnail_url_from_path(str(src))
        assert first == second
        assert calls["n"] == 1  # second call served from TTL cache

        # Avançar além da TTL → recomputa.
        clock["t"] += server._THUMB_URL_TTL + 1
        server._thumbnail_url_from_path(str(src))
        assert calls["n"] == 2
        server._thumb_url_cache.clear()

    def test_empty_path_returns_empty(self):
        import server

        assert server._thumbnail_url_from_path("") == ""


class TestGzip:
    def test_gzip_middleware_registered(self):
        from fastapi.middleware.gzip import GZipMiddleware

        import server

        assert any(m.cls is GZipMiddleware for m in server.app.user_middleware)

    def test_healthz_is_public_and_does_not_expose_library_details(self, client):
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        assert "db_path" not in response.json()


class TestSystemEndpoints:
    def test_import_requires_source(self, client):
        r = client.post("/api/import", data={})
        assert r.status_code == 400

    def test_restore_requires_confirmation(self, client):
        r = client.post(
            "/api/backup/restore",
            data={"snapshot_id": "whatever.tar.gz", "mode": "overlay", "confirm": "false"},
        )
        assert r.status_code == 400

    def test_backup_config_roundtrip(self, client, tmp_path, monkeypatch):
        from core.instance import app_config

        monkeypatch.setattr(app_config, "CONFIG_PATH", tmp_path / "settings.json")
        dest = tmp_path / "ext_backups"
        r = client.post(
            "/api/backup/config",
            data={"backup_dir": str(dest), "backup_auto": "true", "backup_keep_last": "5"},
        )
        assert r.status_code == 200 and r.json()["backup_keep_last"] == 5
        assert dest.exists()
        cfg = client.get("/api/backup/config").json()
        assert cfg["dir_ok"] is True and cfg["backup_keep_last"] == 5

    def test_backup_snapshots_unconfigured(self, client, tmp_path, monkeypatch):
        from core.instance import app_config

        monkeypatch.setattr(app_config, "CONFIG_PATH", tmp_path / "settings.json")
        r = client.get("/api/backup/snapshots")
        assert r.status_code == 200 and r.json()["configured"] is False

    def test_backup_snapshot_requires_destination(self, client, tmp_path, monkeypatch):
        from core.instance import app_config

        monkeypatch.setattr(app_config, "CONFIG_PATH", tmp_path / "settings.json")
        r = client.post("/api/backup/snapshot", data={"reason": "manual"})
        assert r.status_code == 400

    def test_a_snapshot_downloads_from_its_list(self, client, tmp_path, monkeypatch):
        """The web offers each snapshot for download; only names from the list are served."""
        from core.instance import app_config
        from core.library import backup

        monkeypatch.setattr(app_config, "CONFIG_PATH", tmp_path / "settings.json")
        dest = tmp_path / "ext_backups"
        client.post("/api/backup/config", data={"backup_dir": str(dest), "backup_auto": "false", "backup_keep_last": "5"})
        name = "iris_snapshot_test" + backup.SNAPSHOT_SUFFIX
        (dest / name).write_bytes(b"synthetic snapshot")

        r = client.get(f"/api/backup/snapshots/{name}/download")
        assert r.status_code == 200 and r.content == b"synthetic snapshot"
        assert name in r.headers["content-disposition"]
        assert client.get("/api/backup/snapshots/settings.json/download").status_code == 404

    def test_collection_from_suggestion_validates_input(self, client):
        # name present but no valid numeric ids → 400 (not a 422 schema error)
        r = client.post(
            "/api/collections/from-suggestion",
            data={"name": "Junho 2026", "db_ids": "abc,def"},
        )
        assert r.status_code == 400

    def test_collection_from_suggestion_creates_and_adds(self, client, monkeypatch):
        import server

        created = {}
        server._backend.list_collections.return_value = []
        server._backend.engine = MagicMock()
        server._backend.engine.create_collection.return_value = 42

        def fake_add(ids, col_id):
            created["ids"] = ids
            created["col_id"] = col_id
            return len(ids)

        server._backend.add_records_to_collection.side_effect = fake_add
        r = client.post(
            "/api/collections/from-suggestion",
            data={"name": "Fotos em Lisboa", "db_ids": "1,2,3"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["collection_id"] == 42 and body["added"] == 3
        assert created == {"ids": [1, 2, 3], "col_id": 42}

    def test_filesystem_lists_directory(self, client, tmp_path):
        (tmp_path / "child").mkdir()
        r = client.get("/api/filesystem", params={"path": str(tmp_path)})
        assert r.status_code == 200
        assert r.json()["directories"][0]["name"] == "child"

    def test_open_folder_uses_file_parent(self, client, tmp_path, monkeypatch):
        import server

        opened = []

        def fake_open(path):
            opened.append(path)

        monkeypatch.setattr(server, "_open_folder_in_file_manager", fake_open)
        media_file = tmp_path / "image.png"
        media_file.write_bytes(b"fake")

        r = client.post("/api/open-folder", data={"path": str(media_file)})

        assert r.status_code == 200
        assert r.json()["path"] == str(tmp_path)
        assert opened == [tmp_path]

    def test_enrichment_job_requires_external_config(self, client, monkeypatch):
        import server

        conn = sqlite3.connect(":memory:", check_same_thread=False)  # as the real one
        conn.row_factory = sqlite3.Row

        class FakeDb:
            def get_connection(self):
                return conn

            def invalidate_table_cache(self):
                return None

        class FakeEngine:
            db = FakeDb()

        class FakeBackend:
            engine = FakeEngine()

        monkeypatch.setattr(server, "_backend", FakeBackend())
        monkeypatch.setenv("SERPAPI_KEY", "")
        monkeypatch.setenv("IRIS_S3_ENDPOINT_URL", "")

        r = client.post("/api/enrichment/jobs", data={"db_ids": "1"})

        assert r.status_code == 400
        assert "Configuração ausente" in r.text


class TestRecordsValidation:
    def test_per_page_minimum(self, client):
        r = client.get("/api/records?page=1&per_page=3")
        assert r.status_code == 422  # per_page >= 12

    def test_per_page_maximum(self, client):
        r = client.get("/api/records?page=1&per_page=600")
        assert r.status_code == 422  # per_page <= 500

    def test_page_minimum(self, client):
        r = client.get("/api/records?page=0&per_page=12")
        assert r.status_code == 422  # page >= 1


class TestSearchValidation:
    def test_search_requires_query(self, client):
        r = client.get("/api/search")
        assert r.status_code == 422

    def test_search_image_requires_file(self, client):
        r = client.post("/api/search/image")
        assert r.status_code == 422

    @pytest.mark.parametrize(
        ("query", "count"),
        [
            ("", 20),
            ("?n=5", 5),
            ("?k=30", 30),  # what installed apps send
            ("?n=5&k=30", 5),
        ],
    )
    def test_random_returns_the_count_asked_for(self, client, query, count):
        import server

        server._backend.random_results.reset_mock()
        assert client.get(f"/api/search/random{query}").status_code == 200
        server._backend.random_results.assert_called_once_with(count, light=False)

    @pytest.mark.parametrize("name", ["n", "k"])
    @pytest.mark.parametrize("count", [0, 101])
    def test_random_count_has_the_same_limits_under_both_names(self, client, name, count):
        assert client.get(f"/api/search/random?{name}={count}").status_code == 422

    def test_search_filename_matches_file_name(self, client):
        import server
        from core.search.search_types import IndexRecord

        original_records = server._backend.get_all_records.return_value
        original_record = server._backend.get_record.return_value
        server._backend.get_all_records.return_value = [
            IndexRecord(
                index=1, db_id=11, arquivo="gato-bravo-final.png", caminho="/media/gato.png",
                resolved_path="/media/gato.png", texto_extraido="", descricao_ia="", tags="",
                embedding=np.zeros(3, dtype=np.float32), desc_embedding=None,
            ),
            IndexRecord(
                index=2, db_id=12, arquivo="cachorro.png", caminho="/media/cachorro.png",
                resolved_path="/media/cachorro.png", texto_extraido="", descricao_ia="", tags="",
                embedding=np.zeros(3, dtype=np.float32), desc_embedding=None,
            ),
        ]
        server._backend.get_record.return_value = None
        try:
            r = client.get("/api/search/filename?q=gato%20bravo")
            assert r.status_code == 200
            body = r.json()
            assert body["total"] == 1
            assert body["results"][0]["arquivo"] == "gato-bravo-final.png"
            assert body["results"][0]["score_details"]["kind"] == "filename"
        finally:
            server._backend.get_all_records.return_value = original_records
            server._backend.get_record.return_value = original_record


    def test_similar_asks_a_first_answer_only_when_told(self, client):
        import server

        server._backend.search_similar.reset_mock()
        for query, first in (("", False), ("?stage=full", False), ("?stage=first", True)):
            r = client.get(f"/api/search/similar/3{query}")
            assert r.status_code == 200
            assert server._backend.search_similar.call_args.args[1].first_stage is first
        assert client.get("/api/search/similar/3?stage=later").status_code == 422


class TestCollectionsValidation:
    def test_create_needs_name(self, client):
        r = client.post("/api/collections")
        assert r.status_code == 422

    def test_create_returns_collection_id(self, client):
        import server

        server._backend.create_collection.return_value = 7
        r = client.post("/api/collections", data={"name": "Favoritos"})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "collection_id": 7}


class TestConceptsValidation:
    def test_create_needs_name(self, client):
        r = client.post("/api/concepts")
        assert r.status_code == 422

    def test_create_with_references_processes_upload(self, client, monkeypatch):
        import server

        async def run_inline(function, *args):
            return function(*args)

        monkeypatch.setattr(server, "run_in_threadpool", run_inline)
        server._backend.create_concept.return_value = 12
        server._backend.encode_image.return_value = [[0.1, 0.2, 0.3]]
        image = io.BytesIO()
        Image.new("RGB", (8, 8), color=(20, 40, 60)).save(image, format="PNG")

        r = client.post(
            "/api/concepts/with-references",
            data={"name": "Teste", "category": "objeto"},
            files={"files": ("reference.png", image.getvalue(), "image/png")},
        )

        assert r.status_code == 200
        assert r.json()["references"] == 1
        server._backend.add_reference.assert_called()


class TestStaticFiles:
    def test_thumbs_404(self, client):
        r = client.get("/thumbs/nonexistent_abc123.jpg")
        assert r.status_code == 404

    def test_media_404(self, client):
        r = client.get("/media/nonexistent/path.mp4")
        assert r.status_code == 404


class TestRecordDetail:
    def test_detail_404_invalid_index(self, client):
        r = client.get("/api/records/99999999")
        assert r.status_code == 404


class TestRecordMetadata:
    def test_metadata_404_when_record_missing(self, client):
        r = client.get("/api/records/99999999/metadata")
        assert r.status_code == 404

    def test_metadata_returns_curated_and_full(self, client, tmp_path):
        import server

        media_path = tmp_path / "photo.jpg"
        exif = Image.Exif()
        exif[271] = "Apple"
        Image.new("RGB", (16, 16), (9, 9, 9)).save(media_path, exif=exif)

        record = SimpleNamespace(index=1, db_id=42, resolved_path=str(media_path))
        original = server._backend.get_record.return_value
        server._backend.get_record.return_value = record
        server._backend.get_record_metadata_json.return_value = (
            '{"captured_at": "2026-01-01T00:00:00"}'
        )
        try:
            r = client.get("/api/records/1/metadata")
        finally:
            server._backend.get_record.return_value = original

        assert r.status_code == 200
        data = r.json()
        assert data["path_exists"] is True
        assert data["curated"]["captured_at"] == "2026-01-01T00:00:00"
        assert data["full"]["kind"] == "image"
        assert data["full"]["exif"]["Make"] == "Apple"

    def test_metadata_of_a_synced_photo_reads_gps_from_the_file_and_keeps_it(self, client, tmp_path):
        import server

        media_path = tmp_path / "IMG_0001.jpg"
        exif = Image.Exif()
        exif[271] = "Camera Maker"
        gps = exif.get_ifd(0x8825)
        gps.update({1: "N", 2: (41.0, 9.0, 28.44), 3: "W", 4: (8.0, 37.0, 44.76)})
        Image.new("RGB", (16, 16), (9, 9, 9)).save(media_path, exif=exif)

        # Device sync stores only what the phone reported, never reading the file.
        stored = '{"kind": "image", "captured_at": "2026-10-08T07:23:00", "source_name": "Camera"}'
        record = SimpleNamespace(index=3, db_id=44, resolved_path=str(media_path))
        original = server._backend.get_record.return_value
        server._backend.get_record.return_value = record
        server._backend.get_record_metadata_json.return_value = stored
        server._backend.replace_record_metadata_json.reset_mock()
        try:
            r = client.get("/api/records/3/metadata")
        finally:
            server._backend.get_record.return_value = original

        assert r.status_code == 200
        curated = r.json()["curated"]
        assert curated["gps"]["lat"] == pytest.approx(41.1579, abs=1e-3)
        assert curated["gps"]["lon"] == pytest.approx(-8.6291, abs=1e-3)
        assert curated["location_label"]
        assert curated["captured_at"] == "2026-10-08T07:23:00"
        assert curated["source_name"] == "Camera"
        # Stored once, guarded by the value it replaces, so the next read is free.
        db_id, expected, written = server._backend.replace_record_metadata_json.call_args.args
        assert (db_id, expected) == (44, stored)
        assert json.loads(written)["gps"] == curated["gps"]

    def test_metadata_missing_file_keeps_curated_only(self, client):
        import server

        record = SimpleNamespace(index=2, db_id=43, resolved_path="/nope/gone.jpg")
        original = server._backend.get_record.return_value
        server._backend.get_record.return_value = record
        server._backend.get_record_metadata_json.return_value = '{"device": "Pixel 8"}'
        try:
            r = client.get("/api/records/2/metadata")
        finally:
            server._backend.get_record.return_value = original

        assert r.status_code == 200
        data = r.json()
        assert data["path_exists"] is False
        assert data["curated"]["device"] == "Pixel 8"
        assert data["full"] == {}


def test_duplicates_list_lazy_thumbnail_urls(monkeypatch, tmp_path):
    """Listing names each thumbnail without decoding it; /thumbs/{index}/ makes it on request."""
    import server

    media_path = tmp_path / "duplicate.jpg"
    Image.new("RGB", (24, 24), color=(120, 80, 40)).save(media_path)
    item = SimpleNamespace(
        index=7,
        db_id=1,
        arquivo=media_path.name,
        resolved_path=str(media_path),
        score_to_anchor=1.0,
    )
    group = SimpleNamespace(
        group_id=1,
        kind="exact",
        score=1.0,
        items=[item],
    )
    backend = MagicMock()
    backend.find_duplicate_groups.return_value = [group]
    backend.get_record.return_value = IndexRecord(
        index=7, db_id=1, arquivo=media_path.name, caminho=str(media_path),
        resolved_path=str(media_path), embedding=None, desc_embedding=None,
        content_hash="c" * 64, file_size=media_path.stat().st_size,
    )
    backend.get_all_records.return_value = [SimpleNamespace(db_id=0)] * 7 + [backend.get_record.return_value]
    monkeypatch.setattr(server, "_backend", backend)
    monkeypatch.setattr(server, "_THUMB_DIR", tmp_path / "thumbs")

    from routers.duplicates import get_duplicates

    payload = asyncio.run(
        get_duplicates(
            threshold=0.985,
            max_neighbors=12,
            min_group_size=1,
            ops=server.app.state.duplicates_route_operations,
        )
    )

    thumbnail_url = payload["groups"][0]["items"][0]["thumbnail_url"]
    # Named from the catalogue's row (tests/test_thumbnail_keys.py).
    key = server._content_thumbnail_key("c" * 64, media_path.stat().st_size)
    assert thumbnail_url == f"/thumbs/item/1/{key}.jpg"
    assert not list((tmp_path / "thumbs").glob("*.jpg"))


class TestPersonAssignment:
    def test_create_person_409_without_face_tables(self, client):
        r = client.post("/api/persons", data={"name": "Alice"})
        assert r.status_code == 409

    def test_assign_face_409_without_face_tables(self, client):
        r = client.post("/api/faces/1/person", data={"person_id": "2"})
        assert r.status_code == 409

    def test_assign_face_flows(self, client):
        import server

        server._backend.has_face_tables.return_value = True
        server._backend.create_person.return_value = 7
        try:
            # Create person directly.
            r = client.post("/api/persons", data={"name": "Alice"})
            assert r.status_code == 200 and r.json()["person_id"] == 7

            # Assign by name → creates then assigns.
            r = client.post("/api/faces/3/person", data={"name": "Bob"})
            assert r.status_code == 200 and r.json()["person_id"] == 7
            server._backend.set_face_person.assert_called_with(3, 7)

            # Unknown face/person → 404.
            server._backend.set_face_person.side_effect = ValueError("face 3 not found")
            r = client.post("/api/faces/3/person", data={"person_id": "9"})
            assert r.status_code == 404
        finally:
            server._backend.has_face_tables.return_value = False
            server._backend.set_face_person.side_effect = None

    def test_corrections_reach_the_backend(self, client):
        import server

        backend = server._backend
        backend.has_face_tables.return_value = True
        backend.add_person_media.return_value = 2
        backend.remove_person_media.return_value = 1
        try:
            # "Not this person" on one face.
            r = client.post("/api/faces/3/reject")
            assert r.status_code == 200, r.text
            backend.set_face_person.assert_called_with(3, None)

            # Mark a person on media where no face was found, and take media away.
            r = client.post("/api/persons/7/media/add", json={"media_ids": [11, 12]})
            assert r.status_code == 200 and r.json()["count"] == 2
            backend.add_person_media.assert_called_with(7, [11, 12])
            r = client.post("/api/persons/7/media/remove", json={"media_ids": [11]})
            assert r.status_code == 200 and r.json()["count"] == 1
            backend.remove_person_media.assert_called_with(7, [11])

            backend.add_person_media.side_effect = ValueError("person 9 not found")
            assert client.post("/api/persons/9/media/add", json={"media_ids": [1]}).status_code == 404
            assert client.post("/api/persons/7/media/add", json={"ids": [1]}).status_code == 422
        finally:
            backend.has_face_tables.return_value = False
            backend.add_person_media.side_effect = None

    def test_corrections_409_without_face_tables(self, client):
        assert client.post("/api/faces/3/reject").status_code == 409
        assert client.post("/api/persons/7/media/add", json={"media_ids": [1]}).status_code == 409
        assert client.post("/api/persons/7/media/remove", json={"media_ids": [1]}).status_code == 409

    def test_records_include_persons_key(self, client):
        r = client.get("/api/records?page=1&per_page=12")
        assert r.status_code == 200
        for record in r.json()["records"]:
            assert "persons" in record

    def test_records_include_thumb_hash_key(self, client):
        # The gallery paints this before the thumbnail request finishes, so the
        # key must always be present — clients must not have to probe for it.
        r = client.get("/api/records?page=1&per_page=12")
        assert r.status_code == 200
        for record in r.json()["records"]:
            assert "thumb_hash" in record


class TestTrashValidation:
    def test_trash_needs_db_ids(self, client):
        r = client.post("/api/trash")
        assert r.status_code == 422


# ── Integration tests (require TEST_DB) ────────────────────────────────────────


@pytest.mark.skipif(
    not os.environ.get("TEST_DB") or not Path(os.environ.get("TEST_DB", "")).exists(),
    reason="TEST_DB not set",
)
class TestWithDatabase:
    @pytest.fixture(scope="class")
    def db_client(self):
        import server
        from core.search.backend import create_backend

        db = os.environ["TEST_DB"]
        # Load the CLIP model only when explicitly asked (it's slow / needs GPU), so the
        # plain TEST_DB run stays fast. With it, the text-search test also exercises.
        load_model = os.environ.get("IRIS_RUN_MODEL_TESTS") == "1"
        server._backend = create_backend(db_path=db, media_root="media", load_model=load_model)
        yield ASGITestClient(server.app)

    def test_info_total(self, db_client):
        r = db_client.get("/api/info")
        assert r.status_code == 200
        assert r.json()["total_records"] > 0

    def test_records_pagination(self, db_client):
        r = db_client.get("/api/records?page=1&per_page=12")
        assert r.status_code == 200
        d = r.json()
        assert d["total"] > 0
        assert len(d["records"]) > 0

    def test_records_media_type_image(self, db_client):
        r = db_client.get("/api/records?page=1&per_page=12&media_type=image")
        assert r.status_code == 200
        for rec in r.json()["records"]:
            assert rec["media_type"] == "image"

    def test_records_media_type_video(self, db_client):
        r = db_client.get("/api/records?page=1&per_page=12&media_type=video")
        assert r.status_code == 200
        for rec in r.json()["records"]:
            assert rec["media_type"] == "video"

    def test_search_text(self, db_client):
        import server

        # Text search has to encode the query with CLIP; the DB fixture loads no model
        # (so the cheap DB tests stay fast). Skip unless a model is actually loaded.
        if getattr(server._backend.engine, "model", None) is None:
            pytest.skip("modelo não carregado (use IRIS_RUN_MODEL_TESTS=1 / load_model=True)")
        r = db_client.get("/api/search?q=test&top_k=5")
        assert r.status_code == 200
        data = r.json()
        assert "results" in data
        for rec in data["results"]:
            assert "score" in rec

    def test_record_detail(self, db_client):
        r = db_client.get("/api/records?page=1&per_page=12")
        recs = r.json()["records"]
        if recs:
            idx = recs[0]["index"]
            r2 = db_client.get(f"/api/records/{idx}")
            assert r2.status_code == 200
            assert "collections" in r2.json()

    def test_collections_list(self, db_client):
        r = db_client.get("/api/collections")
        assert r.status_code == 200
        assert "collections" in r.json()

    def test_collection_members(self, db_client):
        r = db_client.get("/api/collections")
        cols = r.json().get("collections", [])
        if cols:
            col_id = cols[0]["id"]
            r2 = db_client.get(f"/api/collections/{col_id}/members")
            assert r2.status_code == 200
            data = r2.json()
            assert "db_ids" in data
            assert "records" in data
            for rec in data["records"]:
                assert "thumbnail_url" in rec

    def test_duplicates(self, db_client):
        r = db_client.get("/api/duplicates?threshold=0.985&max_neighbors=5")
        assert r.status_code == 200

    def test_thumbnail_served(self, db_client):
        r = db_client.get("/api/records?page=1&per_page=12")
        for rec in r.json()["records"]:
            if rec["thumbnail_url"]:
                r2 = db_client.get(rec["thumbnail_url"])
                assert r2.status_code == 200
                assert r2.headers["content-type"] == "image/jpeg"
                break


# ── Regression: launching on a brand-new DB ──────────────────────────────────


class TestFreshDatabaseBoot:
    """Regression for the boot bug where launching the server on a fresh DB left
    it without a `media` table, crashing the engine on the *next* start.

    Fast and model-free: exercises the real backend-open path (_reload_backend ->
    init_db) plus the HTTP stack, with no CLIP/network involved.
    """

    @pytest.fixture
    def restore_server_state(self):
        import server

        saved_backend = server._backend
        saved_config = dict(server._active_config)
        yield server
        server._backend = saved_backend
        server._active_config.clear()
        server._active_config.update(saved_config)

    def test_fresh_db_boot_is_idempotent(self, tmp_path, restore_server_state):
        server = restore_server_state
        db = tmp_path / "fresh.db"
        cfg = {
            "db_path": str(db),
            "media_root": str(tmp_path),
            "model_name": server.DEFAULT_MODEL,
            "load_model": False,
        }

        # First launch on a DB that does not exist yet.
        server._reload_backend(cfg)
        assert db.exists(), "opening the backend should create the DB file"

        # The core schema must be created — this is exactly what the bug missed.
        tables = {
            row[0]
            for row in sqlite3.connect(db).execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "media" in tables
        assert "collections" in tables
        assert "concepts" in tables
        assert "faces" in tables
        assert "persons" in tables

        # Second launch on the now-existing file must NOT crash (the original bug).
        backend = server._reload_backend(cfg)
        assert backend.get_total_records() == 0

        # And the full HTTP stack must work on the fresh catalog.
        http = ASGITestClient(server.app)
        for endpoint in ("/api/records", "/api/collections", "/api/concepts", "/api/persons"):
            assert http.get(endpoint).status_code == 200, endpoint
