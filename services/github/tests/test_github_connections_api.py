import base64
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from services.github.app.clerk_auth import ClerkAuthError
from services.github.app.connections import get_connection
from services.github.app.install_verify import OCTO_APP_ID
from services.github.app.main import build_runtime, close_runtime, create_app
from services.github.app.settings import FORBIDDEN_UPSTREAM_REPOS, GithubSettings

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
TOKEN = "test-token"
CLIENT_ID = "Iv23lizz95FzK8OFy4kG"
CLIENT_SECRET = "client-secret-looking-value"
CODE = "oauth-code-looking-value"
USER_TOKEN = "github-user-token-looking-value"
KID = "clerk-test-key"
ISSUER = "https://clerk.example"
JWKS_URL = "https://clerk.example/.well-known/jwks.json"
CLERK_HOST = "clerk.example"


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


CLERK_PRIVATE_PEM, CLERK_JWK = _key_pair()
OTHER_PRIVATE_PEM, _ = _key_pair()


WRITE = {"admin": False, "push": True, "pull": True}
READ_ONLY = {"admin": False, "push": False, "pull": True}


class FakeGithubConnections:
    def __init__(self):
        self.installations = [
            {
                "id": 9001,
                "app_id": OCTO_APP_ID,
                "account": {"login": "Anchal-T"},
            }
        ]
        self.repositories = {
            9001: [{"id": 12345, "full_name": "Anchal-T/sqlparse", "permissions": WRITE}],
        }
        self.oauth_requests = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "github.com":
            if request.url.path == "/login/oauth/access_token":
                self.oauth_requests += 1
                body = parse_qs(request.content.decode("utf-8"))
                if body.get("client_id") != [CLIENT_ID]:
                    return httpx.Response(400, json={"error": "invalid_client"})
                return httpx.Response(200, json={"access_token": USER_TOKEN})
            return httpx.Response(404, json={"message": "unexpected"})
        if request.url.host == "api.github.com":
            if request.headers.get("authorization") != f"Bearer {USER_TOKEN}":
                return httpx.Response(401, json={"message": "bad credentials"})
            page = request.url.params.get("page", "1")
            if request.url.path == "/user/installations":
                items = self.installations if page == "1" else []
                return httpx.Response(200, json={"installations": items})
            match = re.fullmatch(
                r"/user/installations/(\d+)/repositories", request.url.path
            )
            if match is not None:
                installation_id = int(match.group(1))
                items = (
                    self.repositories.get(installation_id, []) if page == "1" else []
                )
                return httpx.Response(200, json={"repositories": items})
        return httpx.Response(404, json={"message": "unexpected"})


def _dispatch(fake: FakeGithubConnections):
    def dispatch(request: httpx.Request) -> httpx.Response:
        if request.url.host == CLERK_HOST:
            return httpx.Response(200, json={"keys": [CLERK_JWK]})
        return fake.handle(request)

    return dispatch


def make_runtime(tmp_path, fake: FakeGithubConnections, **overrides):
    values = {
        "token": TOKEN,
        "repo": "Anchal-T/sqlparse",
        "workflow_url": "http://workflow:8002",
        "sqlite_path": str(tmp_path / "github.sqlite"),
        "app_client_id": CLIENT_ID,
        "app_client_secret": CLIENT_SECRET,
        "clerk_jwks_url": JWKS_URL,
        "clerk_issuer": ISSUER,
    }
    values.update(overrides)
    settings = GithubSettings(**values)

    async def sleep(_seconds):
        return None

    return build_runtime(
        settings,
        transport=httpx.MockTransport(_dispatch(fake)),
        clock=lambda: NOW,
        sleep=sleep,
    )


@asynccontextmanager
async def serving(runtime, *, clerk_verifier=None):
    app = create_app(runtime, clerk_verifier=clerk_verifier)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        await close_runtime(runtime)


def _fixed_verifier(user_id: str):
    async def verify(_authorization: str | None) -> str:
        return user_id

    return verify


def _token_verifier(users: dict[str, str]):
    async def verify(authorization: str | None) -> str:
        if not isinstance(authorization, str) or not authorization.startswith(
            "Bearer "
        ):
            raise ClerkAuthError("missing authorization header")
        token = authorization.removeprefix("Bearer ")
        if token not in users:
            raise ClerkAuthError("invalid session token")
        return users[token]

    return verify


def _jwt(
    *,
    sub: str = "user_1",
    iss: str = ISSUER,
    exp_offset_s: int = 60,
    key_pem: str = CLERK_PRIVATE_PEM,
) -> str:
    now = int(datetime.now(UTC).timestamp())
    return jwt.encode(
        {
            "sub": sub,
            "iss": iss,
            "iat": now,
            "nbf": now,
            "exp": now + exp_offset_s,
        },
        key_pem,
        algorithm="RS256",
        headers={"kid": KID},
    )


def _body(**overrides) -> dict:
    body = {
        "installation_id": 9001,
        "code": CODE,
        "repo_id": 12345,
        "repo_full_name": "Anchal-T/sqlparse",
    }
    body.update(overrides)
    return body


def _body_without_repo(**overrides) -> dict:
    body = {
        "installation_id": 9001,
        "code": CODE,
    }
    body.update(overrides)
    return body


def _body_code_only(**overrides) -> dict:
    body = {"code": CODE}
    body.update(overrides)
    return body


def _count_connections(runtime) -> int:
    with runtime.store.connection() as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM user_repo_connections"
        ).fetchone()[0]


@pytest.mark.anyio
async def test_connection_routes_require_a_clerk_session(tmp_path):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime) as client:
        created = await client.post("/v1/connections", json=_body())
        read = await client.get("/v1/connections/me")
        deleted = await client.delete("/v1/connections/me")

    assert created.status_code == 401
    assert read.status_code == 401
    assert deleted.status_code == 401
    assert fake.oauth_requests == 0


@pytest.mark.anyio
async def test_bad_session_tokens_are_rejected_with_401(tmp_path):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)
    headers_cases = [
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer not-a-jwt"},
        {"Authorization": f"Bearer {_jwt(key_pem=OTHER_PRIVATE_PEM)}"},
        {"Authorization": f"Bearer {_jwt(exp_offset_s=-120)}"},
        {"Authorization": f"Bearer {_jwt(iss='https://other.example')}"},
    ]

    async with serving(runtime) as client:
        for headers in headers_cases:
            response = await client.post(
                "/v1/connections", json=_body(), headers=headers
            )
            assert response.status_code == 401, headers

    assert fake.oauth_requests == 0


@pytest.mark.anyio
async def test_installation_not_visible_to_user_is_403_and_not_recorded(tmp_path):
    fake = FakeGithubConnections()
    fake.installations = [
        {
            "id": 9002,
            "app_id": OCTO_APP_ID,
            "account": {"login": "someone-else"},
        }
    ]
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body(),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 403
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "repositories",
    [
        [{"id": 999, "full_name": "Anchal-T/sqlparse", "permissions": WRITE}],
        [{"id": 12345, "full_name": "Anchal-T/other", "permissions": WRITE}],
    ],
)
async def test_repo_not_in_installation_is_403_and_not_recorded(tmp_path, repositories):
    fake = FakeGithubConnections()
    fake.repositories = {9001: repositories}
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body(),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 403
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0


@pytest.mark.anyio
async def test_connect_read_and_delete_connection(tmp_path):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)
    expected = {
        "clerk_user_id": "user_1",
        "installation_id": 9001,
        "repo_id": 12345,
        "repo_full_name": "Anchal-T/sqlparse",
        "created_at": NOW.isoformat(),
    }

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        created = await client.post(
            "/v1/connections",
            json=_body(),
            headers={"Authorization": "Bearer session"},
        )
        read = await client.get(
            "/v1/connections/me", headers={"Authorization": "Bearer session"}
        )
        deleted = await client.delete(
            "/v1/connections/me", headers={"Authorization": "Bearer session"}
        )
        missing = await client.get(
            "/v1/connections/me", headers={"Authorization": "Bearer session"}
        )

    assert created.status_code == 200
    assert created.json() == expected
    assert read.status_code == 200
    assert read.json() == expected
    assert deleted.status_code == 204
    assert missing.status_code == 404
    assert fake.oauth_requests == 1
    assert _count_connections(runtime) == 0


@pytest.mark.anyio
async def test_reconnecting_replaces_repo_for_same_user(tmp_path):
    fake = FakeGithubConnections()
    fake.repositories[9001] = [
        {"id": 12345, "full_name": "Anchal-T/sqlparse", "permissions": WRITE},
        {"id": 67890, "full_name": "Anchal-T/octo", "permissions": WRITE},
    ]
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        first = await client.post(
            "/v1/connections",
            json=_body(),
            headers={"Authorization": "Bearer session"},
        )
        second = await client.post(
            "/v1/connections",
            json=_body(repo_id=67890, repo_full_name="Anchal-T/octo"),
            headers={"Authorization": "Bearer session"},
        )
        read = await client.get(
            "/v1/connections/me", headers={"Authorization": "Bearer session"}
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["repo_id"] == 67890
    assert second.json()["repo_full_name"] == "Anchal-T/octo"
    assert read.status_code == 200
    assert read.json() == second.json()
    assert _count_connections(runtime) == 1


@pytest.mark.anyio
async def test_user_cannot_read_or_delete_another_users_connection(tmp_path):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)
    verifier = _token_verifier({"token-1": "user_1", "token-2": "user_2"})

    async with serving(runtime, clerk_verifier=verifier) as client:
        created = await client.post(
            "/v1/connections",
            json=_body(),
            headers={"Authorization": "Bearer token-1"},
        )
        other_read = await client.get(
            "/v1/connections/me", headers={"Authorization": "Bearer token-2"}
        )
        other_delete = await client.delete(
            "/v1/connections/me", headers={"Authorization": "Bearer token-2"}
        )
        own_read = await client.get(
            "/v1/connections/me", headers={"Authorization": "Bearer token-1"}
        )
        own_delete = await client.delete(
            "/v1/connections/me", headers={"Authorization": "Bearer token-1"}
        )

    assert created.status_code == 200
    assert other_read.status_code == 404
    assert other_delete.status_code == 404
    assert own_read.status_code == 200
    assert own_delete.status_code == 204


@pytest.mark.anyio
async def test_oauth_code_and_client_secret_never_leak(tmp_path, caplog):
    fake = FakeGithubConnections()
    fake.repositories[9001] = [
        {"id": 12345, "full_name": "Anchal-T/sqlparse", "permissions": WRITE},
        {"id": 54321, "full_name": "andialbrecht/sqlparse", "permissions": WRITE},
    ]
    runtime = make_runtime(tmp_path, fake)

    with caplog.at_level("DEBUG"):
        async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
            connected = await client.post(
                "/v1/connections",
                json=_body(),
                headers={"Authorization": "Bearer session"},
            )
            denied = await client.post(
                "/v1/connections",
                json=_body(repo_id=54321, repo_full_name="andialbrecht/sqlparse"),
                headers={"Authorization": "Bearer session"},
            )

    assert connected.status_code == 200
    assert denied.status_code == 422
    for response in (connected, denied):
        assert CODE not in response.text
        assert CLIENT_SECRET not in response.text
    assert CODE not in caplog.text
    assert CLIENT_SECRET not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "overrides",
    [
        {"clerk_jwks_url": ""},
        {"clerk_issuer": ""},
    ],
)
async def test_missing_clerk_settings_return_503(tmp_path, overrides):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake, **overrides)

    async with serving(runtime) as client:
        created = await client.post(
            "/v1/connections",
            json=_body(),
            headers={"Authorization": f"Bearer {_jwt()}"},
        )
        read = await client.get("/v1/connections/me")

    assert created.status_code == 503
    assert created.json()["detail"] == "connections are not configured"
    assert read.status_code == 503
    assert read.json()["detail"] == "connections are not configured"
    assert fake.oauth_requests == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "overrides",
    [
        {"app_client_id": ""},
        {"app_client_secret": ""},
    ],
)
async def test_missing_github_client_settings_return_503(tmp_path, overrides):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake, **overrides)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body(),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 503
    assert response.json()["detail"] == "connections are not configured"
    assert fake.oauth_requests == 0


@pytest.mark.anyio
@pytest.mark.parametrize("repo_full_name", sorted(FORBIDDEN_UPSTREAM_REPOS))
async def test_forbidden_upstream_repo_returns_422(tmp_path, repo_full_name):
    fake = FakeGithubConnections()
    fake.repositories[9001] = [
        {"id": 54321, "full_name": repo_full_name, "permissions": WRITE},
        {"id": 54322, "full_name": repo_full_name.upper(), "permissions": WRITE},
    ]
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body(repo_id=54321, repo_full_name=repo_full_name),
            headers={"Authorization": "Bearer session"},
        )
        upper_response = await client.post(
            "/v1/connections",
            json=_body(repo_id=54322, repo_full_name=repo_full_name.upper()),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 422
    assert upper_response.status_code == 422
    assert "someone else's project" in response.json()["detail"]
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0


@pytest.mark.anyio
async def test_connect_without_repo_fields_records_the_only_visible_repo(tmp_path):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)
    expected = {
        "clerk_user_id": "user_1",
        "installation_id": 9001,
        "repo_id": 12345,
        "repo_full_name": "Anchal-T/sqlparse",
        "created_at": NOW.isoformat(),
    }

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        created = await client.post(
            "/v1/connections",
            json=_body_without_repo(),
            headers={"Authorization": "Bearer session"},
        )
        read = await client.get(
            "/v1/connections/me", headers={"Authorization": "Bearer session"}
        )

    assert created.status_code == 200
    assert created.json() == expected
    assert read.status_code == 200
    assert read.json() == expected
    assert get_connection(runtime.store, "user_1") is not None
    assert _count_connections(runtime) == 1
    assert fake.oauth_requests == 1


@pytest.mark.anyio
async def test_connect_without_repo_fields_rejects_zero_visible_repos(tmp_path):
    fake = FakeGithubConnections()
    fake.repositories[9001] = []
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body_without_repo(),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 422
    assert response.json()["detail"] == "install octo on one repository"
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 1


@pytest.mark.anyio
async def test_connect_without_repo_fields_rejects_multiple_visible_repos(tmp_path):
    fake = FakeGithubConnections()
    fake.repositories[9001] = [
        {"id": 12345, "full_name": "Anchal-T/sqlparse", "permissions": WRITE},
        {"id": 67890, "full_name": "Anchal-T/octo", "permissions": WRITE},
    ]
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body_without_repo(),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 409
    assert (
        response.json()["detail"]
        == "choose exactly one repository on GitHub's install page"
    )
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body",
    [
        {"installation_id": 9001, "code": CODE, "repo_id": 12345},
        {
            "installation_id": 9001,
            "code": CODE,
            "repo_full_name": "Anchal-T/sqlparse",
        },
    ],
)
async def test_connect_rejects_only_one_repo_field(tmp_path, body):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=body,
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 422
    assert (
        response.json()["detail"]
        == "send both repo_id and repo_full_name, or neither"
    )
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 0


@pytest.mark.anyio
async def test_connect_without_repo_fields_requires_a_valid_session(tmp_path):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime) as client:
        missing = await client.post("/v1/connections", json=_body_without_repo())
        invalid = await client.post(
            "/v1/connections",
            json=_body_without_repo(),
            headers={"Authorization": "Bearer not-a-jwt"},
        )

    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 0


@pytest.mark.anyio
async def test_connect_without_repo_fields_rejects_invisible_installation(tmp_path):
    fake = FakeGithubConnections()
    fake.installations = [
        {
            "id": 9002,
            "app_id": OCTO_APP_ID,
            "account": {"login": "someone-else"},
        }
    ]
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body_without_repo(),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 403
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 1


@pytest.mark.anyio
async def test_code_exchanged_once_per_request_without_repo_fields(tmp_path):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        first = await client.post(
            "/v1/connections",
            json=_body_without_repo(),
            headers={"Authorization": "Bearer session"},
        )
        assert first.status_code == 200
        assert fake.oauth_requests == 1
        second = await client.post(
            "/v1/connections",
            json=_body_without_repo(),
            headers={"Authorization": "Bearer session"},
        )

    assert second.status_code == 200
    assert fake.oauth_requests == 2
    assert _count_connections(runtime) == 1


@pytest.mark.anyio
async def test_code_only_connect_records_the_only_visible_repo(tmp_path):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)
    expected = {
        "clerk_user_id": "user_1",
        "installation_id": 9001,
        "repo_id": 12345,
        "repo_full_name": "Anchal-T/sqlparse",
        "created_at": NOW.isoformat(),
    }

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        created = await client.post(
            "/v1/connections",
            json=_body_code_only(),
            headers={"Authorization": "Bearer session"},
        )
        read = await client.get(
            "/v1/connections/me", headers={"Authorization": "Bearer session"}
        )

    assert created.status_code == 200
    assert created.json() == expected
    assert read.status_code == 200
    assert read.json() == expected
    assert get_connection(runtime.store, "user_1") is not None
    assert _count_connections(runtime) == 1
    assert fake.oauth_requests == 1


@pytest.mark.anyio
async def test_code_only_connect_rejects_no_installations(tmp_path):
    fake = FakeGithubConnections()
    fake.installations = []
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body_code_only(),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 422
    assert response.json()["detail"] == "install octo on one repository"
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 1


@pytest.mark.anyio
async def test_code_only_connect_rejects_two_repos_in_one_installation(tmp_path):
    fake = FakeGithubConnections()
    fake.repositories[9001] = [
        {"id": 12345, "full_name": "Anchal-T/sqlparse", "permissions": WRITE},
        {"id": 67890, "full_name": "Anchal-T/octo", "permissions": WRITE},
    ]
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body_code_only(),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 409
    assert (
        response.json()["detail"]
        == "choose exactly one repository for octo, then try again"
    )
    # The website lets the person pick one of these.
    assert response.json()["repositories"] == [
        {"installation_id": 9001, "repo_id": 12345, "repo_full_name": "Anchal-T/sqlparse"},
        {"installation_id": 9001, "repo_id": 67890, "repo_full_name": "Anchal-T/octo"},
    ]
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 1


@pytest.mark.anyio
async def test_code_only_connect_rejects_two_installations_each_with_one_repo(tmp_path):
    fake = FakeGithubConnections()
    fake.installations = [
        {"id": 9001, "app_id": OCTO_APP_ID, "account": {"login": "Anchal-T"}},
        {"id": 9002, "app_id": OCTO_APP_ID, "account": {"login": "Other-Org"}},
    ]
    fake.repositories[9002] = [{"id": 67890, "full_name": "Other-Org/octo", "permissions": WRITE}]
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body_code_only(),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 409
    assert (
        response.json()["detail"]
        == "choose exactly one repository for octo, then try again"
    )
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 1


@pytest.mark.anyio
async def test_code_only_connect_ignores_installations_of_other_apps(tmp_path):
    fake = FakeGithubConnections()
    fake.installations = [
        {
            "id": 9001,
            "app_id": OCTO_APP_ID + 1,
            "account": {"login": "Anchal-T"},
        }
    ]
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=_body_code_only(),
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 422
    assert response.json()["detail"] == "install octo on one repository"
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 1


@pytest.mark.anyio
async def test_code_exchanged_once_per_request_for_code_only_path(tmp_path):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        first = await client.post(
            "/v1/connections",
            json=_body_code_only(),
            headers={"Authorization": "Bearer session"},
        )
        assert first.status_code == 200
        assert fake.oauth_requests == 1
        second = await client.post(
            "/v1/connections",
            json=_body_code_only(),
            headers={"Authorization": "Bearer session"},
        )

    assert second.status_code == 200
    assert fake.oauth_requests == 2
    assert _count_connections(runtime) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body",
    [
        {
            "code": CODE,
            "repo_id": 12345,
            "repo_full_name": "Anchal-T/sqlparse",
        },
        {"code": CODE, "repo_id": 12345},
        {"code": CODE, "repo_full_name": "Anchal-T/sqlparse"},
    ],
)
async def test_repo_fields_without_installation_id_are_rejected(tmp_path, body):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json=body,
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 422
    assert response.json()["detail"] == "send installation_id with the repo fields"
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 0


@pytest.mark.anyio
async def test_code_only_connect_requires_a_clerk_session(tmp_path):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime) as client:
        missing = await client.post("/v1/connections", json=_body_code_only())
        invalid = await client.post(
            "/v1/connections",
            json=_body_code_only(),
            headers={"Authorization": "Bearer not-a-jwt"},
        )

    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert get_connection(runtime.store, "user_1") is None
    assert _count_connections(runtime) == 0
    assert fake.oauth_requests == 0


@pytest.mark.anyio
async def test_code_only_connect_never_leaks_code_or_client_secret(tmp_path, caplog):
    fake = FakeGithubConnections()
    runtime = make_runtime(tmp_path, fake)

    with caplog.at_level("DEBUG"):
        async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
            connected = await client.post(
                "/v1/connections",
                json=_body_code_only(),
                headers={"Authorization": "Bearer session"},
            )
            fake.installations = []
            rejected = await client.post(
                "/v1/connections",
                json=_body_code_only(),
                headers={"Authorization": "Bearer session"},
            )

    assert connected.status_code == 200
    assert rejected.status_code == 422
    for response in (connected, rejected):
        assert CODE not in response.text
        assert CLIENT_SECRET not in response.text
    assert CODE not in caplog.text
    assert CLIENT_SECRET not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("permissions", [READ_ONLY, None, {"push": "yes"}])
@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"installation_id": 9001},
        {
            "installation_id": 9001,
            "repo_id": 12345,
            "repo_full_name": "Anchal-T/sqlparse",
        },
    ],
)
async def test_someone_who_can_only_read_a_repo_cannot_connect_it(
    tmp_path, fields, permissions
):
    fake = FakeGithubConnections()
    fake.repositories[9001][0]["permissions"] = permissions
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json={"code": CODE, **fields},
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 403
    assert response.json()["detail"] == "you need write access to that repository"
    assert _count_connections(runtime) == 0


@pytest.mark.anyio
async def test_repos_a_person_can_only_read_do_not_get_in_the_way(tmp_path):
    fake = FakeGithubConnections()
    fake.repositories[9001].append(
        {"id": 777, "full_name": "Other/read-only", "permissions": READ_ONLY}
    )
    runtime = make_runtime(tmp_path, fake)

    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json={"code": CODE},
            headers={"Authorization": "Bearer session"},
        )

    assert response.status_code == 200
    assert response.json()["repo_full_name"] == "Anchal-T/sqlparse"
