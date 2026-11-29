"""Who processes what with AI: the instance's choice and each account's.

The administrator decides where AI runs (``ai_processing``: on this server,
on processing computers, or nowhere); each account decides whether its photos
are processed at all (on by default). Every place that would run or hand out
AI work asks here, so the two choices are honoured the same way everywhere.
"""
from __future__ import annotations

from pathlib import Path

from core import instance_settings
from core.users_db import device_ai_paused, user_ai_enabled, user_ai_paused


def on_server(users_db_path: Path, user, load_model: bool) -> bool:
    """Whether this account's uploads get AI here, at upload time."""
    if not load_model:
        return False
    if instance_settings.ai_settings(users_db_path).mode != "server":
        return False
    return user_ai_enabled(users_db_path, user.id)


def worker_pause(users_db_path: Path, device_id: str) -> str:
    """Why this processing computer gets no new work now: "instance", "computer", or ""."""
    if instance_settings.ai_settings(users_db_path).paused:
        return "instance"
    if device_ai_paused(users_db_path, device_id):
        return "computer"
    return ""


def library_paused(users_db_path: Path, user) -> bool:
    """Whether the account paused the processing of its photos.

    A pause stops handing out new work; a result for work already handed out
    is still accepted, so nothing computed is lost.
    """
    return user_ai_paused(users_db_path, user.id)


def for_workers(users_db_path: Path, user) -> bool:
    """Whether processing computers may take this account's items."""
    if instance_settings.ai_settings(users_db_path).mode != "worker":
        return False
    return user_ai_enabled(users_db_path, user.id)
