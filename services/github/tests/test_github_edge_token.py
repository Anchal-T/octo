"""The GitHub service behind Vercel must refuse callers that did not come through Vercel.

Railway gives the service a public address. Vercel's route adds the secret in the
`x-edge-token` header, so every request without it, or with a different value, is
refused before any route runs. The check is off when GITHUB_EDGE_TOKEN is unset, which
keeps local runs and the test suite unchanged.
"""

from datetime import UTC, datetime

import httpx
import pytest

from services.github.app.main import build_runtime, close_runtime, create_app
from services.github.app.settings import GithubSettings

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
EDGE = "edge-secret-looking-value-0123456789"


def _runtime(tmp_path, edge_token: str):
    settings = GithubSettings(
        token="test-token",
        repo="Anchal-T/octo",
        sqlite_path=str(tmp_path / "github.sqlite"),
        edge_token=edge_token,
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
        for path in ("/healthz", "/v1/connections/me", "/v1/prs"):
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
        response = await client.get("/healthz", headers={"x-edge-token": "guess"})
        assert response.status_code == 401
    finally:
        await client.aclose()
        await close_runtime(runtime)


@pytest.mark.anyio
async def test_the_right_edge_token_reaches_the_route(tmp_path):
    client, runtime = await _client(tmp_path, EDGE)
    try:
        response = await client.get("/healthz", headers={"x-edge-token": EDGE})
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
    finally:
        await client.aclose()
        await close_runtime(runtime)


@pytest.mark.anyio
async def test_without_a_configured_token_nothing_is_refused(tmp_path):
    client, runtime = await _client(tmp_path, "")
    try:
        response = await client.get("/healthz")
        assert response.status_code == 200
    finally:
        await client.aclose()
        await close_runtime(runtime)


def test_the_edge_token_is_read_from_the_environment_and_hidden_in_repr():
    settings = GithubSettings.from_env({"GITHUB_EDGE_TOKEN": EDGE, "GITHUB_REPO": "a/b"})

    assert settings.edge_token == EDGE
    assert EDGE not in repr(settings)


def test_an_unset_edge_token_is_empty_not_a_default_secret():
    assert GithubSettings.from_env({"GITHUB_REPO": "a/b"}).edge_token == ""
