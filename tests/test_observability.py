from __future__ import annotations

import json
import logging

from core.instance.observability import JsonFormatter, client_kind, request_path


def test_json_logs_include_operational_fields_without_unrelated_record_data():
    record = logging.LogRecord("iris", logging.INFO, __file__, 1, "completed", (), None)
    record.event = "http_request_completed"
    record.request_id = "abc123"
    record.path = "/api/info"
    record.status_code = 200
    record.device_id = "d-1"
    record.client = "android"
    payload = json.loads(JsonFormatter().format(record))
    assert payload["event"] == "http_request_completed"
    assert payload["device_id"] == "d-1"
    assert payload["client"] == "android"
    assert payload["request_id"] == "abc123"
    assert payload["path"] == "/api/info"
    assert payload["status_code"] == 200


def test_request_path_drops_query_string():
    assert request_path("/api/search?q=private+query") == "/api/search"


def test_json_logs_keep_safe_sync_phase_metrics_but_omit_unapproved_fields():
    record = logging.LogRecord("iris", logging.INFO, __file__, 1, "phase", (), None)
    record.event = "sync_phase_completed"
    record.phase = "chunk_durable"
    record.phase_ms = 12.3
    record.bytes = 1024
    record.item_count = 1
    record.local_path = "/private/photo.jpg"
    payload = json.loads(JsonFormatter().format(record))
    assert payload["phase"] == "chunk_durable"
    assert payload["phase_ms"] == 12.3
    assert payload["bytes"] == 1024
    assert payload["item_count"] == 1
    assert "local_path" not in payload


def test_the_client_is_named_by_its_family_only():
    assert client_kind("okhttp/4.12.0") == "android"
    assert client_kind("Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0") == "browser"
    assert client_kind("Python-urllib/3.13") == "script"
    assert client_kind("SomeTool/1.0") == "other"
    assert client_kind(None) == "none"


def test_access_log_lines_name_the_client():
    import asyncio

    import httpx

    import server

    async def get():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            await client.get("/healthz", headers={"User-Agent": "okhttp/4.12.0"})

    class Collect(logging.Handler):
        def __init__(self):
            super().__init__(logging.INFO)
            self.records: list[logging.LogRecord] = []

        def emit(self, record):
            self.records.append(record)

    collect = Collect()
    server.logger.addHandler(collect)  # the iris logger does not propagate to caplog
    try:
        asyncio.run(get())
    finally:
        server.logger.removeHandler(collect)
    lines = [r for r in collect.records if getattr(r, "event", "") == "http_request_completed"]
    assert lines and lines[-1].client == "android"
