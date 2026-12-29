"""AI processing as the interface shows it: the administrator's view and each account's choice.

The administrator sees where AI runs, the processing computers and what each
did, how much is waiting per account (counts only) and a model change in
progress; the settings themselves are saved through /api/admin/settings. Every
account decides whether its own photos are processed, and can erase what AI
already derived from them.
"""
from __future__ import annotations

import sqlite3
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from core.accounts.users_db import (
    get_device,
    list_users,
    set_device_ai_paused,
    set_user_ai_enabled,
    set_user_ai_paused,
    set_user_annotation_language,
    user_ai_enabled,
    user_ai_paused,
    user_annotation_language,
)
from core.ai import ai_jobs, ai_steps, model_migration
from core.catalog import catalog_changes, catalog_table
from core.instance import instance_settings
from core.search import annotation_languages, phrase_index, text_index

router = APIRouter(tags=["ai-settings"])


def _user(request: Request):
    user = getattr(request.state, "iris_user", None)
    if user is None:
        raise HTTPException(401, "Autenticação necessária")
    return user


def _library_counts(user) -> dict:
    target = model_migration.migration_target(user.db_path, user.model_name)
    try:
        conn = catalog_table.connect_read_only(user.db_path, timeout=10)
    except sqlite3.OperationalError:
        return {"items": 0, "without_ai": 0, "migrated": 0}
    try:
        counted = catalog_changes.item_counts(conn)
        if counted is not None:
            items, without = counted[0], counted[0] - counted[1]
        else:  # a catalogue not opened since the counters came
            items = conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]
            without = conn.execute(
                "SELECT COUNT(*) FROM media m WHERE NOT EXISTS (SELECT 1 FROM media_vectors v"
                " WHERE v.media_id = m.id AND length(v.embedding) > 0)"
            ).fetchone()[0]
        migrated = 0
        if target:
            try:
                migrated = conn.execute(
                    "SELECT COUNT(*) FROM embedding_next WHERE model_name = ?", (target,)
                ).fetchone()[0]
            except sqlite3.OperationalError:
                migrated = 0
        try:
            failed = conn.execute(
                "SELECT COUNT(*) FROM ai_jobs WHERE attempts >= ?", (ai_jobs.MAX_ATTEMPTS,)
            ).fetchone()[0]
        except sqlite3.OperationalError:  # no table: nothing was ever handed out
            failed = 0
        return {"items": items, "without_ai": without, "migrated": migrated, "failed": failed,
                "model": model_migration.library_model(user.db_path, user.model_name)}
    except sqlite3.OperationalError:
        return {"items": 0, "without_ai": 0, "migrated": 0}
    finally:
        conn.close()


def _workers(request: Request) -> list[dict]:
    """Processing computers (devices signed in by the AI worker) and what they did."""
    path = request.app.state.users_db_path
    activity = request.app.state.__dict__.get("ai_worker_activity", {})
    conn = sqlite3.connect(path, timeout=10)
    try:
        rows = conn.execute(
            """SELECT d.id, d.name, d.last_seen_at, u.username, d.ai_paused_at FROM devices d
               JOIN users u ON u.id = d.user_id
               WHERE d.platform = 'ai-worker' AND d.revoked_at IS NULL
               ORDER BY d.last_seen_at DESC"""
        ).fetchall()
    finally:
        conn.close()
    now = time.time()
    workers = []
    for device_id, name, last_seen_at, username, paused_at in rows:
        entry = activity.get(device_id, {})
        hours = max((now - entry.get("since", now)) / 3600, 1 / 60)
        workers.append({
            "id": device_id, "name": name, "account": username,
            "last_seen_at": last_seen_at,
            "active": bool(entry) and now - entry.get("last_seen", 0) < 15 * 60,
            "done": entry.get("done", 0), "failed": entry.get("failed", 0),
            "per_hour": round(entry.get("done", 0) / hours) if entry else 0,
            "paused": bool(paused_at),
        })
    return workers


def _processing_now(request: Request) -> dict:
    """Who processes now (ADR 0003): computers connected and accepting, the server's own work."""
    dispatcher = getattr(request.app.state, "ai_dispatch", None)
    fallback = getattr(request.app.state, "ai_fallback", None)
    seen = dispatcher.describe() if dispatcher is not None else {"connected": [], "accepting": []}
    return {
        "connected": len(seen["connected"]),
        "accepting": len(seen["accepting"]),
        "server_working": bool(fallback is not None and fallback.current),
        "server_done": fallback.totals.stored if fallback is not None else 0,
    }


@router.get("/api/admin/ai")
async def admin_ai(request: Request):
    actor = _user(request)
    if not actor.is_admin:
        raise HTTPException(403, "Apenas administradores alteram a instalação")

    def build():
        path = request.app.state.users_db_path
        settings = instance_settings.ai_settings(path)
        accounts = []
        for user in list_users(path):
            counts = _library_counts(user)
            accounts.append({"username": user.username, "display_name": user.display_name,
                             "ai_enabled": user_ai_enabled(path, user.id),
                             "model": model_migration.library_model(user.db_path, user.model_name),
                             **counts})
        return {
            "mode": settings.mode,
            "paused": settings.paused,
            "florence_ocr": settings.florence_ocr,
            "model_next": settings.model_next,
            "models_next": list(instance_settings.AI_NEXT_MODELS),
            "server_can_process": bool(request.app.state.load_model),
            "accounts": accounts,
            "workers": _workers(request),
            "processing": _processing_now(request),
            "search_model": _search_model_state(request),
        }

    return await run_in_threadpool(build)


def _search_model_state(request: Request) -> dict:
    """What of the search model is in this server's memory now (core/model_host,
    set by the server as ``app.state.search_models``)."""
    models = request.app.state.search_models
    return {
        "available": bool(request.app.state.load_model),
        "mode": models.policy().mode,
        "loaded": models.status(),
        "memory_short": models.memory_is_short(),
    }


class MyAiIn(BaseModel):
    enabled: bool


class AnnotationLanguageIn(BaseModel):
    language: str
    # "chosen" in the settings; "interface" when the browser reports its language.
    source: str = "chosen"


def _annotation_state(request: Request, user) -> dict:
    """The language this account's annotations go into, and how far the translation is."""
    path = request.app.state.users_db_path
    language, source = user_annotation_language(path, user.id)
    translator = instance_settings.ai_settings(path).annotation_translator
    synonyms = instance_settings.ai_settings(path).annotation_synonyms == "on"
    pending = translated = 0
    phrases_done = phrases_pending = 0
    try:
        conn = sqlite3.connect(f"file:{user.db_path}?mode=ro", uri=True, timeout=10)
    except sqlite3.OperationalError:
        conn = None
    if conn is not None:
        try:
            pending = text_index.pending(conn)
            translated = text_index.translated(conn, language)
            if synonyms:
                phrases_done, phrases_pending = phrase_index.progress(conn)
        finally:
            conn.close()
    return {
        "language": language, "source": source, "translator": translator,
        "languages": annotation_languages.languages(translator),
        "available": bool(request.app.state.load_model),
        "pending": pending, "translated": translated,
        "synonyms": {"on": synonyms, "done": phrases_done, "pending": phrases_pending},
    }


def _my_state(request: Request, user) -> dict:
    path = request.app.state.users_db_path
    settings = instance_settings.ai_settings(path)
    return {"enabled": user_ai_enabled(path, user.id), "mode": settings.mode,
            "paused": user_ai_paused(path, user.id), "instance_paused": settings.paused,
            "member_workers": settings.member_workers, "faces": _faces_allowed(user),
            "annotations": _annotation_state(request, user),
            **_library_counts(user)}


def _faces_allowed(user) -> bool:
    from core.features.faces import faces_allowed

    try:
        conn = sqlite3.connect(f"file:{user.db_path}?mode=ro", uri=True, timeout=10)
    except sqlite3.OperationalError:
        return True
    try:
        return faces_allowed(conn)
    finally:
        conn.close()


@router.get("/api/me/ai")
async def my_ai(request: Request):
    user = _user(request)
    return await run_in_threadpool(_my_state, request, user)


@router.put("/api/me/ai")
async def set_my_ai(request: Request, body: MyAiIn):
    user = _user(request)
    await run_in_threadpool(set_user_ai_enabled, request.app.state.users_db_path, user.id, body.enabled)
    return await run_in_threadpool(_my_state, request, user)


@router.put("/api/me/ai/annotation-language")
async def set_my_annotation_language(request: Request, body: AnnotationLanguageIn):
    """Choose the language this account's annotations are translated into ("off": keep English)."""
    user = _user(request)
    path = request.app.state.users_db_path
    if body.source not in ("chosen", "interface"):
        raise HTTPException(422, "Unknown source")
    translator = instance_settings.ai_settings(path).annotation_translator
    allowed = {annotation_languages.OFF, annotation_languages.SOURCE_LANGUAGE,
               *annotation_languages.languages(translator)}
    if body.language not in allowed:
        raise HTTPException(422, "The translator does not write this language")

    def run() -> None:
        current, source = user_annotation_language(path, user.id)
        # The interface's language does not override one the account chose.
        if body.source == "interface" and source == "chosen":
            return
        set_user_annotation_language(path, user.id, body.language, body.source)
        if body.language == current:
            return
        conn = sqlite3.connect(user.db_path, timeout=30)
        try:
            with conn:
                text_index.enqueue_all(conn)
        except sqlite3.OperationalError:
            pass  # a catalogue without the queue yet gets it, full, when it opens
        finally:
            conn.close()

    await run_in_threadpool(run)
    runner = getattr(request.app.state, "translation", None)
    if runner is not None:
        runner.wake()
    return await run_in_threadpool(_my_state, request, user)


@router.post("/api/me/ai/forget")
async def forget_my_ai(request: Request):
    """Erase what AI derived from this account's photos (the photos stay)."""
    user = _user(request)

    def run() -> int:
        conn = sqlite3.connect(user.db_path, timeout=30)
        try:
            forgotten = ai_jobs.forget(conn)
        finally:
            conn.close()
        ai_jobs.rebuild_vector_indices(user.db_path)
        return forgotten

    forgotten = await run_in_threadpool(run)
    registry = getattr(request.app.state, "backend_registry", None)
    if registry is not None:
        registry.refresh(user.id)
    return {"ok": True, "forgotten": forgotten, **await run_in_threadpool(_my_state, request, user)}


@router.post("/api/admin/ai/workers/{device_id}/forget")
async def forget_worker_results(request: Request, device_id: str):
    """Erase the AI data one processing computer wrote, in every library.

    For a worker the administrator no longer trusts: the items it processed
    become pending and are processed again. Revoking the device, so it stops
    working, is done in the device list.
    """
    actor = _user(request)
    if not actor.is_admin:
        raise HTTPException(403, "Apenas administradores alteram a instalação")

    def run(user) -> int:
        from core.features import faces

        conn = sqlite3.connect(user.db_path, timeout=30)
        try:
            cleared = ai_jobs.forget_device(conn, device_id)
            if cleared and faces.has_face_tables(conn):
                # People left without faces disappear; the others keep theirs.
                faces.cluster_faces(conn)
        finally:
            conn.close()
        if cleared:
            ai_jobs.rebuild_vector_indices(user.db_path)
        return cleared

    registry = getattr(request.app.state, "backend_registry", None)
    total = 0
    for user in await run_in_threadpool(list_users, request.app.state.users_db_path):
        cleared = await run_in_threadpool(run, user)
        if cleared and registry is not None:
            registry.refresh(user.id)
        total += cleared
    return {"ok": True, "cleared": total}


def _ask_again(user, operation):
    conn = sqlite3.connect(user.db_path, timeout=30)
    try:
        ai_jobs.ensure_table(conn)
        return operation(conn)
    finally:
        conn.close()


@router.post("/api/me/ai/items/{db_id}/redo")
async def redo_my_item(request: Request, db_id: int):
    """Analyse one of this account's items again, ahead of other pending work.

    Its current data stays (and stays searchable) until the new result
    arrives; faces linked to a named person are kept (core/ai/ai_jobs.py).
    """
    user = _user(request)

    def run(conn) -> bool:
        if conn.execute("SELECT 1 FROM media WHERE id = ?", (db_id,)).fetchone() is None:
            return False
        ai_steps.request(conn, ai_steps.FULL, [db_id], priority=ai_steps.PRIORITY_ITEM)
        ai_steps.request(conn, ai_steps.FACES, [db_id], priority=ai_steps.PRIORITY_ITEM)
        # One that failed every attempt would otherwise never be offered again.
        ai_jobs.forget_failures(conn, db_id)
        return True

    if not await run_in_threadpool(_ask_again, user, run):
        raise HTTPException(404, "Item não encontrado")
    return {"ok": True}


@router.post("/api/me/ai/faces/redo")
async def redo_my_faces(request: Request):
    """Look for faces again in every photo and video of this account.

    After other pending work. Names given to people are kept: their faces stay,
    and faces found again join them.
    """
    user = _user(request)

    def run(conn) -> int:
        asked = ai_steps.request(conn, ai_steps.FACES, None, priority=ai_steps.PRIORITY_LIBRARY)
        ai_jobs.forget_failures(conn)
        return asked

    count = await run_in_threadpool(_ask_again, user, run)
    return {"ok": True, "items": count}


class PauseIn(BaseModel):
    paused: bool


@router.put("/api/me/ai/pause")
async def pause_my_ai(request: Request, body: PauseIn):
    """Pause or resume the processing of this account's photos; nothing is erased."""
    user = _user(request)
    await run_in_threadpool(set_user_ai_paused, request.app.state.users_db_path, user.id, body.paused)
    return await run_in_threadpool(_my_state, request, user)


@router.get("/api/me/ai/workers")
async def my_workers(request: Request):
    """This account's own processing computers, and whether the instance accepts their work."""
    user = _user(request)
    path = request.app.state.users_db_path
    activity = request.app.state.__dict__.get("ai_worker_activity", {})

    def build():
        conn = sqlite3.connect(path, timeout=10)
        try:
            rows = conn.execute(
                """SELECT id, name, last_seen_at, ai_paused_at FROM devices
                   WHERE user_id = ? AND platform = 'ai-worker' AND revoked_at IS NULL
                   ORDER BY last_seen_at DESC""",
                (user.id,),
            ).fetchall()
        finally:
            conn.close()
        now = time.time()
        return {
            "accepted": instance_settings.ai_settings(path).member_workers,
            "workers": [
                {"id": device_id, "name": name, "last_seen_at": last_seen_at, "paused": bool(paused_at),
                 "active": now - activity.get(device_id, {}).get("last_seen", 0) < 15 * 60,
                 "done": activity.get(device_id, {}).get("done", 0)}
                for device_id, name, last_seen_at, paused_at in rows
            ],
        }

    return await run_in_threadpool(build)


@router.post("/api/me/ai/workers/{device_id}/pause")
async def pause_my_worker(request: Request, device_id: str, body: PauseIn):
    """Pause or resume one of this account's own processing computers."""
    user = _user(request)
    path = request.app.state.users_db_path
    device = await run_in_threadpool(get_device, path, device_id)
    if device is None or device.user_id != user.id:
        raise HTTPException(404, "Computador não encontrado")
    await run_in_threadpool(set_device_ai_paused, path, device_id, body.paused)
    return {"ok": True, "paused": body.paused}


@router.post("/api/admin/ai/workers/{device_id}/pause")
async def pause_worker(request: Request, device_id: str, body: PauseIn):
    """Pause or resume any processing computer of the instance."""
    actor = _user(request)
    if not actor.is_admin:
        raise HTTPException(403, "Apenas administradores alteram a instalação")
    if not await run_in_threadpool(set_device_ai_paused, request.app.state.users_db_path, device_id, body.paused):
        raise HTTPException(404, "Computador não encontrado")
    return {"ok": True, "paused": body.paused}


def _admin(request: Request):
    actor = _user(request)
    if not actor.is_admin:
        raise HTTPException(403, "Apenas administradores alteram a instalação")
    return actor


def _wake_processing(request: Request) -> None:
    """Items became pending again: let waiting workers claim them now."""
    dispatcher = getattr(request.app.state, "ai_dispatch", None)
    if dispatcher is not None:
        dispatcher.notify()


@router.post("/api/admin/ai/migration/finish")
async def finish_migration(request: Request):
    """Switch every library still moving to the new model with what it has.

    For a move stuck short of the end (files gone, items that failed every
    attempt): the items left behind are processed again with the new model.
    A library whose account turned AI off is left moving, since nothing would
    process those items again.
    """
    _admin(request)
    path = request.app.state.users_db_path

    def run(user) -> bool:
        target = model_migration.migration_target(user.db_path, user.model_name)
        if not target or not user_ai_enabled(path, user.id):
            return False
        conn = sqlite3.connect(user.db_path, timeout=30)
        try:
            ai_jobs.ensure_table(conn)
            switched = model_migration.complete_if_ready(conn, target, force=True)
        finally:
            conn.close()
        if switched:
            ai_jobs.rebuild_vector_indices(user.db_path)
        return switched

    registry = getattr(request.app.state, "backend_registry", None)
    switched = 0
    for user in await run_in_threadpool(list_users, path):
        if await run_in_threadpool(run, user):
            switched += 1
            if registry is not None:
                registry.refresh(user.id)
    if switched:
        _wake_processing(request)
    return {"ok": True, "switched": switched}


@router.post("/api/admin/ai/failed/retry")
async def retry_failed(request: Request):
    """Offer again, in every library, the items that failed every attempt."""
    _admin(request)

    def run(user) -> int:
        conn = sqlite3.connect(user.db_path, timeout=30)
        try:
            ai_jobs.ensure_table(conn)
            return ai_jobs.retry_failed(conn)
        finally:
            conn.close()

    total = 0
    for user in await run_in_threadpool(list_users, request.app.state.users_db_path):
        total += await run_in_threadpool(run, user)
    if total:
        _wake_processing(request)
    return {"ok": True, "retried": total}


@router.post("/api/admin/ai/search-model/unload")
async def unload_search_model(request: Request):
    """Give the search model's memory back now; the next search loads what it needs."""
    _admin(request)
    dropped = await run_in_threadpool(request.app.state.search_models.unload_all)
    return {"ok": True, "unloaded": dropped, "search_model": _search_model_state(request)}


class FacesIn(BaseModel):
    enabled: bool
    #: When turning grouping off, also erase the faces and people found so far.
    erase: bool = False


@router.put("/api/me/ai/faces")
async def set_my_faces(request: Request, body: FacesIn):
    """Turn face grouping on or off for this account's photos (on by default).

    Off, faces are not looked for or grouped; with ``erase`` the faces and
    people found so far go too. On again, photos are looked at anew.
    """
    user = _user(request)

    def run() -> int:
        from core.features import faces

        conn = sqlite3.connect(user.db_path, timeout=30)
        try:
            faces.set_faces_allowed(conn, body.enabled)
            return faces.erase_faces(conn) if body.erase and not body.enabled else 0
        finally:
            conn.close()

    erased = await run_in_threadpool(run)
    registry = getattr(request.app.state, "backend_registry", None)
    if erased and registry is not None:
        registry.refresh(user.id)
    return {"ok": True, "erased": erased, **await run_in_threadpool(_my_state, request, user)}
