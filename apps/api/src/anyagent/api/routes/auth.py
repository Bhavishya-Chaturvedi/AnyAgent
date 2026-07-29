"""Login, logout and session introspection."""

from __future__ import annotations

import asyncio
import secrets
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from anyagent.api.auth import SESSION_COOKIE, SessionDep, get_gate
from anyagent.observability import get_logger

router = APIRouter(tags=["auth"])
log = get_logger("anyagent.api.auth")


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=512)


@router.post("/api/login", summary="Exchange the operator password for a session")
async def login(body: LoginRequest, request: Request, response: Response) -> dict[str, str]:
    """Verify the password and set a session cookie.

    A failed attempt sleeps for a short random interval. That is not a
    rate limiter — it is there so the response time of a wrong password cannot be
    distinguished from a right one, and so scripted guessing is slow enough to be
    worthless against a strong password.
    """
    # Throttle before verifying. Checking the password first would let an
    # attacker measure hash time even once they are rate limited.
    caller = request.client.host if request.client else "unknown"
    # Inspect without consuming: only failures are charged, below.
    allowed, retry_after = request.app.state.login_limiter.check(caller, record=False)
    if not allowed:
        log.warning("login_throttled", source_ip=caller)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "too many attempts; try again later",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )

    gate = get_gate(request)
    if not gate.verify(body.password):
        # Charged here, and only here. Guessing is failures; normal use is not.
        request.app.state.login_limiter.record(caller)
        await asyncio.sleep(0.4 + secrets.randbelow(400) / 1000)
        log.warning("login_failed", source_ip=request.client.host if request.client else "?")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "incorrect password")

    token, ttl = gate.issue()
    secure = request.url.scheme == "https"
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=ttl,
        httponly=True,  # unreadable from JavaScript, so XSS cannot steal it
        secure=secure,  # https only, where we are on https
        samesite="lax",  # blocks the cookie on cross-site form posts
        path="/",
    )
    log.info("login_succeeded")
    return {"status": "ok"}


@router.post("/api/logout", summary="Clear the session")
async def logout(response: Response) -> dict[str, str]:
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"status": "ok"}


@router.get("/api/me", summary="Whether the caller holds a valid session")
async def me(subject: SessionDep) -> dict[str, str]:
    return {"subject": subject}


@router.get("/api/session", summary="Unauthenticated session probe")
async def session_probe(
    request: Request,
    session: Annotated[str | None, None] = None,
) -> dict[str, bool]:
    """Tell the dashboard whether to render the login screen.

    Deliberately unauthenticated and deliberately uninformative: it returns a
    single boolean and never explains why a session is invalid.
    """
    del session
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return {"authenticated": False}
    try:
        get_gate(request).read(token)
    except HTTPException:
        return {"authenticated": False}
    return {"authenticated": True}
