"""Conditional HTTP caching (ETag / If-None-Match / If-Modified-Since -> 304)."""
from __future__ import annotations

import hashlib
import os
from email.utils import parsedate_to_datetime
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse, Response


def _strip_weak(tag: str) -> str:
    tag = tag.strip()
    if tag.startswith(("W/", "w/")):
        return tag[2:].strip()
    return tag


def _is_not_modified(request: Request, *, etag: str, last_modified: str | None = None) -> bool:
    inm = request.headers.get("if-none-match")
    if inm:
        target = _strip_weak(etag)
        for candidate in inm.split(","):
            cleaned = candidate.strip()
            if cleaned == "*" or _strip_weak(cleaned) == target:
                return True
        return False
    ims = request.headers.get("if-modified-since")
    if ims and last_modified:
        try:
            ims_dt = parsedate_to_datetime(ims)
            lm_dt = parsedate_to_datetime(last_modified)
            return ims_dt >= lm_dt
        except (TypeError, ValueError):
            return False
    return False


def cached_file_response(
    request: Request,
    path: str | os.PathLike[str],
    *,
    media_type: str | None = None,
    filename: str | None = None,
    content_disposition_type: str = "attachment",
    cache_control: str = "private, max-age=86400",
) -> Response:
    """Return a ``FileResponse`` with ``Cache-Control``, or ``304 Not Modified``."""
    stat_result = os.stat(path)
    response = FileResponse(
        Path(path),
        media_type=media_type,
        filename=filename,
        content_disposition_type=content_disposition_type,
        stat_result=stat_result,
        headers={"Cache-Control": cache_control},
    )
    etag = response.headers.get("etag")
    last_modified = response.headers.get("last-modified")
    if etag and _is_not_modified(request, etag=etag, last_modified=last_modified):
        headers = {"ETag": etag, "Cache-Control": cache_control}
        if last_modified:
            headers["Last-Modified"] = last_modified
        return Response(status_code=304, headers=headers)
    return response


def cached_bytes_response(
    request: Request,
    content: bytes,
    *,
    media_type: str,
    cache_control: str = "private, max-age=86400",
    etag: str | None = None,
) -> Response:
    """Return raw bytes with an ``ETag`` and ``Cache-Control``, or ``304 Not Modified``.

    ``etag``: a tag the caller already has for these bytes (a content key);
    by default the bytes are hashed.
    """
    etag = etag or f'"{hashlib.sha256(content).hexdigest()[:32]}"'
    headers = {"ETag": etag, "Cache-Control": cache_control}
    if _is_not_modified(request, etag=etag):
        return Response(status_code=304, headers=headers)
    return Response(content=content, media_type=media_type, headers=headers)
