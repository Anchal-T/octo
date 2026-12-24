"""Verify a Clerk session token for the repo connection routes.

The routes are reached only from inside the backend. They accept a bearer token
from a signed-in Clerk user, verify it against Clerk's JWKS, and return the
Clerk user id (``sub``). Tokens are never logged or echoed back.
"""

import time
from collections.abc import Awaitable, Callable

import httpx
import jwt

from .settings import GithubSettings, SettingsError

CLERK_JWKS_CACHE_TTL_S = 600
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
        self._http = http
        self._clock = clock
        self._jwks: list[dict] | None = None
        self._fetched_at: float | None = None

    async def __call__(self, authorization: str | None) -> str:
        jwks_url = self._settings.clerk_jwks_url.strip()
        issuer = self._settings.clerk_issuer.strip()
        if not jwks_url:
            raise SettingsError("CLERK_JWKS_URL must be set")
        if not issuer:
            raise SettingsError("CLERK_ISSUER must be set")

        token = _extract_token(authorization)
        key = await self._signing_key(token, jwks_url)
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

    async def _signing_key(self, token: str, jwks_url: str):
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as error:
            raise ClerkAuthError("invalid session token") from error
        if header.get("alg") != "RS256":
            raise ClerkAuthError("invalid session token")
        kid = header.get("kid")
        keys = await self._keys(jwks_url)
        for jwk in keys:
            if jwk.get("kty") != "RSA":
                continue
            if kid is not None and jwk.get("kid") != kid:
                continue
            try:
                return jwt.PyJWK(jwk).key
            except jwt.PyJWTError:
                continue
        raise ClerkAuthError("invalid session token")

    async def _keys(self, jwks_url: str) -> list[dict]:
        now = self._clock()
        if (
            self._jwks is not None
            and self._fetched_at is not None
            and now - self._fetched_at < CLERK_JWKS_CACHE_TTL_S
        ):
            return self._jwks
        try:
            response = await self._http.get(jwks_url)
        except httpx.HTTPError as error:
            raise ClerkAuthError("session verification is unavailable") from error
        if response.status_code >= 400:
            raise ClerkAuthError("session verification is unavailable")
        try:
            payload = response.json()
        except ValueError as error:
            raise ClerkAuthError("session verification is unavailable") from error
        keys = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(keys, list) or not all(isinstance(key, dict) for key in keys):
            raise ClerkAuthError("session verification is unavailable")
        self._jwks = keys
        self._fetched_at = now
        return keys
