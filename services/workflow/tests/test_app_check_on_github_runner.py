"""What the program on GitHub's machine does with a push, a pull request and a request.

The backend and the engine are stand-ins; the runner and git are real.
"""

import json
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest
import yaml
from agentteam_contracts import (
    AppCheckResult,
    AppCheckStart,
    AppJourney,
    ModelCallRequest,
)

from services.workflow.app.appcheck import on_github
from services.workflow.app.appcheck.bench import git, make_repo
from services.workflow.tests.app_check_fakes import FakeApp

RUN = "p2-555-1"
SHA = "a" * 40
WORKFLOW = Path(__file__).parents[3] / ".github/workflows/app-check.yml"
# Example data. None of it may reach the job log.
PRIVATE = ("Example private goal", "Example private step", "Example private title", "example-branch", "example-secret")
JOURNEY = AppJourney(
    id="0123456789abcdef", goal=PRIVATE[0], steps=[{"action": "click"}], told=[PRIVATE[1]], worked_at=SHA
)


def started(**changes):
    values = {"run_id": RUN, "repo": "example-org/shop", "default_branch": PRIVATE[3], "kind": "repeat",
              "journeys": [JOURNEY], **changes}
    return AppCheckStart(**values).model_dump(mode="json")


class Backend:
    """octo's backend and GitHub's token service."""

    def __init__(self, start=None, *, open_status=200):
        self.start = start or started()
        self.open_status = open_status
        self.asked = []  # (method, path, body)

    def handle(self, request):
        if request.url.host == "token.example":
            return httpx.Response(200, json={"value": "example-identity"})
        path = request.url.path.removeprefix("/v1/runner/")
        self.asked.append((request.method, path, json.loads(request.content or b"null")))
        if path == "open":
            if self.open_status != 200:
                return httpx.Response(self.open_status, json={"detail": PRIVATE[2]})
            return httpx.Response(200, json=self.start)
        if path.endswith("/start"):
            return httpx.Response(200, json=self.start)
        if path.endswith("/prs"):
            return httpx.Response(200, json={
                "outcome": "ok", "decided_at": "2026-12-26T00:00:00Z", "pr_number": 7,
                "html_url": "https://github.com/example-org/shop/pull/7",
            })
        return httpx.Response(204)

    @property
    def paths(self):
        return [path for _, path, _ in self.asked]

    @property
    def finished(self):
        [body] = [body for _, path, body in self.asked if path.endswith("/finish")]
        return body


class Engine:
    """Stands in for the repeat and explore engines, and notes what they were given."""

    def __init__(self, during=None):
        self.during = during
        self.given = None

    async def repeat(self, **given):
        return await self._run("repeat", given)

    async def explore(self, **given):
        return await self._run("explore", given)

    async def _run(self, kind, given):
        self.given = given
        given["on_stage"]("repeating")
        if self.during:
            await self.during(given)
        given["on_stage"]("done")
        return AppCheckResult(
            run_id=given["run_id"], repo=given["repo"], status="completed", kind=kind, commit=given["commit"],
            commit_title=PRIVATE[2],
        )


class History:
    def __init__(self, folder):
        self.folder = folder
        self.exported = []

    def export(self, sha, target):
        self.exported.append((sha, target))


@pytest.fixture
def github(monkeypatch, tmp_path):
    """A push on GitHub's machine. Returns a function that runs the program there."""
    folder = tmp_path / "checkout"
    folder.mkdir()
    (folder / "app.txt").write_text("example\n")
    head = make_repo(folder)
    monkeypatch.setattr("sys.argv", ["on_github", str(folder)])

    def go(backend, engine=None, *, event="push", run_id=""):
        engine = engine or Engine()
        repeat, history = ModuleType("repeat"), ModuleType("history")
        repeat.run_app_repeat, history.History = engine.repeat, History
        monkeypatch.setitem(sys.modules, "services.workflow.app.appcheck.repeat", repeat)
        monkeypatch.setitem(sys.modules, "services.workflow.app.appcheck.history", history)
        monkeypatch.setattr(on_github, "run_app_check", engine.explore)
        client = httpx.Client
        monkeypatch.setattr(on_github.httpx, "Client", lambda: client(transport=httpx.MockTransport(backend.handle)))
        monkeypatch.setitem(on_github.Backend.__init__.__kwdefaults__, "sleep", lambda _s: None)
        for name, value in {
            "GITHUB_EVENT_NAME": event, "OCTO_RUN_ID": run_id, "OCTO_BACKEND": "http://backend",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "http://token.example/?v=1",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "example-secret",
        }.items():
            monkeypatch.setenv(name, value)
        return on_github.main()

    go.head = head
    return go


def private_free(capsys):
    captured = capsys.readouterr()
    for private in PRIVATE:
        assert private not in captured.out + captured.err
    return captured.out


def test_a_push_opens_a_check_repeats_it_and_reports(github, capsys):
    backend, engine = Backend(), Engine()
    assert github(backend, engine) == 0
    assert backend.paths == ["open", f"{RUN}/stage", f"{RUN}/finish"]
    assert backend.asked[0][2] is None
    given = engine.given
    assert (given["run_id"], given["commit"], given["journeys"], given["pull_request"], given["may_ask_models"]) == (
        RUN, github.head, [JOURNEY], None, True
    )
    other = given["bench_at"]("b" * 40)
    assert other.name == f"octo-{RUN}-bbbbbbbb"
    assert other.workdir != given["bench"].workdir
    other.source(other.workdir)
    assert given["history"].exported == [("b" * 40, other.workdir)]
    assert (backend.finished["kind"], backend.finished["commit"]) == ("repeat", github.head)
    assert "== repeating" in private_free(capsys)


def test_nothing_to_repeat_ends_well_and_quietly(github, capsys):
    backend = Backend(open_status=204)
    assert github(backend) == 0
    assert backend.paths == ["open"]
    assert private_free(capsys) == "nothing to repeat\n"


@pytest.mark.parametrize(("status", "tries"), [(403, 1), (409, 1), (503, 5)])
def test_a_check_that_cannot_be_opened_says_why(github, capsys, status, tries):
    backend = Backend(open_status=status)
    assert github(backend) == 1
    assert backend.paths == ["open"] * tries
    assert f"answered {status} to open" in private_free(capsys)


def test_a_check_id_that_is_not_one_is_refused(github, capsys):
    backend = Backend(started(run_id="../example"))
    assert github(backend) == 1
    assert backend.paths == ["open"]
    private_free(capsys)


def test_only_a_push_or_pull_request_opens_a_check(github, capsys):
    backend = Backend()
    assert github(backend, event="repository_dispatch") == 2
    assert backend.asked == []
    assert "OCTO_RUN_ID" in capsys.readouterr().out


def test_a_check_someone_asked_for_explores_with_what_is_known(github, capsys):
    backend, engine = Backend(started(kind="explore", flows=["Example private goal"])), Engine()
    assert github(backend, engine, event="repository_dispatch", run_id=RUN) == 0
    assert backend.paths == [f"{RUN}/start", f"{RUN}/stage", f"{RUN}/finish"]
    assert (engine.given["known"], engine.given["commit"], engine.given["flows"]) == (
        [JOURNEY], github.head, ["Example private goal"]
    )
    private_free(capsys)


FINDING = {"id": "0123456789abcdef", "title": PRIVATE[2]}


async def offers_a_fix(given):
    fix = on_github.Fix(patch="example", files=[{"path": "app.txt", "content": "x\n"}], summary="example")
    given["offered"] = await given["open_pr"](FINDING, fix, "example")


@pytest.mark.parametrize(("pull_request", "opened"), [(None, True), (12, False)])
def test_a_pull_request_never_gets_a_pull_request_from_octo(github, capsys, pull_request, opened):
    backend, engine = Backend(started(pull_request=pull_request)), Engine(offers_a_fix)
    assert github(backend, engine, event="pull_request" if pull_request else "push") == 0
    assert (f"{RUN}/prs" in backend.paths) is opened
    assert ("pr_url" in engine.given["offered"]) is opened
    private_free(capsys)


def test_a_model_is_not_asked_when_the_check_may_not(github, capsys):
    async def asks(given):
        request = ModelCallRequest(
            run_id=RUN, step="look:0", role="tester", taint=2, source="app_check",
            messages=[{"role": "user", "content": PRIVATE[0]}],
        )
        outcome, _ = await given["journal"].call_model("look:0", request)
        assert outcome.outcome == "failed"

    backend = Backend(started(may_ask_models=False))
    assert github(backend, Engine(asks)) == 0
    assert f"{RUN}/model" not in backend.paths
    assert backend.finished["status"] == "completed"
    private_free(capsys)


def test_models_being_used_up_does_not_stop_the_check(github, capsys):
    """Two repeats can race for the last one of the day."""

    class UsedUp(Backend):
        def handle(self, request):
            answer = super().handle(request)
            return httpx.Response(429, json={"detail": PRIVATE[2]}) if request.url.path.endswith("/model") else answer

    async def asks(given):
        request = ModelCallRequest(
            run_id=RUN, step="look:0", role="tester", taint=2, source="app_check",
            messages=[{"role": "user", "content": PRIVATE[0]}],
        )
        outcome, _ = await given["journal"].call_model("look:0", request)
        assert (outcome.outcome, outcome.error_code) == ("failed", "models_used_up")

    backend = UsedUp()
    assert github(backend, Engine(asks)) == 0
    assert backend.paths.count(f"{RUN}/model") == 1
    assert backend.finished["status"] == "completed"
    private_free(capsys)


def test_a_repeat_that_crashes_still_reports_which_commit_it_was(github, capsys):
    async def breaks(_given):
        raise RuntimeError(PRIVATE[0])

    backend = Backend()
    assert github(backend, Engine(breaks)) == 1
    result = backend.finished
    assert (result["status"], result["kind"], result["commit"]) == ("failed", "repeat", github.head)
    assert "octo stopped: RuntimeError" in private_free(capsys)


def test_the_workflow_skips_forks_and_fetches_history():
    job = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)["jobs"]["check"]
    condition = job["if"]
    for event in ("repository_dispatch", "push", "pull_request"):
        assert f"github.event_name == '{event}'" in condition
    assert "github.event.pull_request.head.repo.full_name == github.repository" in condition
    [app] = [step for step in job["steps"] if step.get("name") == "Get the app"]
    assert app["with"]["fetch-depth"] == "50"
    assert "ref" not in app["with"]  # the default: on a pull request, GitHub's merge commit


ADD_A_NOTE = AppJourney(
    id="fedcba9876543210", goal=PRIVATE[0], told=[PRIVATE[1]], worked_at=SHA,
    steps=[
        {"action": "fill", "role": "textbox", "name": "note", "selector": "[id=note]", "value": "milk"},
        {"action": "click", "role": "button", "name": "add", "selector": "[id=add]"},
        {"action": "reload"},
    ],
    checks=[{"kind": "text", "value": "milk"}],
)


def test_with_the_real_engine_a_push_that_breaks_something_ends_well(tmp_path, capsys):
    """The runner, the repeat engine and git together. Only the app and the backend are stand-ins."""
    folder = tmp_path / "checkout"
    folder.mkdir()
    (folder / "app.txt").write_text("keep\n")
    worked = make_repo(folder)
    (folder / "app.txt").write_text("lose\n")
    git(folder, "commit", "--quiet", "--all", "--no-gpg-sign", "--message", PRIVATE[2])
    head = git(folder, "rev-parse", "HEAD").strip()
    start = AppCheckStart.model_validate(
        started(journeys=[ADD_A_NOTE.model_copy(update={"worked_at": worked})], may_ask_models=False)
    )
    backend = Backend()
    with httpx.Client(transport=httpx.MockTransport(backend.handle)) as http:
        caller = on_github.Backend(
            RUN, http=http, base_url="http://backend", token_url="http://token.example/?v=1",
            token_secret="example-secret", sleep=lambda _s: None,
        )
        assert on_github.run(folder, RUN, caller, start=start, launcher=FakeApp) == 0
    result = backend.finished
    assert (result["status"], result["kind"], result["commit"]) == ("completed", "repeat", head)
    [outcome] = result["outcomes"]
    assert (outcome["outcome"], outcome["suspects"]) == ("unexplained", [head])
    assert f"{RUN}/model" not in backend.paths
    private_free(capsys)
