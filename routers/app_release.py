"""The newest Android app, so phones ask their server instead of GitHub."""

from __future__ import annotations

from fastapi import APIRouter, Request

router = APIRouter(prefix="/api/app", tags=["app"])


@router.get("/latest-release")
def latest_app_release(request: Request) -> dict:
    """``{"version": "X.Y.Z", "apk_url": "https://..."}``, or nulls when none is known.

    Sync on purpose: a stale answer is refreshed from GitHub in the threadpool.
    """
    release = request.app.state.app_release_checker.latest()
    return {
        "version": release.version if release else None,
        "apk_url": release.apk_url if release else None,
    }
