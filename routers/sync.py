"""HTTP adapters for authenticated device synchronization workflows."""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from starlette.concurrency import run_in_threadpool

from core.accounts.users_db import get_device, list_devices, revoke_device
from core.catalog import catalog_table
from core.sync import desktop_agents
from core.sync.sync_db import changes_after, folder_covers
from core.sync.sync_upload_service import SyncUploadError, SyncUploadService

router = APIRouter(prefix="/api/sync", tags=["sync"])
logger = logging.getLogger("iris")


def _user(request: Request):
    user = getattr(request.state, "iris_user", None)
    if user is None:
        raise HTTPException(401, "Autenticação necessária")
    return user


def _upload_service(request: Request) -> SyncUploadService:
    service = getattr(request.app.state, "sync_upload_service", None)
    if service is None:
        # Keeps router use in small test/development apps independent of the
        # full server factory; production wires the service at app creation.
        service = SyncUploadService()
        request.app.state.sync_upload_service = service
    return service


def _log_sync_phase(request: Request, phase: str, started: float, **fields: int | str | bool) -> None:
    """Log aggregate timings without filenames, paths, or upload IDs."""
    phase_ms = round((time.perf_counter() - started) * 1000, 1)
    request_id = getattr(request.state, "request_id", None)
    logger.info(
        "sync_phase_completed phase=%s request_id=%s phase_ms=%.1f fields=%s",
        phase,
        request_id or "-",
        phase_ms,
        " ".join(f"{key}={value}" for key, value in fields.items()),
        extra={
            "event": "sync_phase_completed",
            "request_id": request_id,
            "user_id": getattr(getattr(request.state, "iris_user", None), "id", None),
            "phase": phase,
            "phase_ms": phase_ms,
            **fields,
        },
    )


def _raise_http(exc: SyncUploadError) -> None:
    raise HTTPException(exc.status_code, exc.detail) from exc


def _device_payload(device, current_id: str | None) -> dict:
    return {
        "id": device.id, "name": device.name, "platform": device.platform,
        "revoked": bool(device.revoked_at), "last_seen_at": device.last_seen_at,
        "current": device.id == current_id,
    }


def _connection(request: Request):
    """Open the authenticated user's sync database for read-only route work."""
    return _upload_service(request).open_connection(_user(request))


@router.get("/devices")
async def devices(request: Request):
    user = _user(request)
    current = getattr(request.state, "iris_device_id", None)
    return {"devices": [
        _device_payload(device, current)
        for device in list_devices(request.app.state.users_db_path, user.id)
        if not device.revoked_at
    ]}


@router.delete("/devices/{device_id}")
async def revoke(request: Request, device_id: str):
    user = _user(request)
    if not revoke_device(request.app.state.users_db_path, user.id, device_id):
        raise HTTPException(404, "Dispositivo não encontrado")
    return {"ok": True}


@router.get("/changes")
async def changes(request: Request, cursor: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=1000)):
    def read() -> tuple[list, int]:
        with closing(_connection(request)) as conn:
            latest = conn.execute("SELECT COALESCE(MAX(sequence), 0) FROM sync_changes").fetchone()[0]
            return changes_after(conn, cursor, limit), int(latest)

    # SQLite blocks; off the event loop, so other requests keep moving.
    rows, latest = await run_in_threadpool(read)
    if cursor > latest:
        # The device is ahead of this feed: a power loss undid the last
        # changes (recovery records them again) or the database was restored.
        # Send it back to the feed's end; the app stores this next_cursor.
        return {"changes": [], "next_cursor": latest, "has_more": False, "reset": True}
    return {"changes": rows, "next_cursor": rows[-1]["cursor"] if rows else cursor, "has_more": len(rows) == limit}


@router.post("/uploads")
async def start_upload(request: Request):
    device_id = getattr(request.state, "iris_device_id", None)
    if not device_id:
        raise HTTPException(403, "Use uma sessão de dispositivo para sincronizar mídia")
    payload = await request.json()
    try:
        return await run_in_threadpool(
            _upload_service(request).reserve_upload,
            _user(request), device_id, request.app.state.account_quota_bytes, payload,
        )
    except SyncUploadError as exc:
        _raise_http(exc)


@router.post("/uploads/batch")
async def start_upload_batch(request: Request):
    """Reserve independent resumable uploads in one authenticated round trip."""
    user = _user(request)
    device_id = getattr(request.state, "iris_device_id", None)
    if not device_id:
        raise HTTPException(403, "Use uma sessão de dispositivo para sincronizar mídia")
    try:
        payload = await request.json()
        return await run_in_threadpool(
            _upload_service(request).reserve_upload_batch,
            user, device_id, request.app.state.account_quota_bytes, payload,
        )
    except SyncUploadError as exc:
        _raise_http(exc)


@router.get("/uploads/{upload_id}")
async def upload_status(request: Request, upload_id: str):
    try:
        return await run_in_threadpool(
            _upload_service(request).upload_status,
            _user(request), getattr(request.state, "iris_device_id", None), upload_id,
        )
    except SyncUploadError as exc:
        _raise_http(exc)


@router.put("/uploads/{upload_id}")
async def upload_chunk(request: Request, upload_id: str, offset: int = Query(..., ge=0)):
    user = _user(request)
    try:
        return await _upload_service(request).receive_chunk(
            user,
            getattr(request.state, "iris_device_id", None),
            upload_id,
            offset,
            int(request.headers.get("content-length", "0") or 0),
            request.stream(),
            lambda phase, started, **fields: _log_sync_phase(request, phase, started, **fields),
        )
    except SyncUploadError as exc:
        _raise_http(exc)


KNOWN_HASHES_MAX = 1000
_HEX = frozenset("0123456789abcdef")


@router.post("/known")
async def known(request: Request):
    """Which of these contents the library already holds.

    A phone uses it to tell its copies of items already in Iris from new ones
    without reserving or sending anything, including items in folders it does
    not back up. The body is ``{"sha256": [...]}``; the answer lists the
    hashes found, so it says nothing about anything the phone did not hash.
    """
    _user(request)
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(400, "JSON inválido") from None
    hashes = payload.get("sha256") if isinstance(payload, dict) else None
    if not isinstance(hashes, list) or len(hashes) > KNOWN_HASHES_MAX:
        raise HTTPException(400, f"Envie até {KNOWN_HASHES_MAX} hashes em sha256")
    wanted = sorted({
        value.lower() for value in hashes
        if isinstance(value, str) and len(value) == 64 and set(value.lower()) <= _HEX
    })
    if not wanted:
        return {"known": []}

    def read() -> list[str]:
        with closing(_connection(request)) as conn:
            placeholders = ",".join("?" * len(wanted))
            rows = conn.execute(
                f"SELECT DISTINCT content_hash FROM media WHERE content_hash IN ({placeholders})", wanted
            ).fetchall()
            return sorted(row[0] for row in rows)

    return {"known": await run_in_threadpool(read)}


KNOWN_SIZES_MAX = 20000


def held_sizes(conn: sqlite3.Connection, wanted: set[int]) -> dict:
    """Which of ``wanted`` some hashed content has, and whether that answer is complete.

    Both questions go through the file_size index: a lookup per asked size,
    and two ranges for content without a size. The pass over the whole
    library this replaced ran once per batch a phone sent.
    """
    hashed = "content_hash IS NOT NULL AND content_hash != ''"
    unsized = conn.execute(
        f"SELECT 1 FROM media WHERE file_size IS NULL AND {hashed} "  # noqa: S608
        f"UNION ALL SELECT 1 FROM media WHERE file_size <= 0 AND {hashed} LIMIT 1"
    ).fetchone()
    held: set[int] = set()
    if wanted:
        held = {
            int(row[0]) for row in conn.execute(
                "SELECT j.value FROM json_each(?) j WHERE EXISTS ("
                f"SELECT 1 FROM media m WHERE m.file_size = j.value AND {hashed})",  # noqa: S608
                (json.dumps(sorted(wanted)),),
            )
        }
    return {"known": sorted(held), "complete": unsized is None}


@router.post("/known-sizes")
async def known_sizes(request: Request):
    """Which of these file sizes some content of the library has.

    A file can only be known (see ``/known``) if the library holds content of
    its exact size, so a phone hashes only the files whose size is answered
    here and skips reading the rest. The body is ``{"sizes": [...]}``; the
    answer lists the sizes found, and ``complete`` is false while some content
    has a hash but no recorded size, in which case nothing can be skipped.
    """
    _user(request)
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(400, "JSON inválido") from None
    sizes = payload.get("sizes") if isinstance(payload, dict) else None
    if not isinstance(sizes, list) or len(sizes) > KNOWN_SIZES_MAX:
        raise HTTPException(400, f"Envie até {KNOWN_SIZES_MAX} tamanhos em sizes")
    wanted = {value for value in sizes if type(value) is int and value > 0}

    def read() -> dict:
        with closing(_connection(request)) as conn:
            return held_sizes(conn, wanted)

    return await run_in_threadpool(read)


@router.get("/ingest/limits")
async def ingest_limits(request: Request):
    """How many photos and bytes one batch may carry now."""
    _user(request)
    return _upload_service(request).ingest_limits()


@router.post("/ingest")
async def ingest(request: Request):
    """Receive and finish a batch of small reserved uploads in one request.

    The body is the files back to back; ``X-Iris-Ingest`` lists them in order
    as ``upload_id:size`` pairs separated by commas. Each upload gets its own
    result, as from ``complete-batch``.
    """
    user = _user(request)
    try:
        return await _upload_service(request).ingest_pipeline.ingest(
            user,
            getattr(request.state, "iris_device_id", None),
            request.headers.get("x-iris-ingest", ""),
            int(request.headers.get("content-length", "0") or 0),
            request.stream(),
            sync_ai_processing=request.app.state.ai_on_server(user),
            load_model=request.app.state.load_model,
            on_finished=_finished_callback(request, user.id),
            log_phase=lambda phase, started, **fields: _log_sync_phase(request, phase, started, **fields),
        )
    except SyncUploadError as exc:
        _raise_http(exc)


def _finished_callback(request: Request, user_id: int):
    # Rebuilt in the background: the gallery keeps answering while a phone
    # syncs, and the uploads of one batch share a single rebuild.
    return lambda: request.app.state.backend_registry.refresh(user_id)


@router.post("/speedtest")
async def speed_test(request: Request, mode: str = Query("discard", pattern="^(discard|disk)$")):
    """Let a device measure its path to this server with bytes that are never kept."""
    user = _user(request)
    try:
        return await _upload_service(request).receive_speed_test(
            user,
            getattr(request.state, "iris_device_id", None),
            write_to_disk=mode == "disk",
            content_length=int(request.headers.get("content-length", "0") or 0),
            stream=request.stream(),
        )
    except SyncUploadError as exc:
        _raise_http(exc)


@router.post("/uploads/{upload_id}/complete")
async def complete_upload(request: Request, upload_id: str):
    user = _user(request)
    device_id = getattr(request.state, "iris_device_id", None)
    if not device_id:
        raise HTTPException(401, "Autenticação necessária")
    try:
        return await _upload_service(request).complete_upload(
            user,
            device_id,
            upload_id,
            sync_ai_processing=request.app.state.ai_on_server(user),
            load_model=request.app.state.load_model,
            on_finished=_finished_callback(request, user.id),
            log_phase=lambda phase, started, **fields: _log_sync_phase(request, phase, started, **fields),
        )
    except SyncUploadError as exc:
        _raise_http(exc)


@router.post("/uploads/complete-batch")
async def complete_upload_batch(request: Request):
    """Finalize independent uploads without allowing one failure to block siblings."""
    user = _user(request)
    device_id = getattr(request.state, "iris_device_id", None)
    if not device_id:
        raise HTTPException(401, "Autenticação necessária")
    try:
        return await _upload_service(request).complete_upload_batch(
            user,
            device_id,
            await request.json(),
            sync_ai_processing=request.app.state.ai_on_server(user),
            load_model=request.app.state.load_model,
            on_finished=_finished_callback(request, user.id),
            log_phase=lambda phase, started, **fields: _log_sync_phase(request, phase, started, **fields),
        )
    except SyncUploadError as exc:
        _raise_http(exc)


# ── Computers syncing folders (iris-sync), driven from the web ──────────────


def _users_db(request: Request):
    return request.app.state.users_db_path


def _agent_call(fn, *args):
    try:
        return fn(*args)
    except desktop_agents.AgentNotFound:
        raise HTTPException(404, "Computador não encontrado") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/desktop/check-in")
async def desktop_check_in(request: Request):
    """iris-sync reports in every few seconds and learns what the web asked of it."""
    user = _user(request)
    device_id = getattr(request.state, "iris_device_id", None)
    # Browsers are devices too: only iris-sync and the AI worker check in.
    device = await run_in_threadpool(get_device, _users_db(request), device_id) if device_id else None
    if device is None or device.platform not in ("desktop", "ai-worker"):
        raise HTTPException(403, "Só um computador conectado faz isso")
    role = "sync" if device.platform == "desktop" else "ai"
    try:
        report = await request.json()
    except ValueError:
        raise HTTPException(400, "JSON inválido") from None
    if not isinstance(report, dict):
        raise HTTPException(400, "JSON inválido")
    return await run_in_threadpool(
        _agent_call, desktop_agents.check_in, _users_db(request), user.id, device_id, report, role
    )


@router.get("/desktop/agents")
async def desktop_agents_list(request: Request):
    """This account's computers: online or not, their folders and how the sync goes."""
    user = _user(request)

    def build():
        devices = list_devices(_users_db(request), user.id)
        return {"agents": desktop_agents.agents_of(_users_db(request), user.id, devices)}

    return await run_in_threadpool(build)


def _add_folder_covers(request: Request, user, agents: list[dict]) -> None:
    """Gives each computer's folders the thumbnails of what was last sent from them."""
    thumbnails = getattr(request.app.state, "thumbnails_for_user", None)
    if thumbnails is None or not agents or not getattr(user, "db_path", None):
        return
    try:
        with closing(catalog_table.connect_read_only(user.db_path)) as conn:
            ids = {a["device_id"]: folder_covers(conn, a["device_id"], a["folders"]) for a in agents}
    except sqlite3.Error:
        return
    urls = thumbnails(user, sorted({i for covers in ids.values() for each in covers.values() for i in each}))
    for agent in agents:
        agent["covers"] = {
            folder: [urls[i] for i in each if i in urls]
            for folder, each in ids[agent["device_id"]].items()
        }


@router.get("/desktop/computers")
async def desktop_computers(request: Request):
    """One card per computer: its folder sync and its AI worker together."""
    user = _user(request)

    def build():
        devices = list_devices(_users_db(request), user.id)
        computers = desktop_agents.computers_of(_users_db(request), user.id, devices)
        _add_folder_covers(request, user, [c["sync"] for c in computers if c["sync"]])
        return {"computers": computers, "ai_hours": desktop_agents.AI_HOURS}

    return await run_in_threadpool(build)


@router.put("/desktop/ai/{device_id}")
async def desktop_ai(request: Request, device_id: str):
    """Pause, resume or set the hours of one of this account's AI workers."""
    from core.accounts.users_db import set_device_ai_paused

    user = _user(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "JSON inválido") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON inválido")

    def apply():
        device = get_device(_users_db(request), device_id)
        if device is None or device.user_id != user.id or device.platform != "ai-worker":
            raise desktop_agents.AgentNotFound(device_id)
        if "paused" in body:
            set_device_ai_paused(_users_db(request), device_id, bool(body["paused"]))
        if "hours" in body:
            desktop_agents.set_ai_hours(_users_db(request), user.id, device_id, body["hours"])
        return {"ok": True}

    return await run_in_threadpool(_agent_call, apply)


@router.put("/desktop/agents/{device_id}/folders")
async def desktop_set_folders(request: Request, device_id: str):
    user = _user(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "JSON inválido") from None
    folders = body.get("folders") if isinstance(body, dict) else None
    saved = await run_in_threadpool(
        _agent_call, desktop_agents.set_folders, _users_db(request), user.id, device_id, folders
    )
    return {"folders": saved}


@router.post("/desktop/agents/{device_id}/sync-now")
async def desktop_sync_now(request: Request, device_id: str):
    user = _user(request)
    await run_in_threadpool(_agent_call, desktop_agents.sync_now, _users_db(request), user.id, device_id)
    return {"ok": True}


@router.post("/desktop/agents/{device_id}/browse")
async def desktop_browse(request: Request, device_id: str):
    """Ask the computer to list a folder; read the answer with the GET below."""
    user = _user(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "JSON inválido") from None
    folder = body.get("path", "") if isinstance(body, dict) else None
    request_id = await run_in_threadpool(
        _agent_call, desktop_agents.request_browse, _users_db(request), user.id, device_id, folder
    )
    return {"request_id": request_id}


@router.get("/desktop/agents/{device_id}/browse/{request_id}")
async def desktop_browse_result(request: Request, device_id: str, request_id: str):
    user = _user(request)
    return await run_in_threadpool(
        _agent_call, desktop_agents.browse_result, _users_db(request), user.id, device_id, request_id
    )


_IRIS_SYNC_SCRIPT = Path(__file__).resolve().parents[1] / "desktop" / "iris_sync.py"


@router.get("/desktop/iris-sync.py")
async def desktop_script():
    """iris-sync itself, to install on a computer without a copy of Iris (standard library only)."""
    if not _IRIS_SYNC_SCRIPT.is_file():
        raise HTTPException(404, "iris-sync não está neste servidor")
    return FileResponse(_IRIS_SYNC_SCRIPT, media_type="text/x-python", filename="iris_sync.py")


@router.post("/desktop/installer")
async def desktop_installer(request: Request):
    """A ready installer for this account: iris-sync inside, a one-time code to sign in with.

    The body is ``{"os": "windows"|"linux", "server": <address the browser uses>}``.
    """
    from core.accounts.server_identity import server_identity
    from core.sync import desktop_installer as installer

    user = _user(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "JSON inválido") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON inválido")

    def build():
        code = desktop_agents.create_setup_code(
            _users_db(request), user.id, getattr(request.state, "iris_device_id", None),
        )
        identity = server_identity(Path(request.app.state.data_dir)).short_code
        return installer.build(str(body.get("os") or ""), str(body.get("server") or ""), code, identity)

    try:
        name, text = await run_in_threadpool(build)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    from urllib.parse import quote

    return Response(
        content=text.encode("utf-8"),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}", "Cache-Control": "no-store"},
    )
