"""Who processes what with AI: the instance's choice and each account's.

The administrator decides where AI runs (``ai_processing``: on this server,
on processing computers, automatically on computers first and the server when
none can, or nowhere); each account decides whether its photos
are processed at all (on by default). Every place that would run or hand out
AI work asks here, so the two choices are honoured the same way everywhere.
"""
from __future__ import annotations

from pathlib import Path

from core.accounts.users_db import device_ai_paused, user_ai_enabled, user_ai_paused
from core.instance import instance_settings


def on_server(users_db_path: Path, user, load_model: bool) -> bool:
    """Whether this account's uploads get AI here, at upload time."""
    if not load_model:
        return False
    if instance_settings.ai_settings(users_db_path).mode != "server":
        return False
    return user_ai_enabled(users_db_path, user.id)


def worker_may_process(users_db_path: Path, actor, user) -> bool:
    """Whether a processing computer signed in as ``actor`` may work on ``user``'s library.

    An administrator's computer is the instance's own: it follows where the
    instance runs AI and serves every account that allows it. A member's
    computer serves only that member's library, whatever the instance does
    itself, while the administrator accepts members' results and the member
    allows AI (ADR 0002, decision 5).
    """
    if actor.is_admin:
        return for_workers(users_db_path, user)
    return (
        actor.id == user.id
        and instance_settings.ai_settings(users_db_path).member_workers
        and user_ai_enabled(users_db_path, user.id)
    )


def member_worker_block(users_db_path: Path, actor) -> str:
    """Why a member's computer gets no work at all: "not_accepted", "consent_off", or ""."""
    if actor.is_admin:
        return ""
    if not instance_settings.ai_settings(users_db_path).member_workers:
        return "not_accepted"
    if not user_ai_enabled(users_db_path, actor.id):
        return "consent_off"
    return ""


def worker_pause(users_db_path: Path, device_id: str) -> str:
    """Why this processing computer gets no new work now: "instance", "computer", "hours" or ""."""
    if instance_settings.ai_settings(users_db_path).paused:
        return "instance"
    if device_ai_paused(users_db_path, device_id):
        return "computer"
    from core.sync.desktop_agents import outside_hours

    if outside_hours(users_db_path, device_id):
        return "hours"
    return ""


def library_paused(users_db_path: Path, user) -> bool:
    """Whether the account paused the processing of its photos.

    A pause stops handing out new work; a result for work already handed out
    is still accepted, so nothing computed is lost.
    """
    return user_ai_paused(users_db_path, user.id)


def for_workers(users_db_path: Path, user) -> bool:
    """Whether processing computers may take this account's items: on workers, or
    automatic (workers first, the server when none can; ADR 0003)."""
    if instance_settings.ai_settings(users_db_path).mode not in ("worker", "auto"):
        return False
    return user_ai_enabled(users_db_path, user.id)


def server_fallback(users_db_path: Path, user, load_model: bool) -> bool:
    """Whether this server processes the account's queued items itself when no computer can."""
    if not load_model:
        return False
    settings = instance_settings.ai_settings(users_db_path)
    if settings.mode != "auto" or settings.paused:
        return False
    return user_ai_enabled(users_db_path, user.id) and not library_paused(users_db_path, user)
