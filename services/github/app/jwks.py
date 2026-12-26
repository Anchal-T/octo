"""Find the public key that signed a token, from its issuer's published key list."""

import time
from collections.abc import Callable
from typing import Any

import httpx
import jwt

JWKS_CACHE_TTL_S = 600


class JwksError(ValueError):
    pass


class JwksUnavailable(JwksError):
    pass


class JwksKeys:
    def __init__(self, http: httpx.AsyncClient, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._http = http
        self._clock = clock
        self._keys: list[dict[str, Any]] | None = None
        self._fetched_at = 0.0

    async def signing_key(self, token: str, url: str) -> Any:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as error:
            raise JwksError("unreadable token") from error
        if header.get("alg") != "RS256":
            raise JwksError("unexpected algorithm")
        kid = header.get("kid")
        for jwk in await self._load(url):
            if jwk.get("kty") != "RSA" or (kid is not None and jwk.get("kid") != kid):
                continue
            try:
                return jwt.PyJWK(jwk).key
            except jwt.PyJWTError:
                continue
        raise JwksError("unknown signing key")

    async def _load(self, url: str) -> list[dict[str, Any]]:
        now = self._clock()
        if self._keys is not None and now - self._fetched_at < JWKS_CACHE_TTL_S:
            return self._keys
        try:
            response = await self._http.get(url)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise JwksUnavailable("the key list is unavailable") from error
        keys = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(keys, list) or not all(isinstance(key, dict) for key in keys):
            raise JwksUnavailable("the key list is unavailable")
        self._keys = keys
        self._fetched_at = now
        return keys
