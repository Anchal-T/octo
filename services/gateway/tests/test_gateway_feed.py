"""Public read-only feed: GET /v1/public/feed, tested at the HTTP seam.

Upstreams (github GET /v1/activity, workflow GET /v2/issues/{id}/progress) are
served by httpx.MockTransport. All issues, titles, keys, PRs and evidence below
are example data, not real runs.
"""

import ast
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from services.gateway.app.main import create_app
from services.gateway.app.settings import GatewaySettings, SettingsError

REPO = "Anchal-T/sqlparse"
NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
ORIGIN = "http://localhost:5173"


def _at(minutes_ago: int) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def _activity_item(
    number,
    state,
    *,
    attempt=1,
    result_status=None,
    title=None,
    minutes_ago=0,
    pull_request=None,
):
    return {
        "issue_key": f"gh-1450220110-{number}",
        "number": number,
        "attempt": attempt,
        "state": state,
        "result_status": result_status,
        "title": title if title is not None else f"Example issue {number}",
        "submitted_at": _at(minutes_ago + 30),
        "finished_at": None,
        "activity_at": _at(minutes_ago),
        "pull_request": pull_request,
    }


def _example_pr(number=15, *, decision="pending", evidence=True, title=None):
    return {
        "number": number,
        "state": "open",
        "decision": decision,
        "updated_at": _at(10),
        "decided_at": None,
        "title": title or "fix(parser-tree): Example issue 10",
        "additions": 7,
        "deletions": 1,
        "evidence": {
            "repro_failed_before": True,
            "repro_passed_after": True,
            "suite_passed": True,
            "suite_summary": "12 passed, 1 xfailed in 0.40s",
            "reviewer_verdict": "approve",
            "triage": {"kind": "bug", "priority": "medium", "area": "parser-tree"},
        }
        if evidence
        else None,
    }


def _progress(
    number, *, attempt=1, state="running", step=None, outcome=None, triage=None
):
    return {
        "issue_id": f"gh-1450220110-{number}",
        "attempt": attempt,
        "state": state,
        "outcome": outcome,
        "step": step,
        "triage": triage,
    }


class Upstreams:
    """Example github and workflow upstreams with call counters and outages."""

    def __init__(self, items=(), progress=None, repo=REPO):
        self.repo = repo
        self.items = list(items)
        self.progress = dict(progress or {})
        self.github_down = False
        self.workflow_down = False
        self.github_body = None
        self.activity_calls = 0
        self.progress_calls = 0
        self.requests = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET"
        if request.url.host == "github":
            assert request.url.path == "/v1/activity"
            assert request.url.params["limit"] == "50"
            self.activity_calls += 1
            if self.github_down:
                raise httpx.ConnectError("github is down")
            if self.github_body is not None:
                return httpx.Response(200, content=self.github_body)
            return httpx.Response(200, json={"repo": self.repo, "items": self.items})
        if request.url.host == "workflow":
            self.progress_calls += 1
            if self.workflow_down:
                return httpx.Response(503, json={"detail": "unavailable"})
            parts = request.url.path.split("/")
            assert parts[:3] == ["", "v2", "issues"] and parts[4] == "progress"
            key = (parts[3], int(request.url.params["attempt"]))
            if key not in self.progress:
                return httpx.Response(404, json={"detail": "Workflow run not found"})
            return httpx.Response(200, json=self.progress[key])
        pytest.fail(f"unexpected upstream {request.url}")


class Clock:
    def __init__(self):
        self.now = NOW
        self.mono = 1000.0

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.mono += seconds


def _settings(**overrides):
    values = {
        "public_repo": REPO,
        "allowed_origins": ("http://localhost:5173", "http://localhost:4173"),
        "cache_s": 30.0,
        "github_url": "http://github:8003",
        "workflow_url": "http://workflow:8002",
        "upstream_timeout_s": 5.0,
    }
    values.update(overrides)
    return GatewaySettings(**values)


def _client(upstreams, clock=None, **overrides):
    clock = clock or Clock()
    app = create_app(
        _settings(**overrides),
        transport=httpx.MockTransport(upstreams.handle),
        clock=lambda: clock.now,
        monotonic=lambda: clock.mono,
    )
    return TestClient(app, raise_server_exceptions=False), clock


def _feed(client, **params):
    return client.get("/v1/public/feed", params=params)


ITEM_KEYS = {
    "issue_number",
    "issue_title",
    "issue_url",
    "stage",
    "status",
    "triage",
    "pull_request",
    "evidence",
    "updated_at",
}


def test_feed_matches_the_public_contract_newest_first():
    upstreams = Upstreams(
        items=[
            _activity_item(8, "finished", result_status="approved", minutes_ago=90),
            _activity_item(
                10, "submitted", attempt=3, minutes_ago=10, pull_request=_example_pr()
            ),
            _activity_item(12, "submitted", minutes_ago=5),
        ],
        progress={
            ("gh-1450220110-12", 1): _progress(
                12,
                step="fix",
                triage={"kind": "bug", "priority": "high", "area": "lexer"},
            ),
            ("gh-1450220110-10", 3): _progress(
                10, attempt=3, state="awaiting_approval", step="pull_request"
            ),
        },
    )
    client, _ = _client(upstreams)
    with client:
        response = _feed(client)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"repo", "generated_at", "items"}
    assert body["repo"] == REPO
    assert body["generated_at"] == "2026-12-23T12:00:00Z"
    assert [item["issue_number"] for item in body["items"]] == [12, 10, 8]
    assert all(set(item) == ITEM_KEYS for item in body["items"])
    assert body["items"][1] == {
        "issue_number": 10,
        "issue_title": "Example issue 10",
        "issue_url": "https://github.com/Anchal-T/sqlparse/issues/10",
        "stage": "pull_request",
        "status": "awaiting_approval",
        "triage": {"kind": "bug", "priority": "medium", "area": "parser-tree"},
        "pull_request": {
            "number": 15,
            "url": "https://github.com/Anchal-T/sqlparse/pull/15",
            "title": "fix(parser-tree): Example issue 10",
            "additions": 7,
            "deletions": 1,
        },
        "evidence": {
            "repro_failed_before": True,
            "repro_passed_after": True,
            "suite": "12 passed, 1 xfailed",
            "reviewer_verdict": "approve",
        },
        "updated_at": "2026-12-23T11:50:00Z",
    }
    assert body["items"][0]["stage"] == "fix"
    assert body["items"][0]["status"] == "running"
    assert body["items"][0]["triage"] == {
        "kind": "bug",
        "priority": "high",
        "area": "lexer",
    }
    assert (body["items"][2]["stage"], body["items"][2]["status"]) == (
        "done",
        "approved",
    )


def test_fields_the_backend_cannot_source_are_null_not_guessed():
    pr_without_details = {
        **_example_pr(evidence=False),
        "title": None,
        "additions": None,
        "deletions": None,
    }
    upstreams = Upstreams(
        items=[
            {**_activity_item(7, "submitted"), "title": None},
            _activity_item(
                9, "submitted", minutes_ago=3, pull_request=pr_without_details
            ),
        ],
        progress={("gh-1450220110-7", 1): _progress(7, step=None)},
    )
    client, _ = _client(upstreams)
    with client:
        items = _feed(client).json()["items"]

    no_pr, pr_only = items
    assert no_pr["issue_title"] is None
    assert (no_pr["stage"], no_pr["status"]) == (None, "running")
    assert no_pr["triage"] is None
    assert no_pr["pull_request"] is None
    assert no_pr["evidence"] is None
    assert pr_only["triage"] is None
    assert pr_only["evidence"] is None
    assert pr_only["pull_request"] == {
        "number": 15,
        "url": "https://github.com/Anchal-T/sqlparse/pull/15",
        "title": None,
        "additions": None,
        "deletions": None,
    }
    # No progress and only the github record: a PR awaiting review.
    assert (pr_only["stage"], pr_only["status"]) == (
        "pull_request",
        "awaiting_approval",
    )


@pytest.mark.parametrize(
    ("state", "result_status", "progress", "pr", "expected"),
    [
        ("finished", "approved", None, None, ("done", "approved")),
        ("finished", "rejected", None, None, ("done", "rejected")),
        ("finished", "failed", None, None, ("stopped", "failed")),
        ("finished", "quota_exhausted", None, None, ("stopped", "failed")),
        ("finished", "throttled", None, None, ("stopped", "failed")),
        ("finished", "committed", None, None, ("done", None)),
        ("failed", None, None, None, ("stopped", "failed")),
        (
            "submitted",
            None,
            {"state": "running", "step": "triage"},
            None,
            ("triage", "running"),
        ),
        (
            "submitted",
            None,
            {"state": "suspended", "step": "reproduce"},
            None,
            ("reproduce", "running"),
        ),
        (
            "submitted",
            None,
            {"state": "timed_wait", "step": "test"},
            None,
            ("test", "waiting"),
        ),
        (
            "submitted",
            None,
            {"state": "paused", "step": "fix"},
            None,
            ("fix", "waiting"),
        ),
        (
            "submitted",
            None,
            {"state": "awaiting_approval", "step": "pull_request"},
            None,
            ("pull_request", "awaiting_approval"),
        ),
        ("submitted", None, {"state": "dead_letter"}, None, ("stopped", "failed")),
        (
            "submitted",
            None,
            {"state": "completed", "outcome": "rejected"},
            None,
            ("done", "rejected"),
        ),
        (
            "submitted",
            None,
            {"state": "quota_stop", "outcome": "quota_exhausted"},
            None,
            ("stopped", "failed"),
        ),
        ("submitted", None, {"state": "history_only"}, None, (None, "running")),
        ("submitted", None, None, None, (None, "running")),
        ("submitted", None, None, "approved", ("pull_request", "approved")),
        ("cancelled", None, None, None, (None, None)),
    ],
)
def test_stage_and_status_come_from_recorded_state_only(
    state, result_status, progress, pr, expected
):
    item = _activity_item(
        11,
        state,
        result_status=result_status,
        pull_request=None if pr is None else _example_pr(decision=pr),
    )
    upstreams = Upstreams(
        items=[item],
        progress={}
        if progress is None
        else {("gh-1450220110-11", 1): {**_progress(11), "state": None, **progress}},
    )
    client, _ = _client(upstreams)
    with client:
        only = _feed(client).json()["items"][0]

    assert (only["stage"], only["status"]) == expected


def test_titles_are_plain_text_without_control_characters_and_capped():
    hostile = "Bad\x00\x1b[31m title\u202e\twith\ncontrols <b>kept as text</b>\u200b"
    upstreams = Upstreams(
        items=[
            _activity_item(
                13,
                "submitted",
                title=hostile,
                pull_request=_example_pr(title="fix: " + "x" * 400),
            ),
            _activity_item(14, "submitted", minutes_ago=1, title="y" * 300),
        ]
    )
    client, _ = _client(upstreams)
    with client:
        items = _feed(client).json()["items"]

    assert items[0]["issue_title"] == "Bad[31m title with controls <b>kept as text</b>"
    assert items[0]["pull_request"]["title"] == ("fix: " + "x" * 400)[:200]
    assert items[1]["issue_title"] == "y" * 200


def test_cors_allows_only_listed_origins_for_get_without_credentials():
    client, _ = _client(Upstreams())
    with client:
        allowed = client.get("/v1/public/feed", headers={"Origin": ORIGIN})
        preview = client.get(
            "/v1/public/feed", headers={"Origin": "http://localhost:4173"}
        )
        denied = client.get(
            "/v1/public/feed", headers={"Origin": "https://evil.example"}
        )
        preflight = client.options(
            "/v1/public/feed",
            headers={"Origin": ORIGIN, "Access-Control-Request-Method": "GET"},
        )
        write_preflight = client.options(
            "/v1/public/feed",
            headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"},
        )
        other_preflight = client.options(
            "/v1/public/feed",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert allowed.headers["access-control-allow-origin"] == ORIGIN
    assert preview.headers["access-control-allow-origin"] == "http://localhost:4173"
    assert "access-control-allow-origin" not in denied.headers
    assert "access-control-allow-credentials" not in allowed.headers
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-methods"] == "GET"
    assert "access-control-allow-credentials" not in preflight.headers
    assert write_preflight.status_code == 400
    assert other_preflight.status_code == 400


def test_feed_is_cached_so_public_traffic_does_not_reach_upstreams():
    upstreams = Upstreams(items=[_activity_item(12, "submitted")])
    client, clock = _client(upstreams)
    with client:
        first = _feed(client)
        for _ in range(5):
            assert _feed(client).json() == first.json()
        clock.advance(29)
        _feed(client)
        assert (upstreams.activity_calls, upstreams.progress_calls) == (1, 1)
        clock.advance(2)
        refreshed = _feed(client)

    assert (upstreams.activity_calls, upstreams.progress_calls) == (2, 2)
    assert refreshed.json()["generated_at"] == "2026-12-23T12:00:31Z"
    assert first.headers["cache-control"] == "public, max-age=30"


@pytest.mark.parametrize("outage", ["github", "workflow", "bad_json"])
def test_stale_feed_keeps_its_generated_at_when_an_upstream_fails(outage):
    upstreams = Upstreams(items=[_activity_item(12, "submitted")])
    client, clock = _client(upstreams)
    with client:
        first = _feed(client).json()
        clock.advance(31)
        if outage == "github":
            upstreams.github_down = True
        elif outage == "workflow":
            upstreams.workflow_down = True
        else:
            upstreams.github_body = b"{not json"
        stale = _feed(client)
        calls = upstreams.activity_calls
        again = _feed(client)

    assert stale.status_code == 200
    assert stale.json() == first
    assert stale.json()["generated_at"] == "2026-12-23T12:00:00Z"
    assert again.json() == first
    assert upstreams.activity_calls == calls  # failures back off for cache_s


@pytest.mark.parametrize("outage", ["github", "workflow", "bad_json", "repo"])
def test_no_feed_yet_is_503_feed_unavailable_without_a_trace(outage):
    upstreams = Upstreams(items=[_activity_item(12, "submitted")])
    if outage == "github":
        upstreams.github_down = True
    elif outage == "workflow":
        upstreams.workflow_down = True
    elif outage == "bad_json":
        upstreams.github_body = b'{"repo": "Anchal-T/sqlparse", "items": [{}]}'
    else:
        upstreams.repo = "someone-else/sqlparse"
    client, _ = _client(upstreams)
    with client:
        response = _feed(client)

    assert response.status_code == 503
    assert response.json() == {"error": "feed_unavailable"}
    assert "Traceback" not in response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("params", "status", "count"),
    [
        ({}, 200, 20),
        ({"limit": 1}, 200, 1),
        ({"limit": 50}, 200, 25),
        ({"limit": 0}, 422, None),
        ({"limit": 51}, 422, None),
        ({"limit": "many"}, 422, None),
    ],
)
def test_limit_is_bounded_1_to_50_with_default_20(params, status, count):
    upstreams = Upstreams(
        items=[
            _activity_item(number, "submitted", minutes_ago=number)
            for number in range(1, 26)
        ]
    )
    client, _ = _client(upstreams)
    with client:
        response = _feed(client, **params)

    assert response.status_code == status
    if count is None:
        assert response.json() == {"error": "invalid_request"}
        assert "many" not in response.text
    else:
        numbers = [item["issue_number"] for item in response.json()["items"]]
        assert numbers == list(range(1, count + 1))


def test_public_output_omits_internal_fields_and_hosts():
    upstreams = Upstreams(
        items=[_activity_item(10, "submitted", attempt=3, pull_request=_example_pr())],
        progress={
            ("gh-1450220110-10", 3): _progress(
                10, attempt=3, state="awaiting_approval", step="pull_request"
            )
        },
    )
    client, _ = _client(upstreams)
    with client:
        response = _feed(client)

    for private in (
        "gh-1450220110",
        "attempt",
        "github:8003",
        "workflow",
        "suite_passed",
    ):
        assert private not in response.text


def test_gateway_has_no_write_routes_and_no_restate_handlers():
    client, _ = _client(Upstreams(items=[_activity_item(12, "submitted")]))
    with client:
        for method in ("post", "put", "patch", "delete"):
            response = getattr(client, method)("/v1/public/feed")
            assert response.status_code == 405
        health = client.get("/healthz")

    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    methods = {
        method
        for route in client.app.routes
        for method in (getattr(route, "methods", None) or {"MOUNT"})
    }
    assert methods <= {"GET", "HEAD"}


def test_gateway_imports_only_the_shared_packages():
    app_dir = Path(__file__).parents[1] / "app"
    for path in app_dir.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            for name in names:
                assert not name.startswith("services.") or name.startswith(
                    "services.gateway."
                ), f"{path.name} imports {name}"
                assert name.split(".")[0] not in {"restate", "psycopg", "sqlite3"}


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"GATEWAY_ALLOWED_ORIGINS": "*"}, "GATEWAY_ALLOWED_ORIGINS"),
        (
            {"GATEWAY_ALLOWED_ORIGINS": "http://localhost:5173/path"},
            "GATEWAY_ALLOWED_ORIGINS",
        ),
        ({"GATEWAY_PUBLIC_REPO": "not a repo"}, "GATEWAY_PUBLIC_REPO"),
        ({"GATEWAY_CACHE_S": "0"}, "GATEWAY_CACHE_S"),
        ({"GITHUB_URL": "file:///etc/passwd"}, "GITHUB_URL"),
    ],
)
def test_settings_reject_unsafe_values(env, message):
    with pytest.raises(SettingsError, match=message):
        GatewaySettings.from_env(env)


def test_settings_defaults():
    settings = GatewaySettings.from_env({})

    assert settings.public_repo == "Anchal-T/sqlparse"
    assert settings.allowed_origins == (
        "http://localhost:5173",
        "http://localhost:4173",
    )
    assert settings.cache_s == 30
    assert settings.github_url == "http://github:8003"
    assert settings.workflow_url == "http://workflow:8002"


def test_only_the_github_service_is_sent_the_internal_token():
    upstreams = Upstreams([_activity_item(10, "submitted")])
    settings = GatewaySettings.from_env({"OCTO_INTERNAL_TOKEN": "example-internal-token"})
    app = create_app(settings, transport=httpx.MockTransport(upstreams.handle))

    async def read():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.get("/v1/public/feed")

    asyncio.run(read())

    sent = {r.url.host: r.headers.get("x-octo-internal") for r in upstreams.requests}
    assert sent == {"github": "example-internal-token", "workflow": None}
    assert "example-internal-token" not in repr(settings)
