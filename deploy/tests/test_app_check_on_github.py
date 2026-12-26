"""A check that runs on GitHub's machines, from the button to the pull request.

The backend, the runner program and the identity tokens are the real ones. GitHub,
the model and Docker are stand-ins.
"""

import asyncio
import json
import re
import threading
import time
from datetime import timedelta
from pathlib import Path

import httpx
import jwt
import pytest
import yaml
from agentteam_contracts import ModelCallRequest
from cryptography.hazmat.primitives.asymmetric import rsa

from services.github.app import github_checks
from services.github.app.settings import (
    APP_CHECK_WORKFLOW,
    GithubSettings,
    SettingsError,
)
from services.github.tests.test_github_app_checks import NOW, World
from services.workflow.app.appcheck.bench import make_repo
from services.workflow.app.appcheck.on_github import Backend, main, run
from services.workflow.app.appcheck.run import Limits
from services.workflow.app.sandbox import LocalGitSandbox
from services.workflow.tests.app_check_fakes import Answers, FakeApp
from services.workflow.tests.test_app_check_run import ADD_A_NOTE, FIX, LOST

ME = {"Authorization": "Bearer example-user"}
CHECK = "/v1/connections/me/check"
RUN = "r2-20261225-1"
WORKFLOW = Path(__file__).parents[2] / ".github/workflows/app-check.yml"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def identity(*, key=KEY, **changes):
    claims = {
        "iss": "https://token.actions.githubusercontent.com", "aud": "octo",
        "iat": int(time.time()), "exp": int(time.time()) + 300,
        "repository": "example-org/shop", "repository_id": "2", "run_id": "555",
        "event_name": "repository_dispatch", "runner_environment": "github-hosted",
        "job_workflow_ref": APP_CHECK_WORKFLOW, **changes,
    }
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "example"})


class GithubWorld(World):
    def __init__(self, tmp_path, *, answers=None, edge_token="example-edge"):
        self.has_file = True
        self.dispatches = []
        self.dispatch_works = True
        self.now = NOW
        self.model = Answers(answers or {})
        self.model_calls = []
        super().__init__(tmp_path, app_checks_run_on="github", edge_token=edge_token)
        self.runtime.poller.clock = lambda: self.now

    def handle(self, request):
        path = request.url.path
        if request.url.host == "token.actions.githubusercontent.com":
            key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
            return httpx.Response(200, json={"keys": [{**key, "kid": "example"}]})
        if path == "/repos/example-org/shop/contents/.github/workflows/octo.yml":
            return httpx.Response(200 if self.has_file else 404, json={})
        if path == "/repos/example-org/shop/dispatches":
            if not self.dispatch_works:
                return httpx.Response(422, json={"message": "example"})
            self.dispatches.append(json.loads(request.content))
            return httpx.Response(204)
        return super().handle(request)

    def workflow(self, request):
        assert request.url.path == "/v1/app-checks/model"
        call = ModelCallRequest.model_validate_json(request.content)
        self.model_calls.append(call)
        try:
            return httpx.Response(200, json=self.model(call).model_dump(mode="json"))
        except KeyError:
            return httpx.Response(500)

    async def website(self, method, path=CHECK):
        return await self.call(method, path, headers={**ME, "x-edge-token": "example-edge"})

    async def runner(self, method, path, *, run_id=RUN, token=None, json=None):
        return await self.call(
            method, f"/v1/runner/{run_id}/{path}", json=json,
            headers={"Authorization": f"Bearer {token or identity()}"},
        )


class ToBackend(httpx.BaseTransport):
    """Carries the runner's requests to the backend app, and its token requests to GitHub."""

    def __init__(self, world):
        self.world = world
        self.lose_answers = 0

    def handle_request(self, request):
        if request.url.host == "token.example":
            assert request.headers["authorization"] == "Bearer example-request-secret"
            assert request.url.params["audience"] == "octo"
            return httpx.Response(200, json={"value": identity()})
        box = []

        async def forward():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.world.app), base_url="http://backend"
            ) as client:
                box.append(
                    await client.request(
                        request.method, request.url.path, content=request.read(),
                        headers={k: v for k, v in request.headers.items() if k != "host"},
                    )
                )

        worker = threading.Thread(target=lambda: asyncio.run(forward()))
        worker.start()
        worker.join()
        if self.lose_answers:
            self.lose_answers -= 1
            raise httpx.ReadError("example")
        return httpx.Response(box[0].status_code, content=box[0].content)


def run_on_github(world, tmp_path, *, app="lose", lose_answers=0):
    folder = tmp_path / "checkout"
    folder.mkdir()
    (folder / "app.txt").write_text(app + "\n")
    world.shop.refs["heads/main"] = make_repo(folder)
    FakeApp.starts = 0
    transport = ToBackend(world)
    transport.lose_answers = lose_answers
    with httpx.Client(transport=transport) as http:
        backend = Backend(
            RUN, http=http, base_url="http://backend", token_url="http://token.example/?v=1",
            token_secret="example-request-secret", sleep=lambda _s: None,
        )
        return run(
            folder, RUN, backend, launcher=FakeApp, limits=Limits(goals=1),
            sandbox=lambda bench, commit: LocalGitSandbox(repo_path=bench.repo(), base_commit=commit),
        )


@pytest.mark.parametrize("lose_answers", [0, 1])
def test_a_check_goes_from_the_button_to_a_pull_request(tmp_path, capsys, lose_answers):
    world = GithubWorld(tmp_path, answers=ADD_A_NOTE | LOST | FIX)
    started = asyncio.run(world.website("POST"))
    assert started.status_code == 202, started.text
    assert started.json()["stage"] == "waiting_for_github"
    assert world.dispatches == [{"event_type": "octo-check", "client_payload": {"run_id": RUN}}]
    # Asking again while it runs starts nothing.
    assert asyncio.run(world.website("POST")).json()["run_id"] == RUN
    assert len(world.dispatches) == 1

    assert run_on_github(world, tmp_path, lose_answers=lose_answers) == 0

    [pull] = world.shop.pulls.values()
    assert pull["draft"] is True
    assert pull["head"]["ref"].startswith("agent/octo-")
    state = asyncio.run(world.website("GET")).json()
    assert state["stage"] == "done"
    [finding] = state["result"]["findings"]
    assert (finding["status"], finding["pr_url"], finding["patch"]) == ("fixed", pull["html_url"], None)
    assert {(call.target, call.source, call.model) for call in world.model_calls} == {
        ("example-org/shop", "app_check", None)
    }
    # Anyone can read a public repo's log.
    log = capsys.readouterr().out
    assert "== fixing" in log
    for private in ("Notes are lost", "milk", "Keep notes", "example-request-secret"):
        assert private not in log


def test_the_owner_is_told_when_octo_itself_breaks(tmp_path, capsys):
    world = GithubWorld(tmp_path, answers={})  # every model call fails
    asyncio.run(world.website("POST"))
    assert run_on_github(world, tmp_path) == 1
    result = asyncio.run(world.website("GET")).json()["result"]
    assert result["status"] == "failed"
    assert "octo stopped" in capsys.readouterr().out


@pytest.mark.anyio
async def test_a_repo_without_the_workflow_file_is_told_how_to_add_it(tmp_path):
    world = GithubWorld(tmp_path)
    world.has_file = False
    response = await world.website("POST")
    assert response.status_code == 409
    setup = response.json()["detail"]
    assert setup["reason"] == "setup_needed"
    assert setup["path"] == ".github/workflows/octo.yml"
    assert setup["url"].startswith("https://github.com/example-org/shop/new/main?filename=.github%2Fworkflows%2Focto.yml&value=")
    caller = yaml.load(setup["content"], Loader=yaml.BaseLoader)
    assert caller["on"] == {"repository_dispatch": {"types": ["octo-check"]}}
    assert caller["jobs"]["check"]["uses"] == "Anchal-T/octo/.github/workflows/app-check.yml@main"
    # It must allow everything the called workflow asks for, and no more.
    called = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["check"]
    assert caller["permissions"] == called["permissions"] == {"contents": "read", "id-token": "write"}
    # Nothing was used up.
    world.has_file = True
    assert (await world.website("POST")).json()["run_id"] == RUN


@pytest.mark.anyio
async def test_a_check_github_refused_to_start_is_not_counted(tmp_path):
    world = GithubWorld(tmp_path)
    world.dispatch_works = False
    assert (await world.website("POST")).status_code == 502
    world.dispatch_works = True
    assert (await world.website("POST")).json()["run_id"] == RUN


@pytest.mark.anyio
async def test_a_repo_octo_lost_access_to_says_so(tmp_path):
    world = GithubWorld(tmp_path)
    world.shop.path_failures["/app/installations/9002/access_tokens"] = [(422, {})]
    response = await world.website("POST")
    assert response.status_code == 403
    assert "any more" in response.json()["detail"]
    assert (await world.website("POST")).json()["run_id"] == RUN  # access came back


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("token", "status"),
    [
        (lambda: "nonsense", 401),
        (lambda: identity(key=OTHER_KEY), 401),
        (lambda: identity(aud="sts.example.com"), 401),
        (lambda: identity(iss="https://example.com"), 401),
        (lambda: identity(exp=int(time.time()) - 60), 401),
        (lambda: identity(job_workflow_ref="example-org/shop/.github/workflows/mine.yml@refs/heads/main"), 403),
        (lambda: identity(job_workflow_ref=APP_CHECK_WORKFLOW.replace("main", "other")), 403),
        (lambda: identity(runner_environment="self-hosted"), 403),
        (lambda: identity(event_name="push"), 403),
        (lambda: identity(repository_id="3"), 404),
    ],
)
async def test_only_octos_own_run_in_that_repo_gets_in(tmp_path, token, status):
    world = GithubWorld(tmp_path)
    await world.website("POST")
    assert (await world.runner("POST", "start", token=token())).status_code == status
    assert (await world.runner("POST", "start")).status_code == 200


@pytest.mark.anyio
async def test_a_check_belongs_to_one_run_and_ends_once(tmp_path):
    world = GithubWorld(tmp_path)
    assert (await world.runner("POST", "start")).status_code == 404  # nobody asked for it
    await world.website("POST")
    call = {"stage": "using_app"}
    assert (await world.runner("POST", "stage", json=call)).status_code == 409  # not begun
    assert (await world.runner("POST", "start")).status_code == 200
    assert (await world.runner("POST", "start")).status_code == 200  # its answer was lost
    assert (await world.runner("POST", "start", token=identity(run_id="556"))).status_code == 409
    assert (await world.runner("POST", "stage", json=call)).status_code == 204
    assert (await world.website("GET")).json()["stage"] == "using_app"

    # Whatever name the run gives itself, the result is filed under the real one.
    result = {"run_id": "someone-else", "repo": "someone/else", "status": "completed"}
    assert (await world.runner("POST", "finish", json=result)).status_code == 204
    assert (await world.runner("POST", "finish", json=result | {"status": "failed"})).status_code == 204
    done = (await world.website("GET")).json()["result"]
    assert (done["run_id"], done["repo"], done["status"]) == (RUN, "example-org/shop", "completed")
    assert (await world.runner("POST", "start")).status_code == 409
    assert (await world.runner("POST", "stage", json=call)).status_code == 409


@pytest.mark.anyio
async def test_what_a_run_may_ask_for_is_limited(tmp_path, monkeypatch):
    world = GithubWorld(tmp_path, answers=ADD_A_NOTE)
    monkeypatch.setattr(github_checks, "MODEL_CALLS_PER_CHECK", 2)
    await world.website("POST")
    await world.runner("POST", "start")
    call = {
        "run_id": RUN, "step": "plan:0", "role": "reproducer", "taint": 0, "source": "github_issue",
        "model": "an-expensive-model", "messages": [{"role": "user", "content": "hi"}],
    }
    assert (await world.runner("POST", "model", json=call | {"run_id": "other"})).status_code == 422
    assert (await world.runner("POST", "model", json=call | {"role": "triager"})).status_code == 422
    assert [(await world.runner("POST", "model", json=call)).status_code for _ in range(3)] == [200, 200, 429]
    assert {(c.model, c.source, c.taint) for c in world.model_calls} == {(None, "app_check", 2)}

    pull = {
        "idempotency_key": f"{RUN}:0123456789abcdef:open-pr", "issue_id": "octo-0123456789abcdef",
        "base_commit": "a" * 40, "base_branch": "main", "title": "Example",
        "files": [{"path": "app.txt", "content": "x\n"}],
    }
    for change in (
        {"issue_id": "gh-1-1"},
        {"idempotency_key": "other"},
        {"files": [{"path": ".github/workflows/octo.yml", "content": "x"}]},
    ):
        assert (await world.runner("POST", "prs", json=pull | change)).status_code == 422
    assert world.shop.pulls == {}
    big = await world.runner("POST", "stage", json={"stage": "x" * github_checks.MAX_BODY_BYTES})
    assert big.status_code == 413


@pytest.mark.anyio
async def test_a_check_that_went_quiet_ends_and_a_new_one_can_start(tmp_path):
    world = GithubWorld(tmp_path)
    await world.website("POST")
    world.now = NOW + timedelta(minutes=16)
    state = (await world.website("GET")).json()
    assert state["result"]["status"] == "failed"
    assert "Actions is turned on" in state["result"]["reason"]
    assert (await world.runner("POST", "start")).status_code == 409
    assert (await world.website("POST")).json()["run_id"] == "r2-20261225-2"


@pytest.mark.anyio
async def test_the_runner_routes_do_not_exist_when_checks_run_on_the_server(tmp_path):
    world = World(tmp_path, edge_token="example-edge")
    assert (await world.call("POST", f"/v1/runner/{RUN}/start")).status_code == 404
    assert (await world.call("GET", CHECK)).status_code == 401  # everything else still needs it


def test_the_workflow_gives_the_app_nothing():
    text = WORKFLOW.read_text()
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert workflow["on"] == {"workflow_call": ""}, "an input would let a caller redirect the identity token"
    assert workflow["permissions"] == {}
    job = workflow["jobs"]["check"]
    assert job["runs-on"] == "ubuntu-24.04"
    assert int(job["timeout-minutes"]) < github_checks.WAIT_FOR_STAGE.total_seconds() / 60
    used = set(re.findall(r"\$\{\{\s*(.*?)\s*\}\}", text))
    assert used == {"job.workflow_repository", "job.workflow_sha", "github.event.client_payload.run_id"}
    for step in job["steps"]:
        assert "${{" not in step.get("run", "")
        if "uses" in step:
            assert len(step["uses"].partition("@")[2].split()[0]) == 40
        if "actions/checkout" in step.get("uses", ""):
            assert step["with"]["persist-credentials"] == "false"
    names = [name for step in job["steps"] for name in step.get("env", {})]
    assert names == ["OCTO_BACKEND", "OCTO_RUN_ID"]


def test_the_runner_says_what_is_missing(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["on_github", "."])
    for name in ("OCTO_RUN_ID", "OCTO_BACKEND", "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert main() == 2
    assert "ACTIONS_ID_TOKEN_REQUEST_URL" in capsys.readouterr().out


def test_settings_for_checks_on_github():
    app = {"GITHUB_APP_ID": "1", "GITHUB_REPO": "example/app", "APP_CHECKS_RUN_ON": "github"}
    assert GithubSettings.from_env({}).app_checks_run_on == "server"
    assert GithubSettings.from_env(app).app_check_workflow == APP_CHECK_WORKFLOW
    with pytest.raises(SettingsError, match="APP_CHECKS_RUN_ON"):
        GithubSettings(token="t", repo="example/app", app_checks_run_on="github").validate_for_start()
    with pytest.raises(SettingsError, match="APP_CHECK_WORKFLOW"):
        GithubSettings(token="t", repo="example/app", app_check_workflow="nonsense").validate_for_start()
