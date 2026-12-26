"""The workflow must get past the github service's edge token check."""

import asyncio
from dataclasses import replace

import httpx

from services.workflow.app import issue_run_v2


def test_github_calls_carry_the_internal_token(monkeypatch):
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["x-octo-internal"])
        return httpx.Response(200, json={})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        issue_run_v2.httpx,
        "AsyncClient",
        lambda **options: real_client(**options, transport=httpx.MockTransport(answer)),
    )
    monkeypatch.setattr(
        issue_run_v2,
        "settings",
        replace(issue_run_v2.settings, octo_internal_token="example-internal-token"),
    )

    asyncio.run(issue_run_v2.call_github_api("GET", "/v1/repo/head"))

    assert seen == ["example-internal-token"]
