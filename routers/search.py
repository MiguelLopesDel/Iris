"""HTTP adapter for search: text, file name, image, face, similar and random."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import Executor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from starlette.concurrency import run_in_threadpool

from core.catalog.api_models import (
    ALBUM_HELP,
    LIGHT_HELP,
    SUBJECT_HELP,
    SearchResponseOut,
    SourceSearchResponseOut,
    UploadSearchResponseOut,
)
from core.instance.perf import trace
from core.instance.polite import FOREGROUND
from core.search import phrase_index
from core.search.search_engine import (
    folded_file_names,
    media_type_extensions,
)
from core.search.search_types import (
    IndexRecord,
    SearchOptions,
    SearchResult,
    image_group_threshold,
    normalize_text,
    parse_query_terms,
    position_for_db_id,
)

router = APIRouter(tags=["search"])
logger = logging.getLogger("iris")

# Items GET /api/search/random returns when the caller names no count.
RANDOM_RESULTS_DEFAULT = 20


@dataclass(frozen=True)
class SearchRouteOperations:
    """What the search endpoints need from the running server."""

    get_backend: Callable[[], Any]
    load_model: bool
    max_search_top_k: int
    open_uploaded_image: Callable[[UploadFile], Any]
    options_from_params: Callable[..., SearchOptions]
    # light=True: the grid's fields only, no text read (server._record_to_json).
    results_to_json: Callable[..., Awaitable[list[dict[str, Any]]]]
    filter_ids: Callable[..., Awaitable[Any]]
    search_executor: Executor
    # Whether the administrator turned content search off (core/model_host).
    search_model_off: Callable[[], bool] = lambda: False
    # The query's vector for the search by meaning in the annotations
    # (core/phrase_encoder), or None when that is off or this library is not
    # indexed for it yet.
    phrase_encoder: Callable[[Any], Callable[[str], np.ndarray] | None] = lambda _backend: None
    # Searches that run no model: a queue of their own, so a search by words
    # does not wait behind other people's searches by content.
    word_search_executor: Executor | None = None
    # A search by content ran or is about to (the box got the focus): read the
    # library's vector files ahead, in the background. Never raises.
    warm_search_vectors: Callable[[], None] = lambda: None
    # Start loading what a text search of this library needs, in the
    # background (IrisEngine.warm_text_search); must not raise.
    warm_search_model: Callable[[Any], Any] = lambda _backend: False


def _ops(request: Request) -> SearchRouteOperations:
    return request.app.state.search_route_operations


_OPS = Depends(_ops)


def _require_search_model(ops: SearchRouteOperations, ) -> None:
    """Return a clear API error when semantic features were intentionally disabled."""
    if not ops.load_model:
        raise HTTPException(409, "Semantic search is disabled because IRIS_LOAD_MODEL=0")
    if ops.search_model_off():
        raise HTTPException(409, "A busca pelo conteúdo está desligada nas configurações de IA")


class ClientGone(HTTPException):
    """The person moved on (typed another letter, left the screen) before the search was over."""

    def __init__(self) -> None:
        super().__init__(499, "Client closed the request")


async def _closed(request: Request, searching: asyncio.Future) -> None:
    """Return when the client closes the connection, or once the search is over.

    A middleware's ``receive`` can lose a cancellation that arrives together
    with a message, so the search itself is checked before waiting again.
    """
    while not searching.done():
        if (await request.receive())["type"] == "http.disconnect":
            return


async def _run_search(
    ops: SearchRouteOperations, callable_: Any, *args: Any, model: bool = True, request: Request | None = None
) -> Any:
    """Run blocking model/FAISS work away from FastAPI's event-loop thread.

    Background work (translation, the server's own AI) waits while it runs
    (core/polite.FOREGROUND): beside it, a model made a search several times slower.
    The model's queue is kept small for the machine; a search without a model
    (``model=False``) takes its own queue instead of waiting in that one.

    With ``request``, a search whose client left is taken out of the queue: a
    search as you type sends one per pause, and the last one, the only one
    anybody waits for, stood behind all the abandoned ones. One already
    running ends by itself.
    """
    loop = asyncio.get_running_loop()
    executor = ops.search_executor if model else (ops.word_search_executor or ops.search_executor)
    with FOREGROUND.active():
        searching = loop.run_in_executor(executor, callable_, *args)
        if request is None:
            result = await searching
        else:
            closed = asyncio.ensure_future(_closed(request, searching))
            try:
                await asyncio.wait({searching, closed}, return_when=asyncio.FIRST_COMPLETED)
                if not searching.done():
                    searching.cancel()
                    raise ClientGone()
                result = searching.result()
            finally:
                # Not awaited: the answer never depends on the watcher ending.
                closed.add_done_callback(lambda watcher: watcher.cancelled() or watcher.exception())
                closed.cancel()
    if model:
        ops.warm_search_vectors()
    return result


def _group_search_results(ops: SearchRouteOperations, 
    results: list[SearchResult],
    similarity_threshold: float,
) -> list[list[SearchResult]]:
    if not results:
        return []
    backend = ops.get_backend()
    embeddings: list[np.ndarray] = []
    valid_results: list[SearchResult] = []
    for result in results:
        record = backend.get_record(result.index)
        if record is None or record.embedding is None:
            continue
        vector = np.asarray(record.embedding, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vector))
        if norm <= 0:
            continue
        embeddings.append(vector / norm)
        valid_results.append(result)
    if not valid_results:
        return [[result] for result in results]

    parents = list(range(len(valid_results)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        root_left = find(left)
        root_right = find(right)
        if root_left != root_right:
            parents[root_right] = root_left

    matrix = np.stack(embeddings)
    similarities = matrix @ matrix.T
    for left in range(len(valid_results)):
        for right in range(left + 1, len(valid_results)):
            if float(similarities[left, right]) >= similarity_threshold:
                union(left, right)

    grouped: dict[int, list[SearchResult]] = {}
    for position, result in enumerate(valid_results):
        grouped.setdefault(find(position), []).append(result)
    groups = list(grouped.values())
    # Show multi-item visual clusters first and keep standalone matches below.
    groups.sort(key=lambda group: (len(group) <= 1, -len(group)))
    return groups


def _filename_match_score(record: IndexRecord, query: str) -> float:
    folded_query = normalize_text(query)
    return _name_match_score(record.arquivo, folded_query, [w for w in folded_query.split() if w])


def _name_match_score(arquivo: str, normalized_query: str, words: list[str]) -> float:
    normalized_name = normalize_text(Path(arquivo).name)
    normalized_stem = normalize_text(Path(arquivo).stem)
    if not normalized_query:
        return 0.0
    if normalized_name == normalized_query or normalized_stem == normalized_query:
        return 1.0
    if normalized_query in normalized_name:
        return 0.85
    if not words:
        return 0.0
    matched = sum(1 for word in words if word in normalized_name)
    return (matched / len(words)) * 0.7


def _record_to_search_result(
    record: IndexRecord, score: float, kind: str, *, light: bool = False
) -> SearchResult:
    """A record as a result; ``light`` leaves its text and its file unread (SearchOptions.light)."""
    return SearchResult(
        score=score,
        index=record.index,
        arquivo=record.arquivo,
        caminho=record.caminho,
        resolved_path=None if light else record.resolved_path,
        texto_extraido="" if light else record.texto_extraido,
        descricao_ia="" if light else record.descricao_ia,
        tags="" if light else record.tags,
        embedding=record.embedding,
        score_details={"filename": score, "kind": kind},
    )


@router.get("/api/search", response_model=SearchResponseOut)
async def search_text(
    q: str = Query(...),
    top_k: int = Query(50),
    threshold: float = Query(0.15),
    balance: float = Query(0.5),
    text_bonus: float = Query(1.0),
    lexical_weight: float = Query(0.25),
    translate: bool = Query(True),
    media_type: str = Query("all"),
    collection_ids: str = Query(""),
    concept_ids: str = Query(""),
    date_from: str = Query("", description="YYYY-MM-DD, inclusive"),
    date_to: str = Query("", description="YYYY-MM-DD, inclusive"),
    location: str = Query(""),
    source: str = Query("", description="camera, screenshots, whatsapp or downloads"),
    person_id: int = Query(0),
    subject: str = Query("", description=SUBJECT_HELP),
    album: str = Query("", description=ALBUM_HELP),
    light: bool = Query(False, description=LIGHT_HELP),
    request: Request = None,  # type: ignore[assignment]
    ops: SearchRouteOperations = _OPS,
):
    _require_search_model(ops, )
    backend = ops.get_backend()
    with trace("api.search.text"):
        allowed = await ops.filter_ids(backend, date_from, date_to, location, source, person_id, subject, album)
        options = ops.options_from_params(
            top_k=top_k,
            threshold=threshold,
            balance=balance,
            text_bonus=text_bonus,
            lexical_weight=lexical_weight,
            translate=translate,
            media_type=media_type,
            collection_ids=collection_ids,
            concept_ids=concept_ids,
        )
        options.allowed_db_ids = allowed
        options.light = light
        results = await _run_search(ops, backend.search_text, q.strip(), options, request=request)
        return {
            "query": q,
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
            "untranslated": options.untranslated,
        }


@router.post("/api/search/warm", status_code=202)
async def warm_search_model(ops: SearchRouteOperations = _OPS) -> Response:
    """The search box got the focus: start loading the model and the vectors a search will need.

    Answers at once. The loading runs in the background and does nothing when
    content search is off, the model is loaded, or memory is short; a search
    still reports why it cannot run.
    """
    if not ops.load_model or ops.search_model_off():
        return Response(status_code=204)
    backend = ops.get_backend()

    def warm() -> None:
        try:
            ops.warm_search_model(backend)
        except Exception:  # noqa: BLE001 - nobody waits for this answer
            logger.exception("search model warm-up failed")

    ops.warm_search_vectors()
    # A thread of its own: no queue of searches waits behind it, nobody awaits it.
    threading.Thread(target=warm, name="iris-search-warm", daemon=True).start()
    return Response(status_code=202)


@router.get("/api/search/words", response_model=SearchResponseOut)
async def search_words(
    q: str = Query(...),
    fields: Literal["all", "written"] = Query("all"),
    top_k: int = Query(50, ge=1, le=500),
    media_type: str = Query("all"),
    collection_ids: str = Query(""),
    concept_ids: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    location: str = Query(""),
    source: str = Query(""),
    person_id: int = Query(0),
    subject: str = Query("", description=SUBJECT_HELP),
    album: str = Query("", description=ALBUM_HELP),
    light: bool = Query(False, description=LIGHT_HELP),
    request: Request = None,  # type: ignore[assignment]
    ops: SearchRouteOperations = _OPS,
):
    """Search by words in the items' text, with no model: works with the search model off."""
    backend = ops.get_backend()
    with trace("api.search.words"):
        allowed = await ops.filter_ids(backend, date_from, date_to, location, source, person_id, subject, album)
        options = ops.options_from_params(
            top_k=top_k,
            media_type=media_type,
            collection_ids=collection_ids,
            concept_ids=concept_ids,
        )
        options.allowed_db_ids = allowed
        options.light = light
        results = await _run_search(ops, backend.search_words, q.strip(), options, fields, model=False, request=request)
        return {
            "query": q,
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
        }


@router.get("/api/search/meaning", response_model=SearchResponseOut)
async def search_meaning(
    q: str = Query(...),
    strict: bool = Query(True, description="only annotations clearly about the query"),
    top_k: int = Query(50, ge=1, le=500),
    media_type: str = Query("all"),
    collection_ids: str = Query(""),
    concept_ids: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    location: str = Query(""),
    source: str = Query(""),
    person_id: int = Query(0),
    subject: str = Query("", description=SUBJECT_HELP),
    album: str = Query("", description=ALBUM_HELP),
    light: bool = Query(False, description=LIGHT_HELP),
    request: Request = None,  # type: ignore[assignment]
    ops: SearchRouteOperations = _OPS,
):
    """Search Iris's annotations by what they mean, in any language; works with the search model off."""
    backend = ops.get_backend()
    encode = await run_in_threadpool(ops.phrase_encoder, backend)
    if encode is None:
        raise HTTPException(409, "A busca por sinônimos está desligada ou ainda está sendo preparada")
    with trace("api.search.meaning"):
        allowed = await ops.filter_ids(backend, date_from, date_to, location, source, person_id, subject, album)
        options = ops.options_from_params(
            top_k=top_k,
            media_type=media_type,
            collection_ids=collection_ids,
            concept_ids=concept_ids,
        )
        options.allowed_db_ids = allowed
        options.light = light
        wanted, _excluded = parse_query_terms(q)
        results: list[SearchResult] = []
        if wanted.strip():
            def search() -> list[SearchResult]:
                floor = phrase_index.CLOSE if strict else phrase_index.ABOUT
                return backend.search_phrases(q, encode(wanted.strip()), options, floor)

            results = await _run_search(ops, search, request=request)
        return {
            "query": q,
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
        }


@router.get("/api/search/filename", response_model=SearchResponseOut)
async def search_filename(
    q: str = Query(...),
    top_k: int = Query(50, ge=1, le=500),
    media_type: str = Query("all"),
    collection_ids: str = Query(""),
    concept_ids: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    location: str = Query(""),
    source: str = Query(""),
    person_id: int = Query(0),
    subject: str = Query("", description=SUBJECT_HELP),
    album: str = Query("", description=ALBUM_HELP),
    light: bool = Query(False, description=LIGHT_HELP),
    ops: SearchRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace("api.search.filename"):
        allowed_ids = await ops.filter_ids(backend, date_from, date_to, location, source, person_id, subject, album)
        query = q.strip()
        options = ops.options_from_params(
            top_k=top_k,
            media_type=media_type,
            collection_ids=collection_ids,
            concept_ids=concept_ids,
        )
        options.light = light
        records = backend.get_all_records()
        if getattr(records, "columns", None) is not None:
            results = await run_in_threadpool(
                _filename_results_from_columns, backend, records, query, options, allowed_ids
            )
        else:
            results = _filename_results_from_records(backend, records, query, options, allowed_ids)
        return {
            "query": q,
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
        }


@router.post("/api/search/image", response_model=UploadSearchResponseOut)
async def search_image(
    file: Annotated[UploadFile, File()],
    top_k: int = Form(50),
    threshold: float = Form(0.15),
    balance: float = Form(0.5),
    text_bonus: float = Form(1.0),
    lexical_weight: float = Form(0.25),
    media_type: str = Form("all"),
    collection_ids: str = Form(""),
    concept_ids: str = Form(""),
    date_from: str = Form(""),
    date_to: str = Form(""),
    location: str = Form(""),
    source: str = Form(""),
    person_id: int = Form(0),
    subject: str = Form("", description=SUBJECT_HELP),
    album: str = Form("", description=ALBUM_HELP),
    group_results: bool = Form(False),
    group_mode: Literal["strict", "balanced", "broad"] | None = Form(None),
    group_threshold: float | None = Form(None),
    show_singletons: bool = Form(True),
    light: bool = Form(False, description=LIGHT_HELP),
    request: Request = None,  # type: ignore[assignment]
    ops: SearchRouteOperations = _OPS,
):
    _require_search_model(ops, )
    backend = ops.get_backend()
    with trace("api.search.image"):
        allowed = await ops.filter_ids(backend, date_from, date_to, location, source, person_id, subject, album)
        img = await run_in_threadpool(ops.open_uploaded_image, file)
        options = ops.options_from_params(
            top_k=top_k,
            threshold=threshold,
            balance=balance,
            text_bonus=text_bonus,
            lexical_weight=lexical_weight,
            media_type=media_type,
            collection_ids=collection_ids,
            concept_ids=concept_ids,
        )
        options.allowed_db_ids = allowed
        options.light = light
        results = await _run_search(ops, backend.search_image, img, options, request=request)
        response = {
            "filename": file.filename,
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
        }
        if group_results:
            model_name = (
                getattr(backend, "model_name", None)
                or getattr(getattr(backend, "engine", None), "model_name", None)
                or ""
            )
            effective_threshold = (
                max(-1.0, min(group_threshold, 1.0))
                if group_threshold is not None
                else image_group_threshold(str(model_name), group_mode or "balanced")
            )
            groups = _group_search_results(ops, results, effective_threshold)
            if not show_singletons:
                groups = [group for group in groups if len(group) > 1]
            response["groups"] = [await ops.results_to_json(group, light=light) for group in groups]
        return response


@router.post("/api/search/face", response_model=UploadSearchResponseOut)
async def search_face(
    file: Annotated[UploadFile, File()],
    top_k: int = Form(50),
    light: bool = Form(False, description=LIGHT_HELP),
    ops: SearchRouteOperations = _OPS,
):
    _require_search_model(ops, )
    backend = ops.get_backend()
    with trace("api.search.face"):
        img = await run_in_threadpool(ops.open_uploaded_image, file)
        if not backend.has_face_tables():
            raise HTTPException(409, "Reconhecimento facial indisponível neste catálogo.")
        results = await run_in_threadpool(
            backend.search_face, img, max(1, min(top_k, ops.max_search_top_k)), light=light
        )
        if results is None:
            raise HTTPException(422, "Nenhum rosto detectado na imagem enviada.")
        return {
            "filename": file.filename,
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
        }


_ITEM_ID_HELP = "The item's lasting id: used instead of its position, which changes when others leave."


def _current_position(backend, idx: int, db_id: int | None) -> int:
    position = idx if db_id is None else position_for_db_id(backend.get_all_records(), db_id)
    if position is None:
        raise HTTPException(404, "Mídia não encontrada")
    return position


@router.get("/api/search/face/by-record/{idx}", response_model=SourceSearchResponseOut)
async def search_face_by_record(
    idx: int, top_k: int = Query(50), light: bool = Query(False, description=LIGHT_HELP),
    db_id: int | None = Query(None, ge=1, description=_ITEM_ID_HELP),
    ops: SearchRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace("api.search.face.by_record"):
        if not backend.has_face_tables():
            raise HTTPException(409, "Reconhecimento facial indisponível neste catálogo.")
        idx = _current_position(backend, idx, db_id)
        results = await run_in_threadpool(
            backend.search_face_by_record, idx, max(1, min(top_k, ops.max_search_top_k)), light=light
        )
        if results is None:
            raise HTTPException(422, "Nenhum rosto detectado nesta mídia.")
        return {
            "source_index": idx,
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
        }


@router.get("/api/search/face/by-face/{face_id}", response_model=SourceSearchResponseOut)
async def search_face_by_face(
    face_id: int, top_k: int = Query(50), light: bool = Query(False, description=LIGHT_HELP),
    ops: SearchRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace("api.search.face.by_face"):
        if not backend.has_face_tables():
            raise HTTPException(409, "Reconhecimento facial indisponível neste catálogo.")
        results = await run_in_threadpool(
            backend.search_face_by_face, face_id, max(1, min(top_k, ops.max_search_top_k)), light=light
        )
        return {
            "source_face": face_id,
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
        }


@router.get("/api/search/similar/{idx}", response_model=SourceSearchResponseOut)
async def search_similar(
    idx: int,
    top_k: int = Query(50),
    threshold: float = Query(0.15),
    balance: float = Query(0.5),
    text_bonus: float = Query(1.0),
    lexical_weight: float = Query(0.25),
    media_type: str = Query("all"),
    collection_ids: str = Query(""),
    concept_ids: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    location: str = Query(""),
    source: str = Query(""),
    person_id: int = Query(0),
    subject: str = Query("", description=SUBJECT_HELP),
    album: str = Query("", description=ALBUM_HELP),
    # "first": a quick answer from the regions of the vector summary nearest
    # the item, for a screen to show while the exact one ("full") is asked.
    stage: Literal["first", "full"] = Query("full"),
    db_id: int | None = Query(None, ge=1, description=_ITEM_ID_HELP),
    light: bool = Query(False, description=LIGHT_HELP),
    request: Request = None,  # type: ignore[assignment]
    ops: SearchRouteOperations = _OPS,
):
    backend = ops.get_backend()
    with trace(f"api.search.similar.{stage}"):
        allowed = await ops.filter_ids(backend, date_from, date_to, location, source, person_id, subject, album)
        options = ops.options_from_params(
            top_k=top_k,
            threshold=threshold,
            balance=balance,
            text_bonus=text_bonus,
            lexical_weight=lexical_weight,
            media_type=media_type,
            collection_ids=collection_ids,
            concept_ids=concept_ids,
        )
        options = replace(options, allowed_db_ids=allowed, first_stage=stage == "first", light=light)
        idx = _current_position(backend, idx, db_id)
        results = await _run_search(ops, backend.search_similar, idx, options, request=request)
        return {
            "source_index": idx,
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
        }


@router.get("/api/search/random", response_model=SearchResponseOut)
async def search_random(
    n: int | None = Query(None, ge=1, le=100, description="How many items to return; 20 when absent"),
    # Android apps up to 0.22.1 send the count under this name.
    k: int | None = Query(None, ge=1, le=100, deprecated=True, description="Older name of n, which wins"),
    light: bool = Query(False, description=LIGHT_HELP),
    ops: SearchRouteOperations = _OPS,
):
    backend = ops.get_backend()
    count = next((asked for asked in (n, k) if asked is not None), RANDOM_RESULTS_DEFAULT)
    with trace("api.search.random"):
        results = await run_in_threadpool(backend.random_results, count, light=light)
        return {
            "total": len(results),
            "results": await ops.results_to_json(results, light=light),
        }


def _filename_results_from_columns(
    backend, records, query: str, options: SearchOptions, allowed_ids: frozenset[int] | None
) -> list[SearchResult]:
    """Filename matches read from the resident name column.

    Only the names are looked at for every item; records are built for the
    results alone. Materialising each record read the item's cold columns
    from SQLite and flushed their cache, for a search that needs none of them.
    """
    folded_query = normalize_text(query)
    words = [word for word in folded_query.split() if word]
    if not words:
        return []
    names = folded_file_names(getattr(backend, "engine", backend), records)
    hits = names.containing(words).tolist()
    columns = records.columns
    allowed_extensions = media_type_extensions(options.media_type)
    if allowed_extensions is not None:
        hits = [p for p in hits if os.path.splitext(str(columns.arquivo[p]))[1].lower() in allowed_extensions]
    for allowed in (
        backend.get_collection_db_ids(options.collection_ids) if options.collection_ids else None,
        backend.get_concept_db_ids(options.concept_ids) if options.concept_ids else None,
        allowed_ids,
    ):
        if allowed is not None:
            hits = [p for p in hits if int(columns.db_id[p]) in allowed]
    scored = []
    for position in hits:
        name = str(columns.arquivo[position])
        score = _name_match_score(name, folded_query, words)
        if score > 0:
            scored.append((-score, name.lower(), int(columns.db_id[position]), position))
    scored.sort()
    shown = scored[: options.top_k]
    backend.prefetch_records([position for *_, position in shown], text=not options.light)
    return [
        _record_to_search_result(backend.get_record(position), -neg_score, "filename", light=options.light)
        for neg_score, _name, _db_id, position in shown
    ]


def _filename_results_from_records(
    backend, records, query: str, options: SearchOptions, allowed_ids: frozenset[int] | None
) -> list[SearchResult]:
    """The same search over a backend without resident columns."""
    records = list(records)
    allowed_extensions = media_type_extensions(options.media_type)
    if allowed_extensions is not None:
        records = [r for r in records if os.path.splitext(r.arquivo)[1].lower() in allowed_extensions]
    if options.collection_ids:
        allowed = backend.get_collection_db_ids(options.collection_ids)
        records = [record for record in records if record.db_id in allowed]
    if options.concept_ids:
        allowed = backend.get_concept_db_ids(options.concept_ids)
        records = [record for record in records if record.db_id in allowed]
    if allowed_ids is not None:
        records = [record for record in records if record.db_id in allowed_ids]
    scored = [
        (score, record)
        for record in records
        if (score := _filename_match_score(record, query)) > 0
    ]
    scored.sort(key=lambda item: (-item[0], item[1].arquivo.lower(), item[1].db_id))
    return [
        _record_to_search_result(record, score, "filename", light=options.light)
        for score, record in scored[: options.top_k]
    ]
