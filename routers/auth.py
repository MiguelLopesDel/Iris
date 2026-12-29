"""Invite-only account and session endpoints."""
from __future__ import annotations

import logging
import math
import sqlite3

from fastapi import APIRouter, Form, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from core.accounts.auth import hash_password, verify_password
from core.accounts.device_tokens import issue_access_token, new_refresh_token, token_hash
from core.accounts.login_throttle import LoginThrottle
from core.accounts.password_policy import PasswordRejected, check_new_password
from core.accounts.users_db import (
    RefreshExchange,
    create_device,
    create_user,
    end_device_session,
    exchange_device_refresh_token,
    get_device,
    get_user_by_id,
    get_user_by_username,
    revoke_device,
)
from core.accounts.web_sessions import end_web_session, start_web_session

router = APIRouter(prefix="/api/auth", tags=["auth"])
logger = logging.getLogger("iris")


def _public_user(user) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "is_admin": user.is_admin,
    }


def _throttle(request: Request) -> LoginThrottle:
    throttle = getattr(request.app.state, "login_throttle", None)
    if throttle is None:
        throttle = LoginThrottle()
        request.app.state.login_throttle = throttle
    return throttle


def _check_credentials(request: Request, username: str, password: str):
    """The user for these credentials, or an HTTP error; failures slow the next attempt."""
    throttle = _throttle(request)
    user = get_user_by_username(request.app.state.users_db_path, username)
    known = user is not None
    wait = throttle.begin(username, known=known)
    if wait > 0:
        seconds = math.ceil(wait)
        raise HTTPException(
            429,
            f"Muitas tentativas de login com esse usuário. Tente de novo em {_wait_text(seconds)}.",
            headers={"Retry-After": str(seconds)},
        )
    if user is None or not verify_password(password, user.password_hash):
        raise HTTPException(401, "Usuário ou senha inválidos")
    throttle.record_success(username)
    return user


def _wait_text(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} segundo{'s' if seconds != 1 else ''}"
    minutes = math.ceil(seconds / 60)
    return f"{minutes} minuto{'s' if minutes != 1 else ''}"


@router.post("/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...)):
    users_path = request.app.state.users_db_path
    user = await run_in_threadpool(_check_credentials, request, username, password)
    await run_in_threadpool(
        start_web_session, request.session, users_path, user, request.headers.get("user-agent", "")
    )
    return {"ok": True, "user": _public_user(user)}


@router.post("/devices/login")
async def device_login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    device_name: str = Form(...),
    platform: str = Form("android"),
):
    def _do():
        user = _check_credentials(request, username, password)
        refresh = new_refresh_token()
        device = create_device(request.app.state.users_db_path, user.id, device_name, platform, token_hash(refresh))
        return user, refresh, device

    user, refresh, device = await run_in_threadpool(_do)
    return {
        "user": _public_user(user),
        "access_token": issue_access_token(request.app.state.auth_secret, user.id, user.session_version, device.id, device.token_version),
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_in": 900,
        "device_id": device.id,
    }


@router.post("/devices/claim-desktop")
async def claim_desktop(request: Request, code: str = Form(...), device_name: str = Form(...)):
    """A computer's installer signs in with the one-time code its download carried.

    No password is typed on the computer: the person made the code signed in on
    the web (Sistema → Pastas dos computadores).
    """
    from core.sync import desktop_agents

    users_path = request.app.state.users_db_path

    def _do():
        user_id = desktop_agents.claim_setup_code(users_path, code)
        user = get_user_by_id(users_path, user_id) if user_id is not None else None
        if user is None:
            raise HTTPException(401, "Código de instalação inválido ou vencido: baixe o instalador de novo no Iris")
        refresh = new_refresh_token()
        device = create_device(users_path, user.id, device_name[:80] or "Computador", "desktop", token_hash(refresh))
        return user, refresh, device

    user, refresh, device = await run_in_threadpool(_do)
    return {
        "user": _public_user(user),
        "access_token": issue_access_token(request.app.state.auth_secret, user.id, user.session_version, device.id, device.token_version),
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_in": 900,
        "device_id": device.id,
    }


@router.post("/devices/refresh")
async def refresh_device_token(request: Request, refresh_token: str = Form(...), device_id: str = Form(...)):
    users_path = request.app.state.users_db_path

    def _do():
        refresh = new_refresh_token()
        outcome = exchange_device_refresh_token(users_path, device_id, token_hash(refresh_token), token_hash(refresh))
        if outcome is RefreshExchange.REUSED:
            logger.warning(
                "device_refresh_token_reused device=%s revoked=true", device_id[:8],
                extra={"event": "device_refresh_token_reused", "device_id": device_id},
            )
        if outcome is not RefreshExchange.ROTATED:
            raise HTTPException(401, "Sessão do dispositivo inválida")
        device = get_device(users_path, device_id)
        user = get_user_by_id(users_path, device.user_id) if device else None
        if device is None or user is None:
            raise HTTPException(401, "Sessão do dispositivo inválida")
        return user, device, refresh

    user, device, refresh = await run_in_threadpool(_do)
    return {
        "access_token": issue_access_token(
            request.app.state.auth_secret, user.id, user.session_version, device.id, device.token_version,
        ),
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_in": 900,
        "device_id": device.id,
    }


@router.post("/devices/logout")
async def device_logout(request: Request, device_id: str = Form(...), refresh_token: str = Form(...)):
    """End a device's session. Works with an expired access token, unlike /logout.

    The answer is the same whether or not there was a session to end: a device
    that signs out twice, or was already disconnected, is signed out.
    """
    await run_in_threadpool(
        end_device_session, request.app.state.users_db_path, device_id, token_hash(refresh_token)
    )
    return {"ok": True}


@router.post("/logout")
async def logout(request: Request):
    users_path = request.app.state.users_db_path
    user = getattr(request.state, "iris_user", None)
    device_id = getattr(request.state, "iris_device_id", None)
    if user is not None and device_id:
        # An app signs in with a token and has no web session to end.
        await run_in_threadpool(revoke_device, users_path, user.id, device_id)
    await run_in_threadpool(end_web_session, request.session, users_path)
    return {"ok": True}


@router.get("/me")
async def me(request: Request):
    user = getattr(request.state, "iris_user", None)
    if user is None:
        raise HTTPException(401, "Sessão inválida")
    return _public_user(user)


@router.post("/users")
async def create_invited_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    display_name: str = Form(""),
    is_admin: bool = Form(False),
):
    actor = getattr(request.state, "iris_user", None)
    if actor is None or not actor.is_admin:
        raise HTTPException(403, "Apenas administradores podem criar contas")
    try:
        check_new_password(password, username)
    except PasswordRejected as exc:
        raise HTTPException(400, str(exc)) from exc
    def _create():
        return create_user(
            request.app.state.users_db_path,
            request.app.state.data_dir,
            username=username,
            password_hash=hash_password(password),
            display_name=display_name,
            is_admin=is_admin,
        )

    try:
        user = await run_in_threadpool(_create)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "Esse nome de usuário já existe") from exc
    return {"ok": True, "user": _public_user(user)}
