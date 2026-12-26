"""The GitHub service behind Vercel must refuse callers that did not come through Vercel.

Railway gives the service a public address. Vercel's route adds the secret in the
`x-edge-token` header, so every request without it, or with a different value, is
refused before any route runs. The other octo services use OCTO_INTERNAL_TOKEN
instead, and the health check stays open. The check is off when GITHUB_EDGE_TOKEN is unset, which
keeps local runs and the test suite unchanged.
"""

from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest

from services.github.app import main
from services.github.app.main import build_runtime, close_runtime, create_app
from services.github.app.settings import GithubSettings

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
EDGE = "edge-secret-looking-value-0123456789"
INTERNAL = "example-internal-token"


def _runtime(tmp_path, edge_token: str):
    settings = GithubSettings(
        token="test-token",
        repo="Anchal-T/octo",
        sqlite_path=str(tmp_path / "github.sqlite"),
        edge_token=edge_token,
        internal_token=INTERNAL,
    )

    async def sleep(_seconds):
        return None

    return build_runtime(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(404)),
        clock=lambda: NOW,
        sleep=sleep,
    )


async def _client(tmp_path, edge_token: str):
    runtime = _runtime(tmp_path, edge_token)
    app = create_app(runtime)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    return client, runtime


@pytest.mark.anyio
async def test_a_request_without_the_edge_token_is_refused(tmp_path):
    client, runtime = await _client(tmp_path, EDGE)
    try:
        for path in ("/v1/activity", "/v1/connections/me", "/v1/prs"):
            response = await client.get(path)
            assert response.status_code == 401, path
            assert response.json() == {"detail": "edge token required"}
    finally:
        await client.aclose()
        await close_runtime(runtime)


@pytest.mark.anyio
async def test_a_wrong_edge_token_is_refused(tmp_path):
    client, runtime = await _client(tmp_path, EDGE)
    try:
        response = await client.get("/v1/issues", headers={"x-edge-token": "guess"})
        assert response.status_code == 401
    finally:
        await client.aclose()
        await close_runtime(runtime)


@pytest.mark.anyio
async def test_the_right_edge_token_reaches_the_route(tmp_path):
    client, runtime = await _client(tmp_path, EDGE)
    try:
        response = await client.get("/v1/issues", headers={"x-edge-token": EDGE})
        assert response.status_code == 200
    finally:
        await client.aclose()
        await close_runtime(runtime)


@pytest.mark.anyio
async def test_without_a_configured_token_nothing_is_refused(tmp_path):
    client, runtime = await _client(tmp_path, "")
    try:
        response = await client.get("/v1/issues")
        assert response.status_code == 200
    finally:
        await client.aclose()
        await close_runtime(runtime)


@pytest.mark.anyio
async def test_the_health_check_stays_open(tmp_path):
    client, runtime = await _client(tmp_path, EDGE)
    try:
        assert (await client.get("/healthz")).status_code == 200
    finally:
        await client.aclose()
        await close_runtime(runtime)


@pytest.mark.anyio
async def test_the_other_octo_services_get_in_with_the_internal_token(tmp_path):
    client, runtime = await _client(tmp_path, EDGE)
    try:
        for given, status in ((INTERNAL, 200), ("guess", 401), ("", 401)):
            response = await client.get("/v1/issues", headers={"x-octo-internal": given})
            assert response.status_code == status, given
    finally:
        await client.aclose()
        await close_runtime(runtime)


@pytest.mark.anyio
async def test_an_unset_internal_token_lets_nobody_in(tmp_path):
    client, runtime = await _client(tmp_path, EDGE)
    runtime.settings = replace(runtime.settings, internal_token="")
    try:
        response = await client.get("/v1/issues", headers={"x-octo-internal": ""})
        assert response.status_code == 401
    finally:
        await client.aclose()
        await close_runtime(runtime)


@pytest.mark.anyio
async def test_polling_mode_enforces_the_token_too(tmp_path, monkeypatch):
    """Polling builds its runtime at startup, after the app object exists."""
    runtime = _runtime(tmp_path, EDGE)

    async def nothing(*_args):
        return None

    monkeypatch.setattr(runtime.poller, "prepare", nothing)
    monkeypatch.setattr(runtime.poller, "run_forever", nothing)
    monkeypatch.setattr(main, "build_runtime", lambda _settings: runtime)
    monkeypatch.setenv("GITHUB_REPO", "Anchal-T/octo")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    for name in ("GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_INSTALLATION_ID"):
        monkeypatch.delenv(name, raising=False)
    app = create_app()

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        assert (await client.get("/v1/issues")).status_code == 401
        allowed = await client.get("/v1/issues", headers={"x-edge-token": EDGE})
        assert allowed.status_code == 200


def test_the_edge_token_is_read_from_the_environment_and_hidden_in_repr():
    settings = GithubSettings.from_env({"GITHUB_EDGE_TOKEN": EDGE, "GITHUB_REPO": "a/b"})

    assert settings.edge_token == EDGE
    assert EDGE not in repr(settings)


def test_an_unset_edge_token_is_empty_not_a_default_secret():
    assert GithubSettings.from_env({"GITHUB_REPO": "a/b"}).edge_token == ""


@pytest.mark.anyio
async def test_octo_starts_and_recovers_when_its_own_repo_cannot_be_opened(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path, "")  # GitHub answers 404 to everything
    monkeypatch.setattr(main, "build_runtime", lambda settings: runtime)
    monkeypatch.setattr(main.GithubSettings, "from_env", lambda: runtime.settings)
    tries = []
    prepare = runtime.poller.prepare

    async def counted():
        tries.append(1)
        await prepare()

    monkeypatch.setattr(runtime.poller, "prepare", counted)
    app = create_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/healthz")).status_code == 200
        for _ in range(200):
            if len(tries) > 2:
                break
            await main.asyncio.sleep(0.01)
    assert len(tries) > 2, "the poll loop tries again"
