"""Authentication for a single-operator deployment.

One password, one session. This is deliberately not multi-user: the connectors
are the operator's own accounts, so there is exactly one identity that should
ever reach them. Adding user accounts without also moving credentials into a
per-user vault would create the illusion of isolation without the substance.

What this does buy — and it is the whole point of shipping it — is that a public
URL no longer hands the operator's mailbox and repositories to anyone who finds
it. Without this gate the deployment is a credential giveaway.

The session is a signed JWT in an httpOnly cookie: unreadable from JavaScript, so
an XSS bug cannot exfiltrate it.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Annotated, Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Cookie, Depends, HTTPException, Request, WebSocket, status

from anyagent.core.errors import ConfigurationError
from anyagent.observability import get_logger

if TYPE_CHECKING:
    from anyagent.core.config import SecuritySettings

log = get_logger("anyagent.api.auth")

SESSION_COOKIE = "anyagent_session"
_hasher = PasswordHasher()


class PasswordGate:
    """Verifies the operator password and issues sessions.

    The password is hashed once at startup rather than compared as plaintext, so
    the comparison is constant-time and a heap dump does not yield the secret in
    a directly reusable form.
    """

    def __init__(self, settings: SecuritySettings) -> None:
        password = settings.access_password.get_secret_value()
        if not password:
            raise ConfigurationError(
                "security.access_password is required. Without it the API is open "
                "to anyone who finds the URL, and the connectors are the operator's "
                "real Gmail and GitHub accounts."
            )
        self._hash = _hasher.hash(password)
        self._secret = settings.jwt_secret.get_secret_value()
        self._algorithm = settings.jwt_algorithm
        self._ttl = settings.access_token_ttl_seconds

    def verify(self, candidate: str) -> bool:
        try:
            return _hasher.verify(self._hash, candidate)
        except VerificationError:
            return False

    def issue(self) -> tuple[str, int]:
        """Mint a session token. Returns the token and its lifetime in seconds."""
        now = int(time.time())
        token = jwt.encode(
            {"sub": "operator", "iat": now, "exp": now + self._ttl},
            self._secret,
            algorithm=self._algorithm,
        )
        return token, self._ttl

    def read(self, token: str) -> dict[str, Any]:
        """Validate a session token, raising 401 on anything wrong with it."""
        try:
            claims: dict[str, Any] = jwt.decode(token, self._secret, algorithms=[self._algorithm])
        except jwt.ExpiredSignatureError as exc:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "session expired") from exc
        except jwt.InvalidTokenError as exc:
            # Deliberately vague to the caller: distinguishing "bad signature"
            # from "malformed" tells an attacker which half they got right.
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid session") from exc
        return claims


def get_gate(scope: Request | WebSocket) -> PasswordGate:
    """The gate lives on app.state, reachable from both HTTP and WebSocket scopes."""
    return scope.app.state.gate  # type: ignore[no-any-return]


async def require_session(
    # Must be annotated as Request, not Any: FastAPI resolves dependencies by
    # annotation, and an untyped parameter is treated as a query field — which
    # turns every guarded route into a 422 and silently skips the check.
    request: Request,
    session: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> str:
    """Dependency guarding every authenticated route.

    Accepts a bearer token as well as the cookie so the API stays usable from
    curl and from a dashboard hosted on a different origin, where a SameSite
    cookie would not be sent.
    """
    token = session
    if token is None:
        header = request.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            token = header[7:]

    if not token:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    claims = get_gate(request).read(token)
    return str(claims.get("sub", "operator"))


SessionDep = Annotated[str, Depends(require_session)]
