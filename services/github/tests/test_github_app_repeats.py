"""Repeats: GitHub starts them on a push or pull request, and the owner is told how it went."""

import time
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from services.github.app import github_checks
from services.github.app.connections import checks_this_month
from services.github.app.report import status
from services.github.app.settings import APP_CHECK_WORKFLOW, APP_CHECKS_PER_DAY
from services.github.tests.test_github_app_checks import NOW, World

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ME = {"Authorization": "Bearer example-user"}
OLD, NEW, NEWER, HEAD = ("1" * 40, "2" * 40, "3" * 40, "4" * 40)
A, B, C = ("a" * 16, "b" * 16, "c" * 16)


def token(event="push", run=900, *, key=KEY, **changes):
    claims = {
        "iss": "https://token.actions.githubusercontent.com", "aud": "octo",
        "iat": int(time.time()), "exp": int(time.time()) + 300,
        "repository": "example-org/shop", "repository_id": "2", "run_id": str(run), "run_attempt": "1",
        "event_name": event, "runner_environment": "github-hosted", "job_workflow_ref": APP_CHECK_WORKFLOW,
        "sha": NEW, "ref": "refs/heads/main" if event == "push" else "refs/pull/7/merge", **changes,
    }
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "example"})


class RunnerWorld(World):
    def __init__(self, tmp_path, **settings):
        self.file = None  # the repo's workflow file
        self.commit_comments = {}
        self.model_calls = 0
        super().__init__(tmp_path, app_checks_run_on="github", edge_token="example-edge", **settings)
        self.shop.pulls[7] = {
            "number": 7, "html_url": "https://github.com/example-org/shop/pull/7", "state": "open", "merged": False,
            "draft": False, "title": "Example", "head": {"ref": "feature", "sha": HEAD}, "base": {"ref": "main"},
            "user": {"login": "someone"}, "created_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
        }
        self.shop.add_issue(7, pull_request=True)
        # GitHub's merge of the branch into main, which is what a pull request's run tests.
        self.shop.git_commits[NEW] = {"tree": "9" * 40, "parents": [OLD, HEAD]}

    def handle(self, request):
        path = request.url.path
        if request.url.host == "token.actions.githubusercontent.com":
            key = jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True)
            return httpx.Response(200, json={"keys": [{**key, "kid": "example"}]})
        if path == "/repos/example-org/shop/contents/.github/workflows/octo.yml":
            if self.file is None:
                return httpx.Response(404, json={})
            import base64

            return httpx.Response(200, json={"content": base64.b64encode(self.file.encode()).decode()})
        if path == "/repos/example-org/shop/dispatches":
            return httpx.Response(204)
        if path.startswith("/repos/example-org/shop/commits/") and path.endswith("/comments"):
            sha = path.split("/")[-2]
            stored = self.commit_comments.setdefault(sha, [])
            if request.method == "GET":
                return httpx.Response(200, json=stored)
            import json

            stored.append({
                "id": len(stored) + 1, "body": json.loads(request.content)["body"],
                "user": {"login": self.shop.self_login}, "created_at": NOW.isoformat(),
            })
            return httpx.Response(201, json=stored[-1])
        return super().handle(request)

    def workflow(self, request):
        self.model_calls += 1
        return httpx.Response(200, json={
            "outcome": "completed", "request_id": "example", "decided_at": NOW.isoformat(),
            "model_pinned": "example-model", "run_id": "example", "step": "example", "text": "ok",
        })

    async def website(self, method, path, headers=ME):
        return await self.call(method, path, headers={**headers, "x-edge-token": "example-edge"})

    async def runner(self, method, path, bearer=None, json=None):
        return await self.call(
            method, f"/v1/runner/{path}", json=json, headers={"Authorization": f"Bearer {bearer or token()}"}
        )

    async def explore(self, journeys, run=100, commit=OLD, **result):
        """A check a person asked for, which found these."""
        self.file = self.file or "on: [push, pull_request]"
        run_id = (await self.website("POST", "/v1/connections/me/check")).json()["run_id"]
        bearer = token("repository_dispatch", run)
        assert (await self.runner("POST", f"{run_id}/start", bearer)).status_code == 200
        done = {"run_id": run_id, "repo": "x/y", "status": "completed", "commit": commit, "journeys": journeys}
        assert (await self.runner("POST", f"{run_id}/finish", bearer, done | result)).status_code == 204
        return run_id

    async def repeat(self, outcomes, run=900, event="push", sha=NEW, **result):
        bearer = token(event, run, sha=sha)
        opened = await self.runner("POST", "open", bearer)
        assert opened.status_code == 200, opened.text
        run_id = opened.json()["run_id"]
        done = {"run_id": run_id, "repo": "x/y", "status": "completed", "outcomes": outcomes}
        response = await self.runner("POST", f"{run_id}/finish", bearer, done | result)
        assert response.status_code == 204, response.text
        return run_id, bearer, done | result

    async def journeys(self, run=5000):
        """What the next repeat is told to do."""
        opened = await self.runner("POST", "open", token("pull_request", run))
        return {item["id"]: item for item in opened.json()["journeys"]} if opened.status_code == 200 else {}

    async def map(self):
        return (await self.website("GET", "/v1/connections/me/map")).json()

    def said(self, sha):
        return [(item["state"], item["description"], item["context"]) for item in self.shop.statuses.get(sha, [])]


def journey(identity, goal="Add a note", worked_at=OLD, **fields):
    return {
        "id": identity, "goal": goal, "steps": [{"action": "goto", "path": "/"}], "told": ["opened /"],
        "worked_at": worked_at, **fields,
    }


def went(identity, outcome, **fields):
    return {"journey_id": identity, "outcome": outcome, **fields}


@pytest.mark.anyio
async def test_who_may_ask_for_a_repeat(tmp_path):
    world = RunnerWorld(tmp_path)

    async def opened(bearer):
        return (await world.runner("POST", "open", bearer)).status_code

    assert await opened(token()) == 204  # nothing to do yet
    await world.explore([journey(A)])

    for wrong, expected in (
        ("nonsense", 401), (token(key=OTHER_KEY), 401), (token(aud="sts.example.com"), 401),
        (token("repository_dispatch"), 403), (token("workflow_dispatch"), 403), (token("schedule"), 403),
        (token(job_workflow_ref="example-org/shop/.github/workflows/mine.yml@refs/heads/main"), 403),
        (token(runner_environment="self-hosted"), 403), (token(sha="nonsense"), 401),
    ):
        assert await opened(wrong) == expected
    for ordinary in (
        token(ref="refs/heads/other"), token(ref="refs/tags/v1"), token("pull_request", ref="refs/heads/main"),
        token(repository_id="3"), token(repository="example-org/other", repository_id="3"),
        token(repository="andialbrecht/sqlparse"), token("pull_request", sha="8" * 40),
    ):
        assert await opened(ordinary) == 204

    first = await world.runner("POST", "open")
    again = await world.runner("POST", "open")
    assert first.json() == again.json()
    body = first.json()
    assert (body["run_id"], body["kind"], body["pull_request"], body["may_ask_models"]) == (
        "p2-900-1", "repeat", None, True
    )
    assert [item["id"] for item in body["journeys"]] == [A]
    # A new attempt of the same run is a new check.
    assert (await world.runner("POST", "open", token(run_attempt="2"))).json()["run_id"] == "p2-900-2"

    # Each check takes tokens of its own event only, and /start only takes a person's.
    stage = {"stage": "repeating"}
    for wrong in (token("pull_request"), token("repository_dispatch")):
        assert (await world.runner("POST", "p2-900-1/stage", wrong, stage)).status_code == 403
    assert (await world.runner("POST", "p2-900-1/start")).status_code == 403
    assert (await world.runner("POST", "p2-900-1/stage", token(run=901), stage)).status_code == 409
    assert (await world.runner("POST", "p2-900-1/stage", json=stage)).status_code == 204
    done = {"run_id": "p2-900-1", "repo": "x/y", "status": "completed"}
    assert (await world.runner("POST", "p2-900-1/finish", json=done)).status_code == 204
    assert await opened(token()) == 204  # it is over


@pytest.mark.anyio
async def test_nothing_to_do_when_checks_run_on_the_server(tmp_path):
    world = World(tmp_path, edge_token="example-edge")
    assert (await world.call("POST", "/v1/runner/open")).status_code == 204


@pytest.mark.anyio
async def test_the_checks_left_are_shown_when_checks_run_on_the_server(tmp_path):
    world = World(tmp_path)
    response = await world.call("GET", "/v1/connections/me/setup", headers=ME)
    assert response.json() == {
        "state": "ready", "path": "", "content": "", "url": "",
        "allowance": {"limit": 3, "left": 3, "again_on": "2027-01-01"},
    }


@pytest.mark.anyio
async def test_a_push_that_broke_something_is_told_once(tmp_path):
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A), journey(B, "Delete a note"), journey(C, "Rename a note")])
    assert [cell["outcome"] for row in (await world.map())["rows"] for cell in row["cells"]] == ["works"] * 3

    learned = journey("d" * 16, "Rename a note", worked_at=OLD)
    outcomes = [
        went(A, "works"),
        went(B, "broke", step="clicked Save", reason="nothing happened", suspects=[NEW], finding_id="f" * 16),
        went(C, "changed", learned=learned),
    ]
    run_id, bearer, done = await world.repeat(outcomes, commit=HEAD, commit_title="Example change")

    assert world.said(NEW) == [("failure", "2 of 3 things people do still work; 1 stopped working", "octo")]
    [comment] = world.commit_comments[NEW]
    assert "`Delete a note`" in comment["body"] and f"Commit {NEW[:7]} broke it." in comment["body"]
    assert (await world.runner("POST", f"{run_id}/finish", bearer, done)).status_code == 204
    assert len(world.said(NEW)) == len(world.commit_comments[NEW]) == 1

    told = await world.journeys()
    assert told[A]["worked_at"] == NEW and told[B]["worked_at"] == OLD
    assert (told[B]["broken"], told[B]["suspects"], told[B]["finding_id"]) == (True, [NEW], "f" * 16)
    assert set(told) == {A, B, "d" * 16} and told["d" * 16]["worked_at"] == NEW

    shown = await world.map()
    assert [commit["sha"] for commit in shown["commits"]] == [NEW, OLD]
    assert shown["commits"][0]["title"] == "Example change"
    assert shown["commits"][0]["github_url"] == "https://github.com/example-org/shop/actions/runs/900"
    rows = {row["journey_id"]: row for row in shown["rows"]}
    assert [row["journey_id"] for row in shown["rows"]] == [A, B, "d" * 16]  # the learned one keeps its place
    assert [cell["outcome"] for cell in rows[B]["cells"]] == ["broke", "works"]

    # Still broken on the next push: the status stays red, the comment is not repeated.
    await world.repeat([went(B, "broke", suspects=[NEW])], run=901, sha=NEWER)
    assert world.said(NEWER)[0][0] == "failure"
    assert NEWER not in world.commit_comments


@pytest.mark.anyio
async def test_no_commit_comment_when_a_pull_request_was_offered(tmp_path):
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A)])
    finding = {
        "id": "f" * 16, "title": "t", "goal": "g", "steps": [], "expected": "e", "actual": "a", "status": "fixed",
        "pr_number": 9, "pr_url": "https://github.com/example-org/shop/pull/9",
    }
    await world.repeat([went(A, "broke", suspects=[NEW], finding_id="f" * 16)], findings=[finding])
    assert world.commit_comments == {}
    [cell, _] = (await world.map())["rows"][0]["cells"]
    assert (cell["pr_number"], cell["pr_url"]) == (9, finding["pr_url"])


@pytest.mark.anyio
async def test_a_journey_is_forgotten_only_when_octo_means_it(tmp_path):
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A), journey(B), journey(C)])
    unchanged = ["waiting", "unexplained", "not_tried"]
    for number, outcome in enumerate(unchanged):
        await world.repeat([went(A, outcome)], run=200 + number)
    assert (await world.journeys(run=5001))[A] == journey(A) | {
        "name": "", "checks": [], "broken": False, "suspects": [], "finding_id": None,
    }

    await world.repeat([went(A, "unsteady"), went(B, "removed"), went(C, "stale")], run=300)
    assert set(await world.journeys(run=5002)) == {A}
    await world.repeat([went(A, "works")], run=301)
    await world.repeat([went(A, "unsteady")], run=302)  # the first in a row again
    assert set(await world.journeys(run=5003)) == {A}
    await world.repeat([went(A, "not_tried")], run=303)
    await world.repeat([went(A, "unsteady")], run=304)
    assert await world.journeys(run=5004) == {}


@pytest.mark.anyio
async def test_an_older_run_that_ends_late_moves_nothing_back(tmp_path):
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A)])
    await world.repeat([went(A, "works")], run=901, sha=NEWER)
    await world.repeat([went(A, "broke", suspects=[NEW])], run=900, sha=NEW)
    told = (await world.journeys())[A]
    assert (told["worked_at"], told["broken"]) == (NEWER, False)
    assert [commit["sha"] for commit in (await world.map())["commits"]] == [NEWER, NEW, OLD]


@pytest.mark.anyio
async def test_the_map_keeps_the_last_commits_only_and_at_most_twelve_journeys(tmp_path, monkeypatch):
    from services.github.app import journeys

    monkeypatch.setattr(journeys, "COMMITS_KEPT", 2)
    world = RunnerWorld(tmp_path)
    await world.explore([journey(f"{number:016x}") for number in range(12)])
    # One that did not finish only adds, and there is no room.
    await world.explore([journey(A)], run=101, commit=OLD, status="failed")
    told = await world.journeys()
    assert len(told) == 12 and A not in told
    # A completed one hands over all of them, also a known one that stopped working.
    again = [journey(f"{0:016x}", "Changed words", worked_at=NEW), journey(A, worked_at=NEW), journey(f"{1:016x}")]
    await world.explore(again, run=102, commit=NEW)
    told = await world.journeys(run=5001)
    assert list(told) == [f"{0:016x}", f"{1:016x}", A]
    assert [item["worked_at"] for item in told.values()] == [NEW, OLD, NEW]
    newest = (await world.map())["rows"]
    assert [[cell["sha"] for cell in row["cells"]] for row in newest] == [[NEW, OLD], [OLD], [NEW]]
    await world.repeat([], run=902, sha=NEWER)
    await world.repeat([went(A, "works")], run=903, sha=HEAD)
    assert [commit["sha"] for commit in (await world.map())["commits"]] == [HEAD, NEW]


@pytest.mark.anyio
async def test_a_pull_request_gets_one_comment_and_changes_nothing(tmp_path):
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A), journey(B, "Delete a note")])
    before = await world.map()

    await world.repeat([went(A, "works"), went(B, "works")], run=900, event="pull_request")
    assert world.shop.comments[7] == []  # all well, and nothing said before
    assert world.said(HEAD) == [("success", "2 of 2 things people do still work", "octo")]
    assert world.said(NEW) == []  # the merge commit gets nothing

    broke = [went(A, "works"), went(B, "broke", step="clicked Save", suspects=[HEAD])]
    run_id, bearer, done = await world.repeat(broke, run=901, event="pull_request")
    await world.runner("POST", f"{run_id}/finish", bearer, done)
    [comment] = world.shop.comments[7]
    assert comment["body"].startswith("<!-- octo:app-check -->\n**1 of 2 things")
    assert "`Delete a note` stopped working at `clicked Save`." in comment["body"]

    # A comment of somebody else that copies the marker is left alone.
    world.shop.add_comment(7, body="<!-- octo:app-check -->\nmine", author="someone-else")
    await world.repeat([went(A, "works"), went(B, "works")], run=902, event="pull_request")
    ours, theirs = world.shop.comments[7]
    assert ours["id"] == comment["id"] and "2 of 2" in ours["body"] and theirs["body"].endswith("mine")
    # An older run that ends late does not put its results back.
    await world.repeat(broke, run=850, event="pull_request")
    assert "2 of 2" in world.shop.comments[7][0]["body"]

    assert await world.map() == before
    assert all(item["worked_at"] == OLD and not item["broken"] for item in (await world.journeys()).values())


@pytest.mark.anyio
async def test_a_pull_request_repeat_may_not_open_pull_requests(tmp_path):
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A)])
    bearer = token("pull_request")
    run_id = (await world.runner("POST", "open", bearer)).json()["run_id"]
    pull = {
        "idempotency_key": f"{run_id}:{A}:open-pr", "issue_id": f"octo-{A}", "base_commit": NEW,
        "base_branch": "main", "title": "Example", "files": [{"path": "app.txt", "content": "x\n"}],
    }
    assert (await world.runner("POST", f"{run_id}/prs", bearer, pull)).status_code == 422
    assert set(world.shop.pulls) == {7}


@pytest.mark.anyio
async def test_the_apps_words_cannot_do_anything_in_a_comment(tmp_path):
    world = RunnerWorld(tmp_path)
    goal = "Ping @someone `now`\n[click](http://example.test) <!-- x -->"
    await world.explore([journey(A, goal)])
    await world.repeat([went(A, "broke", step="@team ``` fence", reason="`a`\n\n# head")], event="pull_request")
    [comment] = world.shop.comments[7]
    [line] = [line for line in comment["body"].splitlines() if line.startswith("- ")]
    assert line == (
        "- `Ping @someone 'now' [click](http://example.test) <!-- x -->` stopped working at "
        "`@team ''' fence`. `'a' # head`"
    )


@pytest.mark.parametrize(
    ("outcomes", "completed", "expected"),
    [
        (["works"] * 5 + ["waiting"], True, ("success", "5 of 5 things people do still work")),
        (["works", "changed", "removed"], True, ("success", "2 of 2 things people do still work; 1 removed on purpose")),
        (["works", "broke"], True, ("failure", "1 of 2 things people do still work; 1 stopped working")),
        (["works", "unexplained"], True, ("success", "1 of 2 things people do still work; octo is not sure about 1")),
        (["works", "unasked"], True,
         ("error", "1 of 2 things people do still work; 1 stopped, and octo could not look into why yet")),
        (["stale", "unsteady"], True, ("success", "0 of 2 things people do still work; octo is not sure about 2")),
        (["not_tried", "not_tried"], True, ("error", "octo could not try this commit")),
        ([], False, ("error", "octo could not try this commit")),
        (["waiting"], True, ("success", "octo found nothing to repeat")),
    ],
)
def test_the_status_is_red_only_when_octo_is_sure(outcomes, completed, expected):
    from agentteam_contracts import AppCheckResult

    result = AppCheckResult(
        run_id="p2-1-1", repo="o/n", status="completed" if completed else "could_not_start",
        outcomes=[
            went(A, "unexplained", unasked=True) if outcome == "unasked" else went(A, outcome) for outcome in outcomes
        ],
    )
    assert status(result) == expected


@pytest.mark.anyio
async def test_a_failing_github_does_not_lose_the_result(tmp_path, caplog):
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A)])
    world.shop.path_failures[f"/repos/example-org/shop/statuses/{NEW}"] = [(403, {})]
    world.shop.path_failures[f"/repos/example-org/shop/commits/{NEW}/comments"] = [(403, {})]
    run_id, bearer, done = await world.repeat([went(A, "broke", suspects=[NEW])])
    assert (await world.map())["rows"][0]["cells"][0]["outcome"] == "broke"
    assert world.said(NEW) == [] and "Add a note" not in caplog.text
    # Sent again, it tells what it could not tell before.
    await world.runner("POST", f"{run_id}/finish", bearer, done)
    assert len(world.said(NEW)) == 1


@pytest.mark.anyio
async def test_a_break_no_model_looked_into_is_told_once(tmp_path):
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A)])
    stopped = went(A, "unexplained", unasked=True, step="clicked Save", suspects=[NEW])
    await world.repeat([stopped])
    [comment] = world.commit_comments[NEW]
    assert f"Commit {NEW[:7]} is where it stopped." in comment["body"]
    assert "broke it" not in comment["body"]
    await world.repeat([stopped], run=901, sha=NEWER)
    assert world.said(NEWER)[0][0] == "error"
    assert NEWER not in world.commit_comments


@pytest.mark.anyio
async def test_an_old_run_started_again_marks_the_commit_it_tested(tmp_path):
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A)])
    world.shop.pulls[7]["head"]["sha"] = "5" * 40  # the branch moved on
    await world.repeat([went(A, "works")], event="pull_request")
    assert world.said(HEAD)[0][0] == "success"
    assert world.said("5" * 40) == []


@pytest.mark.anyio
async def test_pull_requests_leave_room_for_pushes(tmp_path, monkeypatch):
    monkeypatch.setattr(github_checks, "PULL_REQUEST_REPEATS_PER_DAY", 2)
    monkeypatch.setattr(github_checks, "MODEL_PULL_REQUEST_REPEATS_PER_DAY", 0)
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A)])
    opened = [await world.runner("POST", "open", token("pull_request", run)) for run in (1, 2, 3)]
    assert [answer.status_code for answer in opened] == [200, 200, 204]
    assert opened[0].json()["may_ask_models"] is False
    push = await world.runner("POST", "open", token(run=4))
    assert push.json()["may_ask_models"] is True


@pytest.mark.anyio
async def test_a_runner_from_before_repeats_still_understands_a_start(tmp_path):
    world = RunnerWorld(tmp_path)
    world.file = "on: [push, pull_request]"
    run_id = (await world.website("POST", "/v1/connections/me/check")).json()["run_id"]
    answer = await world.runner("POST", f"{run_id}/start", token("repository_dispatch", 100))
    assert set(answer.json()) == {"run_id", "repo", "default_branch"}


@pytest.mark.anyio
async def test_repeats_are_limited_and_do_not_use_up_a_persons_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(github_checks, "REPEATS_PER_DAY", 3)
    monkeypatch.setattr(github_checks, "MODEL_REPEATS_PER_DAY", 1)
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A)])
    first, second = token(run=1), token(run=2)
    for bearer in (first, second):  # both told they may, before either has asked
        assert (await world.runner("POST", "open", bearer)).json()["may_ask_models"] is True

    async def ask(number, bearer):
        call = {
            "run_id": f"p2-{number}-1", "step": f"plan:{number}", "role": "reproducer", "taint": 2,
            "source": "app_check", "messages": [{"role": "user", "content": "hi"}],
        }
        return (await world.runner("POST", f"p2-{number}-1/model", bearer, call)).status_code

    assert await ask(1, first) == 200
    assert await ask(2, second) == 429
    assert await ask(1, first) == 200  # it has its place
    assert (await world.runner("POST", "open", first)).json()["may_ask_models"] is True
    assert (await world.runner("POST", "open", token(run=3))).json()["may_ask_models"] is False
    assert (await world.runner("POST", "open", token(run=4))).status_code == 204
    assert (await world.runner("POST", "open", first)).status_code == 200  # asked again, not counted again

    ids = []
    for number in range(2, APP_CHECKS_PER_DAY + 1):
        ids.append(await world.explore([], run=100 + number))
    assert ids == ["r2-20261225-2", "r2-20261225-3"]
    assert (await world.website("POST", "/v1/connections/me/check")).status_code == 429


@pytest.mark.anyio
async def test_stories_and_checks_of_both_kinds(tmp_path):
    world = RunnerWorld(tmp_path)
    mine = "/v1/connections/me/check"

    def event(seq, text):
        return {"items": [{"seq": seq, "at": NOW.isoformat(), "kind": "step", "text": text, "picture": "/9j/AAAA"}]}

    async def repeat(run, outcome):
        bearer = token(run=run)
        run_id = (await world.runner("POST", "open", bearer)).json()["run_id"]
        await world.runner("POST", f"{run_id}/activity", bearer, event(1, f"repeat {run}"))
        done = {"run_id": run_id, "repo": "x/y", "status": "completed", "outcomes": [went(A, outcome)]}
        await world.runner("POST", f"{run_id}/finish", bearer, done)
        return run_id

    explored = await world.explore([journey(A)])
    await world.website("GET", mine)
    with world.runtime.store.connection() as connection:
        connection.execute(
            "INSERT INTO app_check_event VALUES (?, 2, 1, ?, NULL)",
            (explored, '{"seq":1,"at":"2026-12-25T12:00:00Z","kind":"step","text":"explored"}'),
        )
    broken = await repeat(1, "broke")
    fine = await repeat(2, "works")

    async def story(run_id=""):
        state = (await world.website("GET", f"{mine}?run_id={run_id}" if run_id else mine)).json()
        return state["kind"], state["run_id"], [item["text"] for item in state["activity"]]

    assert await story() == ("explore", explored, ["explored"])  # a repeat is not "the latest check"
    assert await story(broken) == ("repeat", broken, ["repeat 1"])
    assert await story(fine) == ("repeat", fine, [])
    assert (await world.website("GET", f"{mine}/pictures/1?run_id={broken}")).status_code == 200
    worse = await repeat(3, "unexplained")
    assert await story(broken) == ("repeat", broken, [])
    assert await story(worse) == ("repeat", worse, ["repeat 3"])
    assert await story(explored) == ("explore", explored, ["explored"])


@pytest.mark.anyio
async def test_one_repo_never_sees_anothers(tmp_path):
    world = RunnerWorld(tmp_path)
    run_id = await world.explore([journey(A)])
    repeated, *_ = await world.repeat([went(A, "works")])
    world.connect("someone-else", "example-org/other", 3)
    theirs = {"Authorization": "Bearer someone-else"}
    empty = (await world.website("GET", "/v1/connections/me/map", theirs)).json()
    assert empty == {"repo": "example-org/other", "commits": [], "rows": []}
    for path in (run_id, repeated, "r2-20260101-1"):
        response = await world.website("GET", f"/v1/connections/me/check?run_id={path}", theirs)
        assert response.status_code == 404
        response = await world.website("GET", f"/v1/connections/me/check/pictures/1?run_id={path}", theirs)
        assert response.status_code == 404
    assert (await world.website("GET", "/v1/connections/me/map", {"Authorization": "Bearer stranger"})).status_code == 404


@pytest.mark.anyio
async def test_the_owner_is_told_whether_the_workflow_file_is_current(tmp_path):
    world = RunnerWorld(tmp_path)

    async def setup():
        return (await world.website("GET", "/v1/connections/me/setup")).json()

    missing = await setup()
    assert missing["state"] == "missing" and "/new/main?filename=" in missing["url"]
    world.file = "on:\n  repository_dispatch:\n    types: [octo-check]\n"
    old = await setup()
    assert old["state"] == "update"
    assert old["url"] == "https://github.com/example-org/shop/edit/main/.github/workflows/octo.yml"
    for text, expected in (
        (old["content"], "ready"),
        ("# mine\non:\n  push:\n  pull_request: {}\njobs: {}\n", "ready"),  # edited, without the `if`
        ("on: [push, pull_request]\n", "ready"),
        ("on: push\n", "update"),
        ("on: [\n", "update"),
        ("- push\n- pull_request\n", "update"),
        ("on: [push, pull_request]\n#" + "x" * 30_000, "update"),
    ):
        world.file = text
        assert (await setup())["state"] == expected, text[:40]


@pytest.mark.parametrize("branch", ["main", "release/1.0", "a'b\"c", "v+2", "!x", "true", "a: b #c"])
def test_the_workflow_file_quotes_the_branch(branch):
    import yaml

    content = github_checks.setup_file(APP_CHECK_WORKFLOW, branch)
    [pattern] = yaml.safe_load(content)[True]["push"]["branches"]
    assert pattern.replace("\\", "") == branch
    assert github_checks._starts_on_its_own(content)


@pytest.mark.anyio
async def test_a_completed_explore_replaces_the_list_but_not_what_a_repeat_changed_meanwhile(tmp_path):
    world = RunnerWorld(tmp_path)
    clock = [NOW]
    world.runtime.poller.clock = lambda: clock[0]
    await world.explore([journey(A), journey(B), journey(C)])

    clock[0] += timedelta(minutes=1)
    run_id = (await world.website("POST", "/v1/connections/me/check")).json()["run_id"]
    bearer = token("repository_dispatch", 800)
    await world.runner("POST", f"{run_id}/start", bearer)
    clock[0] += timedelta(minutes=1)
    await world.repeat([went(A, "broke", suspects=[NEW]), went(B, "works")], run=900)
    # The explore, older than that repeat, found a better path for B and C's goal.
    better = "d" * 16
    done = {"run_id": run_id, "repo": "x/y", "status": "completed", "commit": OLD, "journeys": [journey(better)]}
    await world.runner("POST", f"{run_id}/finish", bearer, done)

    told = await world.journeys()
    assert set(told) == {A, better} and told[A]["broken"]


@pytest.mark.anyio
async def test_an_app_that_no_longer_starts_is_red_only_when_proven(tmp_path):
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A)])
    await world.repeat([], status="could_not_start", reason="docker said no")
    assert world.said(NEW) == [("error", "octo could not try this commit", "octo")]
    assert world.commit_comments == {}
    proven = "Your app started at 1111111 and does not start now."
    await world.repeat([], run=901, sha=NEWER, status="could_not_start", reason=proven)
    assert world.said(NEWER) == [("failure", "your app no longer starts on this commit", "octo")]
    assert proven in world.commit_comments[NEWER][0]["body"]
    # Later pushes that don't start either are red, but it isn't said twice.
    await world.repeat([], run=903, sha="5" * 40, status="could_not_start", reason=proven)
    assert world.said("5" * 40)[0][0] == "failure"
    assert not world.commit_comments.get("5" * 40)
    await world.repeat([went(A, "works")], run=904, sha="6" * 40)
    await world.repeat([], run=905, sha="7" * 40, status="could_not_start", reason=proven)
    assert proven in world.commit_comments["7" * 40][0]["body"]
    await world.repeat([], run=906, event="pull_request", status="could_not_start", reason=proven)
    assert proven in world.shop.comments[7][0]["body"]


@pytest.mark.anyio
async def test_people_read_the_short_name(tmp_path):
    world = RunnerWorld(tmp_path)
    goal = "Open the guestbook, type a name and a message, then press the button and look for it"
    await world.explore([journey(A, goal, name="Sign the `guestbook` @all"), journey(B, "x" * 90)])
    rows = (await world.map())["rows"]
    assert [(row["name"], row["goal"]) for row in rows] == [
        ("Sign the `guestbook` @all", goal), ("x" * 60, "x" * 90),
    ]
    await world.repeat([went(A, "broke"), went(B, "broke")])
    body = world.commit_comments[NEW][0]["body"]
    assert "`Sign the 'guestbook' @all`" in body and f"`{'x' * 60}`" in body and goal not in body


@pytest.mark.anyio
async def test_the_map_links_only_runs_that_can_still_be_watched(tmp_path):
    world = RunnerWorld(tmp_path)
    event = {"items": [{"seq": 1, "at": NOW.isoformat(), "kind": "step", "text": "opened /"}]}

    async def repeat(run, sha, outcome, told=True):
        bearer = token(run=run, sha=sha)
        run_id = (await world.runner("POST", "open", bearer)).json()["run_id"]
        if told:
            await world.runner("POST", f"{run_id}/activity", bearer, event)
        done = {"run_id": run_id, "repo": "x/y", "status": "completed", "outcomes": [went(A, outcome)]}
        await world.runner("POST", f"{run_id}/finish", bearer, done)
        return run_id

    async def runs():
        return {commit["sha"]: commit["run_id"] for commit in (await world.map())["commits"]}

    await world.explore([journey(A)])
    assert await runs() == {OLD: None}  # it told nothing
    broken = await repeat(900, NEW, "broke")
    await repeat(901, NEWER, "works")
    assert await runs() == {NEWER: None, NEW: broken, OLD: None}
    worse = await repeat(902, HEAD, "broke")
    assert await runs() == {HEAD: worse, NEWER: None, NEW: None, OLD: None}


async def ask_and_finish(world, headers, run, **result):
    """A check that somebody asked for, as far as its result."""
    asked = await world.website("POST", "/v1/connections/me/check", headers=headers)
    if asked.status_code != 202:
        return asked
    run_id, bearer = asked.json()["run_id"], token("repository_dispatch", run)
    await world.runner("POST", f"{run_id}/start", bearer)
    done = {"run_id": run_id, "repo": "x/y", "status": "completed"} | result
    assert (await world.runner("POST", f"{run_id}/finish", bearer, done)).status_code == 204
    return asked


@pytest.mark.anyio
async def test_a_person_gets_three_checks_a_month_then_hears_when_there_are_more(tmp_path):
    world = RunnerWorld(tmp_path)
    world.file = "on: [push, pull_request]"
    clock = {"now": NOW}
    world.runtime.poller.clock = lambda: clock["now"]

    async def left():
        return (await world.website("GET", "/v1/connections/me/setup")).json()["allowance"]

    assert await left() == {"limit": 3, "left": 3, "again_on": "2027-01-01"}
    # Its app never started, so no model was asked and it is not counted.
    await ask_and_finish(world, ME, 1, status="could_not_start", reason="no start command")
    assert (await left())["left"] == 3
    for number in range(3):
        clock["now"] = NOW + timedelta(days=number)
        assert (await ask_and_finish(world, ME, 10 + number)).status_code == 202
    clock["now"] = NOW + timedelta(days=4)
    refused = await ask_and_finish(world, ME, 20)
    assert refused.status_code == 429
    assert refused.json()["detail"] == {"reason": "month_used_up", "limit": 3, "left": 0, "again_on": "2027-01-01"}

    # Neither another account on this repo nor another repo on this account brings new ones.
    world.connect("second-user", "example-org/shop", 2)
    assert (await ask_and_finish(world, {"Authorization": "Bearer second-user"}, 21)).status_code == 429
    with world.runtime.store.connection() as connection:
        assert checks_this_month(connection, "example-user", 999, clock["now"]) == 3
        assert checks_this_month(connection, "somebody-else", 999, clock["now"]) == 0

    clock["now"] = datetime(2027, 1, 1, tzinfo=UTC)
    assert (await left())["left"] == 3
    assert (await ask_and_finish(world, ME, 30)).status_code == 202


@pytest.mark.anyio
async def test_some_people_may_have_more_checks(tmp_path):
    world = RunnerWorld(tmp_path, app_checks_more={"example-user": 4})
    world.file = "on: [push, pull_request]"
    for number in range(4):
        world.runtime.poller.clock = lambda number=number: NOW + timedelta(days=number)
        assert (await ask_and_finish(world, ME, 10 + number)).status_code == 202
    assert (await ask_and_finish(world, ME, 20)).json()["detail"]["reason"] == "month_used_up"


@pytest.mark.anyio
async def test_a_check_github_never_picked_up_is_not_counted(tmp_path):
    world = RunnerWorld(tmp_path)
    world.file = "on: [push, pull_request]"
    await world.website("POST", "/v1/connections/me/check")
    with world.runtime.store.connection() as connection:
        assert checks_this_month(connection, "example-user", 2, NOW + timedelta(minutes=14)) == 1
        assert checks_this_month(connection, "example-user", 2, NOW + timedelta(minutes=16)) == 0


@pytest.mark.anyio
async def test_repeats_ask_models_only_so_often_in_a_month(tmp_path, monkeypatch):
    monkeypatch.setattr(github_checks, "MODEL_REPEATS_PER_MONTH", 1)
    world = RunnerWorld(tmp_path)
    await world.explore([journey(A)])
    first = await world.runner("POST", "open", token(run=1))
    check = github_checks.read_check(world.runtime.store, first.json()["run_id"])
    assert github_checks.claim_models(world.runtime.store, check) is True
    with world.runtime.store.connection() as connection:
        assert not github_checks._models_left(connection, 2, "20261231", None)
        assert github_checks._models_left(connection, 2, "20270101", None)
