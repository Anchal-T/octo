import base64
from datetime import UTC, datetime

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from services.github.app.clerk_auth import (
    ClerkAuthError,
    ClerkJwtVerifier,
)
from services.github.app.settings import GithubSettings

KID = "clerk-test-key"
ISSUER = "https://clerk.example"
JWKS_URL = "https://clerk.example/.well-known/jwks.json"
USER_ID = "user_123"


def _b64url_uint(value: int) -> str:
    data = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _key_pair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    numbers = private_key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": KID,
        "n": _b64url_uint(numbers.n),
        "e": _b64url_uint(numbers.e),
    }
    return pem, jwk


PRIVATE_KEY_PEM, PUBLIC_JWK = _key_pair()


def _settings(**overrides) -> GithubSettings:
    values = {
        "clerk_jwks_url": JWKS_URL,
        "clerk_issuer": ISSUER,
    }
    values.update(overrides)
    return GithubSettings(**values)


def _token(
    *,
    sub=USER_ID,
    iss=ISSUER,
    exp_offset_s=60,
    key_pem=PRIVATE_KEY_PEM,
) -> str:
    now = int(datetime.now(UTC).timestamp())
    claims = {
        "sub": sub,
        "iss": iss,
        "iat": now,
        "nbf": now,
        "exp": now + exp_offset_s,
    }
    return jwt.encode(
        claims,
        key_pem,
        algorithm="RS256",
        headers={"kid": KID},
    )


def _http(jwks: dict | None = None, calls: list | None = None):
    seen = calls if calls is not None else []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json=jwks or {"keys": [PUBLIC_JWK]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


@pytest.mark.anyio
async def test_valid_clerk_token_is_accepted():
    http, _ = _http()
    async with http:
        verifier = ClerkJwtVerifier(_settings(), http)

        assert await verifier(f"Bearer {_token()}") == USER_ID


@pytest.mark.anyio
@pytest.mark.parametrize(
    "token_kwargs",
    [
        {"iss": "https://other-issuer.example"},
        {"exp_offset_s": -120},
        {"sub": "org_123"},
    ],
)
async def test_invalid_clerk_tokens_are_rejected(token_kwargs):
    http, _ = _http()
    async with http:
        verifier = ClerkJwtVerifier(_settings(), http)

        with pytest.raises(ClerkAuthError):
            await verifier(f"Bearer {_token(**token_kwargs)}")


@pytest.mark.anyio
async def test_jwks_is_cached_for_ten_minutes():
    now = 1000.0
    http, seen = _http()
    async with http:
        verifier = ClerkJwtVerifier(_settings(), http, clock=lambda: now)

        await verifier(f"Bearer {_token()}")
        await verifier(f"Bearer {_token()}")
        assert len(seen) == 1

        now += 601
        await verifier(f"Bearer {_token()}")
        assert len(seen) == 2
