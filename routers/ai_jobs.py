"""HTTP adapter for processing computers (AI workers; see core/ai/ai_jobs.py).

A worker is a device session. An administrator's worker serves every library
whose owner lets their photos be processed (core/ai/ai_policy.py); anyone else's
serves only their own. Work is handed out only while the instance processes AI
on workers. A job id carries the library: ``<user_id>.<media_id>``.

The worker claims a batch, downloads each original, posts a result or a failure
per item, and flushes now and then so the search indices and the people
grouping of the libraries it touched are rebuilt once, not once per photo.

A worker that says ``dispatch=1`` (ADR 0003) may also hold its claim open
(``wait``) and is answered the moment work arrives; it acknowledges each item
once downloaded, sends heartbeats while its models run, and says goodbye when
it stops. Every answer to a claim carries ``dispatch``, so a worker knows this
server understands it; an older one ignores it and works as before. When the
dispatcher takes items back from a worker that went quiet, its late results are
still taken while the item is pending, and are "already done" otherwise.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import sqlite3
import time
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from core.accounts.users_db import get_user_by_id, list_users, user_annotation_language
from core.ai import ai_jobs, ai_policy, model_migration
from core.instance import instance_settings
from core.search.annotation_languages import translates_into

if TYPE_CHECKING:
    from core.search.annotation_translation import Pending, WorkerQueue

router = APIRouter(prefix="/api/ai-jobs", tags=["ai-jobs"])
# Annotations handed out per translation claim, and taken back per result.
MAX_TRANSLATIONS = 256
# Upload sessions whose item is not in the catalogue yet: it will need AI soon.
_INCOMING = ("uploading", "finalizing", "pending_processing", "processing")
_MAX_TRANSLATION_TEXT = 20_000
_rotation = itertools.count()


def _worker(request: Request):
    user = getattr(request.state, "iris_user", None)
    if user is None:
        raise HTTPException(401, "Autenticação necessária")
    device_id = getattr(request.state, "iris_device_id", None)
    if not device_id:
        raise HTTPException(403, "Use uma sessão de dispositivo para processar mídia")
    return user, device_id


def _producer(actor) -> str:
    """Whose claim a result is: the instance's (an administrator's worker) or a member's."""
    return ai_jobs.PRODUCER_INSTANCE if actor.is_admin else ai_jobs.PRODUCER_MEMBER


def _users_db(request: Request):
    return request.app.state.users_db_path


def _libraries(request: Request, actor) -> list:
    """The accounts this worker may process now, by policy and consent."""
    path = _users_db(request)
    candidates = list_users(path) if actor.is_admin else [actor]
    return [user for user in candidates if ai_policy.worker_may_process(path, actor, user)]


def _active_libraries(request: Request, actor, device_id: str) -> tuple[list, str]:
    """The libraries to hand work from now, and why none if paused (ADR 0002, decision 3)."""
    path = _users_db(request)
    reason = ai_policy.worker_pause(path, device_id) or ai_policy.member_worker_block(path, actor)
    if reason:
        return [], reason
    libraries = [user for user in _libraries(request, actor) if not ai_policy.library_paused(path, user)]
    return libraries, ""


def _models(user) -> tuple[str, str]:
    """(model the worker must produce, migration target or "")."""
    target = model_migration.migration_target(user.db_path, user.model_name)
    return target or model_migration.library_model(user.db_path, user.model_name), target


@contextlib.contextmanager
def _library(user):
    conn = sqlite3.connect(user.db_path, timeout=30)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


def _run(user, operation):
    try:
        with _library(user) as conn:
            return operation(conn)
    except ai_jobs.AiJobError as exc:
        raise HTTPException(exc.status, exc.detail) from exc


def _job(request: Request, actor, job_id: str):
    """The library and item a job id names, if this worker may touch it."""
    try:
        user_id, media_id = (int(part) for part in job_id.split(".", 1))
    except ValueError as exc:
        raise HTTPException(404, "Trabalho desconhecido") from exc
    if user_id != actor.id and not actor.is_admin:
        raise HTTPException(404, "Trabalho desconhecido")
    user = get_user_by_id(_users_db(request), user_id)
    if user is None or not ai_policy.worker_may_process(_users_db(request), actor, user):
        raise HTTPException(404, "Trabalho desconhecido")
    return user, media_id


def _activity(request: Request, device_id: str, **changes) -> None:
    """In-memory record of what each processing computer did, for the admin page."""
    stats = request.app.state.__dict__.setdefault("ai_worker_activity", {})
    entry = stats.setdefault(device_id, {"done": 0, "failed": 0, "since": time.time(),
                                         "last_seen": 0.0, "touched": set()})
    entry["last_seen"] = time.time()
    for key, value in changes.items():
        if key == "touched":
            entry["touched"].add(value)
        else:
            entry[key] += value


def _dispatcher(request: Request):
    """core/ai_dispatch.Dispatcher, built by the server (absent in a bare app)."""
    return getattr(request.app.state, "ai_dispatch", None)


def _ids(value) -> list[str]:
    return [str(item) for item in value][:256] if isinstance(value, list) else []


def _seconds(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0 <= number < 86_400 else None


def _options(request: Request) -> dict:
    settings = instance_settings.ai_settings(_users_db(request))
    return {"florence_ocr": settings.florence_ocr, "captions": settings.captions}


def _pending(libraries, only: str = "", captions: bool = False, faces: bool = False) -> int:
    total = 0
    for user in libraries:
        _model, target = _models(user)
        total += _run(user, lambda conn, t=target: ai_jobs.pending_count(conn, t, only, captions, faces))
    return total


def _incoming(libraries) -> int:
    """Uploads on their way into these libraries: work that is coming, though not queued yet.

    A worker keeps its models loaded while some are (desktop/iris_ai_worker.ModelHold).
    """
    marks = ", ".join("?" for _ in _INCOMING)

    def count(conn: sqlite3.Connection) -> int:
        try:
            return conn.execute(
                f"SELECT COUNT(*) FROM sync_uploads WHERE state IN ({marks})", _INCOMING  # noqa: S608
            ).fetchone()[0]
        except sqlite3.OperationalError:  # a library no device ever synchronized
            return 0

    return sum(_run(user, count) for user in libraries)


def _can(steps: str, step: str) -> bool:
    """Whether the worker said it can run ``step`` on its own (``steps=faces,vectors``).

    An older worker does not say, and is offered only whole-pipeline jobs: it
    would post a full result for a faces or vectors job.
    """
    return step in {part.strip() for part in steps.split(",")}


@router.get("/status")
async def status(request: Request, captions: bool = False, steps: str = ""):
    actor, device_id = _worker(request)
    _activity(request, device_id)

    def build():
        libraries, paused = _active_libraries(request, actor, device_id)
        settings = instance_settings.ai_settings(_users_db(request))
        body = {
            "mode": settings.mode,
            "paused": paused,
            "libraries": len(libraries),
            # For a worker that writes captions, items that have AI but no
            # caption are work too (see claim).
            "pending": _pending(libraries, captions=captions and settings.captions,
                                faces=_can(steps, ai_jobs.ai_steps.FACES)),
            "without_ai": _pending(libraries, "new"),
            "incoming": _incoming(libraries),
            "options": _options(request),
        }
        done = total = 0
        targets = set()
        for user in libraries:
            _model, target = _models(user)
            if target:
                targets.add(target)
                d, t = _run(user, lambda conn, t=target: model_migration.progress(conn, t))
                done, total = done + d, total + t
        if targets:
            body["migration"] = {"target": sorted(targets)[0], "done": done, "total": total}
        if len(libraries) == 1:
            body["model_name"] = _models(libraries[0])[0]
        return body

    return await run_in_threadpool(build)


@router.post("/claim")
async def claim(request: Request, limit: int = 8, only: str = "", captions: bool = False, steps: str = "",
                ahead: bool = False, wait: float = 0.0, dispatch: bool = False):
    """``captions``: the worker writes captions, so items lacking one are offered.
    ``steps=faces``: it can also run face detection alone, on items that have
    everything else (each job says which: ``"steps": ["all"]`` or ``["faces"]``).
    ``steps=vectors``: while the library moves to another model, it can compute
    only that model's vectors for an item that has its AI: a ``["vectors"]``
    job, with the item's ``text`` for the description vector.

    An older worker does not ask, and is offered what it always was: handing it
    those items would come back without a caption and mark them as done.

    ``ahead``: the worker claims its next batch while earlier ones are still in
    flight, so items already leased to it are skipped. ``claim_ahead`` in the
    answer tells a worker this server understands it; one without it gets the
    worker's earlier one-batch-at-a-time behaviour.

    ``dispatch`` and ``wait`` (ADR 0003): with nothing to hand out, the claim is
    held open up to ``wait`` seconds (at most the dispatcher's rail) and answered
    as soon as work arrives; the items handed out then wait for the worker's ack.
    """
    faces = _can(steps, ai_jobs.ai_steps.FACES)
    vectors = _can(steps, ai_jobs.VECTORS)
    actor, device_id = _worker(request)
    _activity(request, device_id)
    dispatcher = _dispatcher(request)

    def build():
        libraries, paused = _active_libraries(request, actor, device_id)
        captioning = captions and instance_settings.ai_settings(_users_db(request)).captions
        jobs: list[dict] = []
        if libraries:
            # Start each claim at a different library, so none waits behind another.
            start = next(_rotation) % len(libraries)
            for user in libraries[start:] + libraries[:start]:
                if len(jobs) >= limit:
                    break
                model, target = _models(user)
                room = limit - len(jobs)
                # A member's own worker gets no more work this hour once it wrote
                # its share (core/ai/ai_jobs.py); the administrator's are not limited.
                if not actor.is_admin and _run(user, ai_jobs.member_limit_reached):
                    continue
                claimed = _run(user, lambda conn, t=target, n=room: ai_jobs.claim(
                    conn, device_id, n, target=t, only=only, captions=captioning, faces=faces, ahead=ahead,
                    vectors=vectors))
                jobs += [
                    {"id": f"{user.id}.{job.media_id}", "filename": job.filename, "size": job.size,
                     "sha256": job.sha256, "model_name": model, "steps": list(job.steps),
                     "faces": job.faces, **({"text": job.text} if job.text is not None else {})}
                    for job in claimed
                ]
        body = {"jobs": jobs, "pending": _pending(libraries, only, captioning, faces),
                "incoming": _incoming(libraries),
                "options": _options(request), "paused": paused, "claim_ahead": True}
        models = {job["model_name"] for job in jobs}
        if len(models) == 1:
            body["model_name"] = models.pop()
        return body, [user.id for user in libraries]

    if dispatcher is not None:
        await run_in_threadpool(dispatcher.sweep)
    body, serves = await run_in_threadpool(build)
    if dispatcher is None:
        return body
    if dispatch:
        dispatcher.seen(device_id, dispatch=True, serves=serves, paused=body["paused"])
        hold = min(max(0.0, float(wait)), dispatcher.long_poll_max)
        if hold and not body["jobs"] and not body["paused"]:
            body = await _hold(request, dispatcher, device_id, hold, build)
        if body["jobs"]:
            dispatcher.handed(device_id, body["jobs"])
    body["dispatch"] = {"ack": True, "heartbeat": dispatcher.interval(device_id),
                        "long_poll": dispatcher.long_poll_max}
    return body


async def _hold(request: Request, dispatcher, device_id: str, hold: float, build) -> dict:
    """Keep a claim open until work arrives, the worker is paused, or ``hold`` runs out."""
    loop = asyncio.get_running_loop()
    end = loop.time() + hold
    body: dict = {"jobs": [], "paused": ""}
    dispatcher.poll_started(device_id)
    try:
        while True:
            left = end - loop.time()
            if left <= 0 or await request.is_disconnected():
                break
            step = min(left, dispatcher.long_poll_recheck)
            deadline = dispatcher.next_deadline()
            if deadline is not None:
                step = min(step, max(0.05, deadline))
            await dispatcher.wait_for_work(step)
            await run_in_threadpool(dispatcher.sweep)
            body, _serves = await run_in_threadpool(build)
            if body["jobs"] or body["paused"]:
                break
    finally:
        dispatcher.poll_ended(device_id, handed_work=bool(body["jobs"]))
    return body


def _held_by_library(request: Request, actor, job_ids: list[str]) -> dict:
    """Job ids grouped by the library they name, dropping any this worker may not touch."""
    groups: dict = {}
    for job_id in job_ids:
        try:
            user, media_id = _job(request, actor, job_id)
        except HTTPException:
            continue
        groups.setdefault(user.id, (user, []))[1].append((job_id, media_id))
    return groups


@router.post("/ack")
async def ack(request: Request):
    """First confirmation: the worker has these items' files (ADR 0003)."""
    _actor, device_id = _worker(request)
    _activity(request, device_id)
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Confirmação inválida") from exc
    dispatcher = _dispatcher(request)
    if dispatcher is not None and isinstance(body, dict):
        dispatcher.acked(device_id, _ids(body.get("ids")), rtt=_seconds(body.get("rtt")))
    return {"ok": True}


@router.post("/heartbeat")
async def heartbeat(request: Request):
    """The worker is alive; ``processed`` items took ``seconds`` of its models.

    Answers which of ``ids`` are still leased to it (a worker asks before a
    batch, and skips the rest) and when to send the next heartbeat.
    """
    actor, device_id = _worker(request)
    _activity(request, device_id)
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Sinal inválido") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "Sinal inválido")
    ids = _ids(body.get("ids"))
    processed = body.get("processed") if isinstance(body.get("processed"), dict) else {}
    dispatcher = _dispatcher(request)
    interval = None
    if dispatcher is not None:
        _mine, interval = dispatcher.heartbeat(
            device_id, ids, rtt=_seconds(body.get("rtt")),
            processed=_ids(processed.get("ids")), seconds=_seconds(processed.get("seconds")))

    def still_mine() -> list[str]:
        mine: list[str] = []
        for user, items in _held_by_library(request, actor, ids).values():
            def check(conn, i=items):
                held = ai_jobs.leased_to(conn, [m for _j, m in i], device_id)
                ai_jobs.renew_leases(conn, sorted(held), device_id)
                return held
            held = _run(user, check)
            mine += [job_id for job_id, media_id in items if media_id in held]
        return mine

    answer = {"mine": await run_in_threadpool(still_mine)}
    if interval is not None:
        answer["interval"] = interval
    return answer


@router.post("/bye")
async def bye(request: Request):
    """The worker stops: the items it still holds go back to the queue at once."""
    actor, device_id = _worker(request)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    ids = _ids(body.get("ids")) if isinstance(body, dict) else []

    def release() -> None:
        for user, items in _held_by_library(request, actor, ids).values():
            for _job_id, media_id in items:
                _run(user, lambda conn, m=media_id: ai_jobs.release_lease(conn, m, device_id))

    await run_in_threadpool(release)
    dispatcher = _dispatcher(request)
    if dispatcher is not None:
        for job_id in ids:
            dispatcher.finished(job_id, device_id)
        dispatcher.gone(device_id)
    return {"ok": True}


@router.get("/{job_id}/file")
async def download(request: Request, job_id: str):
    actor, device_id = _worker(request)
    user, media_id = _job(request, actor, job_id)
    await run_in_threadpool(_run, user, lambda conn: ai_jobs.require_lease(conn, media_id, device_id))
    original = await run_in_threadpool(request.app.state.original_for_user, user, media_id)
    if original is None:
        raise HTTPException(404, "Arquivo não encontrado")
    return FileResponse(original.path, filename=original.name)


@router.post("/{job_id}/result")
async def result(request: Request, job_id: str):
    """Store a result, unless someone already did: then ``already_done`` (not an error)."""
    actor, device_id = _worker(request)
    user, media_id = _job(request, actor, job_id)
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Resultado inválido") from exc
    dispatcher = _dispatcher(request)
    taken = dispatcher is not None and dispatcher.taken_from(job_id) == device_id
    if isinstance(payload, dict) and payload.get("steps") == list(ai_jobs.STEPS_FACES):
        outcome = await run_in_threadpool(
            _run, user,
            lambda conn: ai_jobs.finish_first(
                conn, media_id, device_id,
                lambda: ai_jobs.store_faces_result(conn, media_id, device_id, payload, producer=_producer(actor)),
                steps=ai_jobs.STEPS_FACES, taken_from_it=taken),
        )
    elif isinstance(payload, dict) and payload.get("steps") == list(ai_jobs.STEPS_VECTORS):
        model, target = _models(user)
        outcome = await run_in_threadpool(
            _run, user,
            lambda conn: ai_jobs.finish_first(
                conn, media_id, device_id,
                lambda: ai_jobs.store_vectors_result(conn, media_id, device_id, model, payload,
                                                     migrating=bool(target)),
                target=target, steps=ai_jobs.STEPS_VECTORS, taken_from_it=taken),
        )
    else:
        model, target = _models(user)
        outcome = await run_in_threadpool(
            _run, user,
            lambda conn: ai_jobs.finish_first(
                conn, media_id, device_id,
                lambda: ai_jobs.store_result(
                    conn, media_id, device_id, model, payload, migrating=bool(target),
                    current_model=model_migration.library_model(user.db_path, user.model_name),
                    producer=_producer(actor),
                ),
                target=target, taken_from_it=taken),
        )
    if dispatcher is not None:
        dispatcher.contact(device_id)
        dispatcher.finished(job_id)
    if outcome == "redundant":
        _activity(request, device_id)
        return {"ok": True, "already_done": True}
    _activity(request, device_id, done=1, touched=user.id)
    return {"ok": True}


@router.post("/{job_id}/fail")
async def fail(request: Request, job_id: str):
    """Count a failed attempt; an item no longer held is left to whoever holds it."""
    actor, device_id = _worker(request)
    user, media_id = _job(request, actor, job_id)
    try:
        error = str((await request.json()).get("error", ""))
    except (ValueError, AttributeError):
        error = ""

    def record() -> bool:
        def operation(conn) -> bool:
            if media_id not in ai_jobs.leased_to(conn, [media_id], device_id):
                return False
            ai_jobs.record_failure(conn, media_id, device_id, error)
            return True
        return _run(user, operation)

    recorded = await run_in_threadpool(record)
    dispatcher = _dispatcher(request)
    if dispatcher is not None:
        dispatcher.contact(device_id)
        dispatcher.finished(job_id, device_id)
    if not recorded:
        return {"ok": True, "not_held": True}
    _activity(request, device_id, failed=1)
    if dispatcher is not None:
        dispatcher.notify()  # the item is free for another try
    return {"ok": True}


@router.post("/flush")
async def flush(request: Request):
    """Group the new faces, rebuild the indices and reload search, per library touched."""
    _actor, device_id = _worker(request)
    if (dispatcher := _dispatcher(request)) is not None:
        dispatcher.contact(device_id)
    entry = request.app.state.__dict__.get("ai_worker_activity", {}).get(device_id)
    touched = set(entry["touched"]) if entry else set()
    path = _users_db(request)
    libraries = [user for user in (get_user_by_id(path, uid) for uid in touched) if user is not None]

    def rebuild(user) -> bool:
        _model, target = _models(user)
        return _run(user, lambda conn: ai_jobs.settle_library(conn, user.db_path, target))

    switched = False
    registry = getattr(request.app.state, "backend_registry", None)
    for user in libraries:
        switched = await run_in_threadpool(rebuild, user) or switched
        if registry is not None:
            registry.refresh(user.id)
    if entry:
        entry["touched"] -= touched
    return {"ok": True, "switched": switched, "libraries": len(libraries)}


def _translation_queue(request: Request) -> WorkerQueue:
    """The annotation queue and whose it is now (server.py builds it): none, no translation here."""
    queue = getattr(request.app.state, "translation_queue", None)
    if queue is None:
        raise HTTPException(404, "Este servidor não entrega traduções")
    return queue


def _translation_target(request: Request, user) -> tuple[str, str] | None:
    """(language, translator) this library's annotations go into now, or None."""
    path = _users_db(request)
    settings = instance_settings.ai_settings(path)
    # "server": the instance does its AI itself; "off": no AI at all.
    if settings.mode not in ("worker", "auto"):
        return None
    language, _source = user_annotation_language(path, user.id)
    translator = settings.annotation_translator
    return (language, translator) if translates_into(translator, language) else None


def _queued_translations(queue: WorkerQueue, conn: sqlite3.Connection, limit: int) -> list[Pending]:
    try:
        return queue.pending(conn, limit)
    except sqlite3.OperationalError:  # a catalogue without the translation queue yet
        return []


@router.post("/translations/claim")
async def claim_translations(request: Request, limit: int = 64):
    """Annotations to translate into their account's language, one library per answer.

    For a worker with a GPU: it translates a library in minutes where the
    server's CPU takes days. Asking counts as taking that library's
    translation, even when nothing is queued: while a worker keeps asking, the
    server leaves the queue to it (core/annotation_translation.Handoff). An
    older server answers 404, and the worker leaves translation to it.

    Each item carries the ``fingerprint`` of the annotation read; the result
    must bring it back, so a translation of an annotation changed meanwhile is
    not kept. An item with nothing to translate comes too: sent back empty, it
    leaves the queue.
    """
    actor, device_id = _worker(request)
    _activity(request, device_id)
    if (dispatcher := _dispatcher(request)) is not None:
        dispatcher.contact(device_id)
    limit = max(1, min(limit, MAX_TRANSLATIONS))
    queue = _translation_queue(request)
    handoff = queue.handoff

    def build() -> dict:
        libraries, paused = _active_libraries(request, actor, device_id)
        for user in libraries:
            target = _translation_target(request, user)
            if target is None:
                continue
            handoff.asked(user.id)
            items = _run(user, lambda conn: _queued_translations(queue, conn, limit))
            if items:
                language, translator = target
                return {"library": user.id, "language": language, "translator": translator, "items": [
                    {"id": item.media_id, "fingerprint": item.fingerprint, "sentence": item.sentence,
                     "tags": item.words}
                    for item in items
                ]}
        return {"items": [], "paused": paused}

    return await run_in_threadpool(build)


def _text(value) -> str:
    if not isinstance(value, str) or len(value) > _MAX_TRANSLATION_TEXT:
        raise HTTPException(400, "Tradução inválida")
    return value


@router.post("/translations")
async def store_translations(request: Request):
    """Keep a claim's translations: ``{library, language, translator, items: [{id, fingerprint, sentence, tags}]}``.

    Refused (409) when the account's language or the translator changed since
    the claim: the queue holds those items for the new one.
    """
    actor, device_id = _worker(request)
    _activity(request, device_id)
    if (dispatcher := _dispatcher(request)) is not None:
        dispatcher.contact(device_id)
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Tradução inválida") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise HTTPException(400, "Tradução inválida")
    items = payload["items"][:MAX_TRANSLATIONS]
    rows: list[tuple[int, str, str, str]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), int):
            raise HTTPException(400, "Tradução inválida")
        rows.append((item["id"], _text(item.get("fingerprint")), _text(item.get("sentence", "")),
                     _text(item.get("tags", ""))))
    queue = _translation_queue(request)

    def keep() -> dict:
        libraries, _paused = _active_libraries(request, actor, device_id)
        user = next((user for user in libraries if user.id == payload.get("library")), None)
        if user is None:
            raise HTTPException(404, "Biblioteca desconhecida")
        if _translation_target(request, user) != (payload.get("language"), payload.get("translator")):
            raise HTTPException(409, "O idioma ou o tradutor mudou: peça de novo")
        queue.handoff.asked(user.id)
        language = payload["language"]
        stored = _run(user, lambda conn: queue.store(conn, language, rows))
        return {"ok": True, "stored": stored}

    return await run_in_threadpool(keep)
