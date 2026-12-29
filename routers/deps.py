"""Checks shared by the routers, used by calling them with the request."""
from __future__ import annotations

from fastapi import HTTPException, Request


def require_admin(request: Request):
    """The signed-in administrator, or the refusal (401, 403; 404 without private accounts)."""
    if not request.app.state.multiuser_enabled:
        raise HTTPException(404, "Disponível apenas com contas privadas")
    user = getattr(request.state, "iris_user", None)
    if user is None:
        raise HTTPException(401, "Autenticação necessária")
    if not user.is_admin:
        raise HTTPException(403, "Apenas administradores alteram a instalação")
    return user
