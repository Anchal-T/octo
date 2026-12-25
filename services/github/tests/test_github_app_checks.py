"""Checks and pull requests for the repositories people connect."""

import json
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from agentteam_contracts import AppCheckState

from services.github.app.connections import connect_repo
from services.github.app.main import build_runtime, create_app
from services.github.app.settings import APP_CHECKS_PER_DAY, GithubSettings
from services.github.tests.github_fakes import FakeGithub
from services.github.tests.test_github_prs_and_evidence import _rsa_pair

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
SHA = "a" * 40
INTERNAL = {"X-Octo-Internal": "example-internal-token"}
FINDING = "0123456789abcdef"
ARCHIVE = b"example archive bytes"


class World:
    """One configured repo, one connected repo owned by an organization."""

    def __init__(self, tmp_path, **settings):
        private, public = _rsa_pair()
        common = {
            "self_login": "octo-agent-team[bot]", "app_public_key_pem": public, "clock": lambda: NOW,
            "default_head_sha": SHA,
        }
        self.main = FakeGithub(repo="example-owner/main-app", repo_id=1, installation_id=9001, **common)
        self.shop = FakeGithub(
            repo="example-org/shop", repo_id=2, installation_id=9002, owner_type="Organization", **common
        )
        self.checks = {}
        self.workflow_calls = []
        self.workflow_up = True
        self.runtime = build_runtime(
            GithubSettings(
                **{
                    "app_id": "4242", "app_private_key": private, "repo": self.main.repo,
                    "approvers": ("example-owner",), "internal_token": INTERNAL["X-Octo-Internal"],
                    "sqlite_path": str(tmp_path / "github.sqlite"), "workflow_url": "http://workflow",
                    **settings,
                }
            ),
            transport=httpx.MockTransport(self.handle),
            clock=lambda: NOW,
        )
        self.app = create_app(self.runtime, clerk_verifier=self.who)
        self.connect("example-user", "example-org/shop", 2)

    def connect(self, user, repo, repo_id):
        connect_repo(
            self.runtime.store, clerk_user_id=user, installation_id=9002, repo_id=repo_id,
            repo_full_name=repo, now=NOW,
        )

    @staticmethod
    async def who(authorization):
        return (authorization or "").removeprefix("Bearer ")

    def handle(self, request):
        path = request.url.path
        if request.url.host == "workflow":
            return self.workflow(request)
        if request.url.host == "codeload.github.com":
            assert "authorization" not in request.headers
            return httpx.Response(200, content=ARCHIVE)
        if path == f"/repos/{self.shop.repo}/tarball/{SHA}":
            return httpx.Response(302, headers={"location": "https://codeload.github.com/example?token=example"})
        fake = self.shop if path.startswith((f"/repos/{self.shop.repo}", "/app/installations/9002")) else self.main
        return fake.handle(request)

    def workflow(self, request):
        self.workflow_calls.append((request.method, request.url.path))
        assert request.headers["x-octo-internal"] == INTERNAL["X-Octo-Internal"]
        if not self.workflow_up:
            return httpx.Response(503)
        if request.method == "POST":
            body = json.loads(request.content)
            state = AppCheckState(run_id=body["run_id"], repo=body["repo"], stage="using_app")
            self.checks[body["run_id"]] = state.model_dump(mode="json")
            return httpx.Response(202, json=self.checks[body["run_id"]])
        state = self.checks.get(request.url.path.rsplit("/", 1)[1])
        return httpx.Response(200, json=state) if state else httpx.Response(404)

    async def call(self, method, path, *, headers=None, json=None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test") as client:
            return await client.request(method, path, headers=headers or {}, json=json)


def offer(key="run-1"):
    return {
        "idempotency_key": key, "issue_id": f"octo-{FINDING}", "base_commit": SHA, "base_branch": "main",
        "title": "Photos are lost", "body": "Example body", "files": [{"path": "app.py", "content": "x = 1\n"}],
    }


@pytest.mark.anyio
async def test_a_connected_repo_that_is_not_a_fork_gets_a_draft_pr(tmp_path):
    world = World(tmp_path)
    assert world.shop.fork is False
    head = await world.call("GET", "/v1/repos/example-org/shop/head", headers=INTERNAL)
    assert head.json() == {"repo": "example-org/shop", "default_branch": "main", "head_sha": SHA}
    archive = await world.call("GET", f"/v1/repos/example-org/shop/archive/{SHA}", headers=INTERNAL)
    assert archive.content == ARCHIVE

    for _ in range(2):  # sent again after a lost answer
        response = await world.call("POST", "/v1/repos/example-org/shop/prs", headers=INTERNAL, json=offer())
        assert response.json()["outcome"] == "ok", response.text
    [pull] = world.shop.pulls.values()
    assert pull["draft"] is True
    assert pull["head"]["ref"] == f"agent/octo-{FINDING}"
    # An organization can't review, and GITHUB_APPROVERS are other people.
    assert not any(world.shop.review_requests.values())
    assert world.main.pulls == {}
    # The poller handles approvals of issue PRs only, so it must not see this one.
    assert world.runtime.store.list_open_pull_requests() == []


@pytest.mark.anyio
async def test_an_open_or_refused_pr_is_remembered_but_a_merged_one_is_not(tmp_path):
    world = World(tmp_path)
    path = f"/v1/repos/example-org/shop/offers/{FINDING}"
    assert (await world.call("GET", path, headers=INTERNAL)).json()["pr_number"] is None
    await world.call("POST", "/v1/repos/example-org/shop/prs", headers=INTERNAL, json=offer())
    [pull] = world.shop.pulls.values()
    assert (await world.call("GET", path, headers=INTERNAL)).json()["pr_number"] == pull["number"]
    pull["state"] = "closed"
    assert (await world.call("GET", path, headers=INTERNAL)).json()["pr_number"] == pull["number"]
    pull["merged_at"] = "2026-12-25T12:00:00Z"
    assert (await world.call("GET", path, headers=INTERNAL)).json()["pr_number"] is None


@pytest.mark.anyio
async def test_repo_routes_are_closed_without_the_token_and_for_strangers(tmp_path):
    world = World(tmp_path)
    path = "/v1/repos/example-org/shop/head"
    assert (await world.call("GET", path)).status_code == 401
    assert (await world.call("GET", path, headers={"X-Octo-Internal": "wrong"})).status_code == 401
    assert (await world.call("GET", "/v1/repos/example-org/other/head", headers=INTERNAL)).status_code == 404
    assert (await world.call("GET", "/v1/repos/andialbrecht/sqlparse/head", headers=INTERNAL)).status_code == 404
    closed = World(tmp_path / "closed", internal_token="")
    assert (await closed.call("GET", path, headers=INTERNAL)).status_code == 503


@pytest.mark.anyio
async def test_a_name_that_moved_to_another_repo_is_refused(tmp_path):
    world = World(tmp_path)
    world.shop.repo_id = 77
    response = await world.call("GET", "/v1/repos/example-org/shop/head", headers=INTERNAL)
    assert response.status_code == 404
    assert "connect it again" in response.json()["detail"]


@pytest.mark.anyio
async def test_people_start_and_follow_a_check_of_their_own_app(tmp_path):
    world = World(tmp_path)
    me, path = {"Authorization": "Bearer example-user"}, "/v1/connections/me/check"
    assert (await world.call("GET", path, headers={"Authorization": "Bearer stranger"})).status_code == 404
    assert (await world.call("GET", path, headers=me)).json() is None

    started = await world.call("POST", path, headers=me)
    assert started.status_code == 202
    run_id = started.json()["run_id"]
    assert run_id == "r2-20261225-1"
    # Asking again while it runs shows the same check.
    assert (await world.call("POST", path, headers=me)).json()["run_id"] == run_id
    assert (await world.call("GET", path, headers=me)).json()["stage"] == "using_app"
    assert [method for method, _ in world.workflow_calls].count("POST") == 1

    for _ in range(APP_CHECKS_PER_DAY):
        for state in world.checks.values():
            state |= {"stage": "done", "result": {"run_id": state["run_id"], "repo": state["repo"], "status": "completed"}}
        last = await world.call("POST", path, headers=me)
    assert last.status_code == 429


@pytest.mark.anyio
async def test_a_check_that_could_not_start_is_not_counted(tmp_path):
    world = World(tmp_path)
    me, path = {"Authorization": "Bearer example-user"}, "/v1/connections/me/check"
    world.workflow_up = False
    assert (await world.call("POST", path, headers=me)).status_code == 503
    world.workflow_up = True
    assert (await world.call("POST", path, headers=me)).json()["run_id"] == "r2-20261225-1"


@pytest.mark.anyio
async def test_polling_works_on_a_repo_that_is_not_a_fork(tmp_path):
    world = World(tmp_path)
    await world.runtime.poller.prepare()
    world.runtime.poller.settings = replace(world.runtime.settings, approvers=())
    world.main.owner_type = "Organization"
    with pytest.raises(RuntimeError, match="GITHUB_APPROVERS"):
        await world.runtime.poller.prepare()
