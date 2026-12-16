from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from types import SimpleNamespace
from typing import Any

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text

from helpers.config import get_settings

_bearer = HTTPBearer(auto_error=False)
_rate_events: dict[int, deque[float]] = defaultdict(deque)
_rate_lock = asyncio.Lock()


def _jwt_secret() -> str:
    secret = get_settings().JWT_SECRET
    if not secret or not secret.strip():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is not configured",
        )
    return secret



async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> SimpleNamespace:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = jwt.decode(
            credentials.credentials,
            _jwt_secret(),
            algorithms=["HS256"],
            options={"require": ["exp", "sub"]},
        )
        user_id = int(payload["sub"])
    except HTTPException:
        raise
    except (jwt.InvalidTokenError, KeyError, TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired access token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None

    async with request.app.db_client() as session:
        result = await session.execute(
            text("SELECT user_id, email, is_active FROM users WHERE user_id = :user_id"),
            {"user_id": user_id},
        )
        user = result.mappings().first()

    if user is None or not user["is_active"]:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User is inactive or no longer exists",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return SimpleNamespace(
        user_id=user["user_id"], email=user["email"], is_active=user["is_active"]
    )


async def require_user_project(
    request: Request,
    project_id: int,
    user: Any = Depends(get_current_user),
) -> None:
    async with request.app.db_client() as session:
        result = await session.execute(
            text("SELECT 1 FROM projects WHERE project_id = :project_id AND user_id = :user_id"),
            {"project_id": project_id, "user_id": user.user_id},
        )
        if result.first() is None:
            # Return the same response for missing and foreign projects.
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")


async def limit_gemini_usage(user: Any = Depends(get_current_user)) -> None:
    """Apply per-user in-process rolling minute and day limits to generation routes."""
    settings = get_settings()
    now = time.time()
    async with _rate_lock:
        events = _rate_events[user.user_id]
        while events and now - events[0] >= 86_400:
            events.popleft()
        if len(events) >= settings.RATE_LIMIT_PER_DAY:
            raise HTTPException(status_code=429, detail="Daily usage limit exceeded")
        minute_count = sum(now - event < 60 for event in events)
        if minute_count >= settings.RATE_LIMIT_PER_MINUTE:
            raise HTTPException(status_code=429, detail="Per-minute usage limit exceeded")
        events.append(now)
