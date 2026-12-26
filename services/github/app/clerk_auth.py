"""Verify a Clerk session token for the repo connection routes.

The routes are reached only from inside the backend. They accept a bearer token
from a signed-in Clerk user, verify it against Clerk's JWKS, and return the
Clerk user id (``sub``). Tokens are never logged or echoed back.
"""

import time
from collections.abc import Awaitable, Callable

import httpx
import jwt

from .jwks import JwksError, JwksKeys, JwksUnavailable
from .settings import GithubSettings, SettingsError

CLERK_JWT_LEEWAY_S = 30

ClerkVerifier = Callable[[str | None], Awaitable[str]]


class ClerkAuthError(ValueError):
    pass


def _extract_token(authorization: str | None) -> str:
    if not isinstance(authorization, str) or not authorization.strip():
        raise ClerkAuthError("missing authorization header")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise ClerkAuthError("malformed authorization header")
    return parts[1]


class ClerkJwtVerifier:
    def __init__(
        self,
        settings: GithubSettings,
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._keys = JwksKeys(http, clock=clock)

    async def __call__(self, authorization: str | None) -> str:
        jwks_url = self._settings.clerk_jwks_url.strip()
        issuer = self._settings.clerk_issuer.strip()
        if not jwks_url:
            raise SettingsError("CLERK_JWKS_URL must be set")
        if not issuer:
            raise SettingsError("CLERK_ISSUER must be set")

        token = _extract_token(authorization)
        try:
            key = await self._keys.signing_key(token, jwks_url)
        except JwksUnavailable as error:
            raise ClerkAuthError("session verification is unavailable") from error
        except JwksError as error:
            raise ClerkAuthError("invalid session token") from error
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=issuer,
                leeway=CLERK_JWT_LEEWAY_S,
                options={"require": ["exp", "iat", "iss", "sub"]},
            )
        except jwt.PyJWTError as error:
            raise ClerkAuthError("invalid session token") from error
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.startswith("user_"):
            raise ClerkAuthError("invalid session token")
        return subject
