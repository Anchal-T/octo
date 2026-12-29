"""App checks that run on GitHub's machines, in the connected repo itself.

The repo's owner adds one small workflow file. It calls octo's own workflow, which is
public, so no secret is ever put in the repo:

1. octo sends the repo a `repository_dispatch` event that names the check.
2. GitHub runs octo's workflow there. It signs a short-lived token that says which
   repo and which workflow is running.
3. The run brings that token to `/v1/runner/…` to ask the models something, open a
   pull request in that same repo, and report what it found.

The token is checked on every request, so nothing has to be stored for it. It proves
that octo's code is asking: only runs of `app_check_workflow` on a machine of GitHub's
are let in, and only for the check of that repo.

A check of kind `explore` is started by a person, as above. A `repeat` is started by
GitHub itself, on a push to the default branch or on a pull request: the run asks for
its own check with `POST /v1/runner/open`, and everything about it is read from the
signed token. It does again what octo knows people do in the app (see journeys.py).
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
import jwt
import yaml
from agentteam_contracts import (
    AppCheckActivityBatch,
    AppCheckResult,
    AppCheckStage,
    AppCheckStart,
    AppCheckState,
    AppSetup,
    GithubWriteOutcome,
    ModelCallRequest,
    ModelOutcome,
    OpenPrRequest,
)
from fastapi import APIRouter, HTTPException, Path, Request, Response

from .check_story import (
    NotAPicture,
    StoryFull,
    add_events,
    forget_older,
    forget_story,
    read_events,
    save_story,
)
from .client import GithubFailure
from .connections import WAIT_FOR_START, WAITING, connection_for_repo
from .journeys import Tried, apply, goals, read_journeys
from .jwks import JwksError, JwksKeys, JwksUnavailable
from .pr_service import open_draft_pull_request
from .repo_access import RepoAccess, RepoNotConnected
from .report import tell
from .store import Store, WriteConflictError
from .workflow_client import WorkflowUnavailable

if TYPE_CHECKING:
    from .main import Runtime

RUNNER_PREFIX = "/v1/runner/"
MAX_BODY_BYTES = 2_000_000
EVENT = "octo-check"
SETUP_PATH = ".github/workflows/octo.yml"
AUDIENCE = "octo"
_ISSUER = "https://token.actions.githubusercontent.com"
_JWKS_URL = f"{_ISSUER}/.well-known/jwks"

# The workflow stops itself after 60 minutes, so a longer silence means it is gone.
WAIT_FOR_STAGE = timedelta(minutes=70)
MODEL_CALLS_PER_CHECK = 250
PRS_PER_CHECK = 5
REPEATS_PER_DAY = 30
# Pull requests can't use up what pushes to the default branch need.
PULL_REQUEST_REPEATS_PER_DAY = 20
# Of a day's repeats of one repo, how many may ask a model why something stopped working.
MODEL_REPEATS_PER_DAY = 3
MODEL_PULL_REQUEST_REPEATS_PER_DAY = 2
# And of a month's. Pushes are not checks a person asked for, so they have their own.
MODEL_REPEATS_PER_MONTH = 3
_DISPATCH = "repository_dispatch"
_REPEAT_EVENTS = {"push", "pull_request"}
_SETUP_FILE_BYTES = 20_000
_ROLES = ("reproducer", "fixer", "tester")
_FINDING = r"^[0-9a-f]{16}$"
_SHA = r"[0-9a-f]{40}"


def setup_file(workflow_ref: str, branch: str) -> str:
    # A branch name is anybody's text: quoted for YAML, and `+` and a leading `!` mean
    # something in GitHub's branch filters.
    pattern = re.sub(r"^!|\+", lambda found: "\\" + found[0], branch)
    return f"""\
# Lets octo try this app and offer fixes: https://github.com/Anchal-T/octo
# It runs when octo starts it, on a push to the main branch and on pull requests.
# It can read this repo, not change it.
name: octo
on:
  repository_dispatch:
    types: [{EVENT}]
  push:
    branches: [{json.dumps(pattern, ensure_ascii=False)}]
  pull_request:
permissions:
  contents: read
  id-token: write # proves to octo which repo is running
# A newer commit on a pull request replaces the older run of that same pull request.
# A push or a check you asked for is never cancelled.
concurrency:
  group: octo-${{{{ github.event_name }}}}-${{{{ github.ref }}}}-${{{{ github.event_name == 'pull_request' || github.run_id }}}}
  cancel-in-progress: ${{{{ github.event_name == 'pull_request' }}}}
jobs:
  check:
    # GitHub lets a pull request from a fork or from Dependabot prove too little, so both are skipped.
    if: >-
      github.event_name != 'pull_request' ||
      (github.event.pull_request.head.repo.full_name == github.repository && github.actor != 'dependabot[bot]')
    uses: {workflow_ref.replace("@refs/heads/", "@")}
"""


def setup_needed(repo: str, branch: str, workflow_ref: str) -> dict[str, str]:
    content = setup_file(workflow_ref, branch)
    return {
        "path": SETUP_PATH,
        "content": content,
        "url": (
            f"https://github.com/{repo}/new/{quote(branch, safe='')}"
            f"?filename={quote(SETUP_PATH, safe='')}&value={quote(content, safe='')}"
        ),
    }


def _starts_on_its_own(text: str) -> bool:
    """Whether a workflow file runs on pushes and pull requests, whatever else it says."""
    if len(text) > _SETUP_FILE_BYTES:
        return False
    try:
        workflow = yaml.safe_load(text)
    except (yaml.YAMLError, RecursionError, ValueError):
        return False
    if not isinstance(workflow, dict):
        return False
    # YAML 1.1 reads the key `on` as true.
    triggers = workflow.get("on", workflow.get(True))
    return isinstance(triggers, (dict, list)) and "push" in triggers and "pull_request" in triggers


async def setup_state(access: RepoAccess, workflow_ref: str) -> AppSetup:
    repo = access.settings.repo
    content = await access.github.read_file(SETUP_PATH)
    branch = (await access.github.get_repo()).default_branch
    needed = setup_needed(repo, branch, workflow_ref)
    if content is None:
        return AppSetup(state="missing", **needed)
    return AppSetup(
        state="ready" if _starts_on_its_own(content) else "update",
        path=needed["path"], content=needed["content"],
        url=f"https://github.com/{repo}/edit/{quote(branch)}/{SETUP_PATH}",
    )


# -- what is stored ------------------------------------------------------------


@dataclass(frozen=True)
class CheckRow:
    run_id: str
    repo_id: int
    kind: str
    day: str
    stage: str
    github_run: str | None
    result: AppCheckResult | None
    updated_at: datetime
    event: str
    commit: str | None
    pull_request: int | None
    goals: dict[str, dict[str, Any]]
    opened_at: str | None

    def stopped(self, now: datetime) -> str | None:
        """Why this check will never finish, if that is so."""
        if self.result is not None:
            return None
        quiet = now - self.updated_at
        if self.stage == WAITING and quiet > WAIT_FOR_START:
            return "GitHub did not start the check. See whether Actions is turned on for the repo"
        if quiet > WAIT_FOR_STAGE:
            return "the check stopped part-way on GitHub"
        return None

    def state(self, repo: str, now: datetime) -> AppCheckState:
        result, reason = self.result, self.stopped(now)
        if reason:
            result = AppCheckResult(run_id=self.run_id, repo=repo, status="failed", reason=reason, kind=self.kind)
        return AppCheckState(
            run_id=self.run_id, repo=repo, stage="done" if result else self.stage, result=result, kind=self.kind,
            github_url=f"https://github.com/{repo}/actions/runs/{self.github_run}" if self.github_run else None,
        )


def read_check(store: Store, run_id: str) -> CheckRow | None:
    with store.connection() as connection:
        row = connection.execute(
            "SELECT r.*, c.repo_id, c.kind, c.day FROM app_check_run r JOIN app_checks c USING (run_id) "
            "WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    if row is None:
        return None
    return CheckRow(
        run_id=row["run_id"],
        repo_id=row["repo_id"],
        kind=row["kind"],
        day=row["day"],
        stage=row["stage"],
        github_run=row["github_run"],
        result=AppCheckResult.model_validate_json(row["result_json"]) if row["result_json"] else None,
        updated_at=datetime.fromisoformat(row["updated_at"]),
        event=row["event"],
        commit=row["commit_sha"],
        pull_request=row["pull_request"],
        goals=json.loads(row["goals_json"] or "{}"),
        opened_at=row["opened_at"],
    )


def add_check(store: Store, run_id: str, now: datetime) -> None:
    with store.connection() as connection:
        connection.execute(
            "INSERT INTO app_check_run (run_id, stage, updated_at, opened_at) VALUES (?, ?, ?, ?)",
            (run_id, WAITING, now.astimezone(UTC).isoformat(), now.astimezone(UTC).isoformat()),
        )


def update_check(store: Store, run_id: str, now: datetime, **values: str) -> None:
    values["updated_at"] = now.astimezone(UTC).isoformat()
    with store.connection() as connection:
        connection.execute(
            f"UPDATE app_check_run SET {', '.join(f'{name} = ?' for name in values)} WHERE run_id = ?",
            (*values.values(), run_id),
        )


def _repeats(connection: sqlite3.Connection, repo_id: int, day: str, models: str = "") -> tuple[int, int]:
    """A day's repeats of one repo: all of them, and those for pull requests."""
    row = connection.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(r.pull_request IS NOT NULL), 0) AS pulls FROM app_checks c "
        f"JOIN app_check_run r USING (run_id) WHERE c.repo_id = ? AND c.day = ? AND c.kind = 'repeat' {models}",
        (repo_id, day),
    ).fetchone()
    return row["total"], row["pulls"]


def _models_left(connection: sqlite3.Connection, repo_id: int, day: str, pull_request: int | None) -> bool:
    month = connection.execute(
        "SELECT COUNT(*) FROM app_checks WHERE repo_id = ? AND day LIKE ? AND kind = 'repeat' AND models_used = 1",
        (repo_id, day[:6] + "%"),
    ).fetchone()[0]
    if month >= MODEL_REPEATS_PER_MONTH:
        return False
    total, pulls = _repeats(connection, repo_id, day, "AND c.models_used = 1")
    return total < MODEL_REPEATS_PER_DAY and (pull_request is None or pulls < MODEL_PULL_REQUEST_REPEATS_PER_DAY)


def may_ask_models(store: Store, check: CheckRow) -> bool:
    with store.connection() as connection:
        row = connection.execute("SELECT models_used FROM app_checks WHERE run_id = ?", (check.run_id,)).fetchone()
        return bool(row["models_used"]) or _models_left(connection, check.repo_id, check.day, check.pull_request)


def claim_models(store: Store, check: CheckRow) -> bool:
    """Mark that this repeat asks models, unless they are used up. One step, so two can't both slip in."""
    with store.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        used = connection.execute("SELECT models_used FROM app_checks WHERE run_id = ?", (check.run_id,)).fetchone()
        if used["models_used"]:
            return True
        if not _models_left(connection, check.repo_id, check.day, check.pull_request):
            return False
        connection.execute("UPDATE app_checks SET models_used = 1 WHERE run_id = ?", (check.run_id,))
    return True


def open_repeat(
    store: Store, run_id: str, repo_id: int, now: datetime, *,
    github_run: str, event: str, commit: str, pull_request: int | None,
) -> bool:
    """Start the repeat unless it is there already. False when today's are used up."""
    day = now.astimezone(UTC).strftime("%Y%m%d")
    with store.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM app_checks WHERE run_id = ?", (run_id,)).fetchone():
            return True
        used, pulls = _repeats(connection, repo_id, day)
        if used >= REPEATS_PER_DAY or (pull_request is not None and pulls >= PULL_REQUEST_REPEATS_PER_DAY):
            return False
        connection.execute(
            "INSERT INTO app_checks (run_id, repo_id, day, number, kind) VALUES (?, ?, ?, ?, 'repeat')",
            (run_id, repo_id, day, used + 1),
        )
        connection.execute(
            "INSERT INTO app_check_run (run_id, stage, github_run, updated_at, event, commit_sha, pull_request) "
            "VALUES (?, 'starting_app', ?, ?, ?, ?, ?)",
            (run_id, github_run, now.astimezone(UTC).isoformat(), event, commit, pull_request),
        )
    return True


def finish_check(store: Store, check: CheckRow, repo: str, result: AppCheckResult, now: datetime) -> None:
    """Save the result and what it teaches, together."""
    with store.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        known = goals(connection, check.repo_id)
        apply(
            connection,
            Tried(check.repo_id, repo, check.github_run, result.commit, check.pull_request, now, check.opened_at),
            result,
        )
        # Journeys and what a changed one learned are kept in their own table.
        kept = result.model_dump(mode="json", exclude={"journeys": True, "outcomes": {"__all__": {"learned"}}})
        connection.execute(
            "UPDATE app_check_run SET stage = 'done', result_json = ?, goals_json = ?, updated_at = ? "
            "WHERE run_id = ?",
            (json.dumps(kept), json.dumps(known), now.astimezone(UTC).isoformat(), check.run_id),
        )


# -- who is asking ---------------------------------------------------------------


@dataclass(frozen=True)
class RunnerClaims:
    repo: str
    repo_id: int
    github_run: str
    event: str
    sha: str
    ref: str
    attempt: str


class RunnerIdentity:
    def __init__(self, http: httpx.AsyncClient, workflow_ref: str) -> None:
        self._keys = JwksKeys(http)
        self._workflow_ref = workflow_ref

    async def verify(self, authorization: str | None, events: set[str]) -> RunnerClaims:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(401, "a GitHub Actions identity token is required")
        try:
            key = await self._keys.signing_key(token, _JWKS_URL)
            claims = jwt.decode(
                token, key, algorithms=["RS256"], issuer=_ISSUER, audience=AUDIENCE, leeway=30,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except JwksUnavailable as error:
            raise HTTPException(503, "GitHub's keys are unavailable") from error
        except (JwksError, jwt.PyJWTError) as error:
            raise HTTPException(401, "that identity token is not valid") from error
        expected = {
            "job_workflow_ref": self._workflow_ref,
            # The owner of a self-hosted machine could read the token and use it elsewhere.
            "runner_environment": "github-hosted",
        }
        for name, value in expected.items():
            if claims.get(name) != value:
                raise HTTPException(403, f"octo does not accept this run ({name})")
        if claims.get("event_name") not in events:
            raise HTTPException(403, "octo does not accept this run (event_name)")
        try:
            return RunnerClaims(
                str(claims["repository"]), int(claims["repository_id"]), str(int(claims["run_id"])),
                claims["event_name"], str(claims.get("sha", "")), str(claims.get("ref", "")),
                str(int(claims.get("run_attempt", 1))),
            )
        except (KeyError, ValueError) as error:
            raise HTTPException(401, "that identity token is not valid") from error


# -- starting --------------------------------------------------------------------


async def is_set_up(access: RepoAccess) -> bool:
    return await access.github.file_exists(SETUP_PATH)


async def dispatch(access: RepoAccess, run_id: str) -> None:
    await access.github.dispatch(EVENT, {"run_id": run_id})


# -- routes for the run ------------------------------------------------------------


def runner_router(runtime: Callable[[Request], Runtime]) -> APIRouter:
    router = APIRouter()
    identities: dict[int, RunnerIdentity] = {}
    # Kept in memory: a restart gives a check its allowance back, which is harmless.
    used: Counter[str] = Counter()
    offered: defaultdict[str, set[str]] = defaultdict(set)

    def running_on_github(request: Request) -> Runtime:
        active = runtime(request)
        if active.settings.app_checks_run_on != "github":
            raise HTTPException(404, "not found")
        return active

    async def identify(active: Runtime, request: Request, events: set[str]) -> RunnerClaims:
        identity = identities.setdefault(
            id(active), RunnerIdentity(active.github_http, active.settings.app_check_workflow)
        )
        return await identity.verify(request.headers.get("authorization"), events)

    async def reach(active: Runtime, repo: str) -> RepoAccess:
        try:
            return await active.repos.access(repo)
        except RepoNotConnected as error:
            raise HTTPException(403, "that repository is no longer connected") from error
        except GithubFailure as error:
            raise HTTPException(502, "GitHub is unavailable") from error

    async def enter(request: Request, run_id: str, *, starting: bool = False) -> tuple[Runtime, CheckRow, RepoAccess]:
        active = running_on_github(request)
        claims = await identify(active, request, {_DISPATCH} if starting else {_DISPATCH, *_REPEAT_EVENTS})
        check = read_check(active.store, run_id)
        if check is None or check.repo_id != claims.repo_id:
            raise HTTPException(404, "octo did not start this check")
        if check.event != claims.event:
            raise HTTPException(403, "octo does not accept this run (event_name)")
        if check.stopped(active.poller.clock()):
            raise HTTPException(409, "this check is over")
        if check.github_run != claims.github_run and not (starting and check.github_run is None):
            raise HTTPException(409, "another run has this check")
        access = await reach(active, claims.repo)
        if starting and check.github_run is None:
            update_check(
                active.store, run_id, active.poller.clock(), github_run=claims.github_run, stage="starting_app"
            )
            forget_older(active.store, run_id, check.repo_id)
            active.store.for_repo(check.repo_id).set_meta("story:r", "")
        return active, check, access

    async def enter_open(request: Request, run_id: str) -> tuple[Runtime, CheckRow, RepoAccess]:
        entered = await enter(request, run_id)
        if entered[1].result is not None:
            raise HTTPException(409, "this check is over")
        return entered

    def spend(run_id: str) -> None:
        if used[run_id] >= MODEL_CALLS_PER_CHECK:
            raise HTTPException(429, "this check used up its model calls")
        used[run_id] += 1

    @router.post(RUNNER_PREFIX + "open", response_model=AppCheckStart)
    async def open_check(request: Request) -> AppCheckStart | Response:
        """A push or a pull request asks to repeat what people do.

        204 for every ordinary reason to do nothing: an error here turns the job red in the
        owner's repo. 401 and 403 are only for a token that is really wrong.
        """
        nothing = Response(status_code=204)
        active = runtime(request)
        if active.settings.app_checks_run_on != "github":
            return nothing
        claims = await identify(active, request, _REPEAT_EVENTS)
        connected = connection_for_repo(active.store, claims.repo)
        if connected is None or connected.repo_id != claims.repo_id:
            return nothing
        run_id = f"p{claims.repo_id}-{claims.github_run}-{claims.attempt}"
        if len(run_id) > 40 or re.fullmatch(_SHA, claims.sha) is None:
            raise HTTPException(401, "that identity token is not valid")
        check = read_check(active.store, run_id)
        if check is not None and (check.result is not None or check.stopped(active.poller.clock())):
            return nothing
        number, commit = None, claims.sha
        if check is None and claims.event == "pull_request":
            found = re.fullmatch(r"refs/pull/([1-9][0-9]{0,9})/merge", claims.ref)
            if found is None:
                return nothing
            number = int(found[1])
        try:
            access = await active.repos.access(claims.repo)
            info = await access.github.get_repo()
            if check is None and claims.event == "push" and claims.ref != f"refs/heads/{info.default_branch}":
                return nothing
            if number is not None:
                # The token names the merge commit; the status belongs on the branch's own commit in
                # it. The branch may have moved on since, when an old run is started again.
                parents = await access.github.commit_parents(claims.sha)
                if len(parents) != 2:
                    return nothing
                commit = parents[1]
        except RepoNotConnected:
            return nothing
        except GithubFailure as error:
            if error.outcome.outcome in {"unavailable", "rate_limited"}:
                raise HTTPException(502, "GitHub is unavailable") from error
            return nothing  # octo was removed from the repo, or the pull request is gone
        journeys = read_journeys(active.store, claims.repo_id)
        if check is None and (
            re.fullmatch(_SHA, commit) is None
            or not journeys
            or not open_repeat(
                active.store, run_id, claims.repo_id, active.poller.clock(), github_run=claims.github_run,
                event=claims.event, commit=commit, pull_request=number,
            )
        ):
            return nothing
        await active.store.flush()
        check = read_check(active.store, run_id)
        return AppCheckStart(
            run_id=run_id, repo=access.settings.repo, default_branch=info.default_branch, kind="repeat",
            journeys=journeys, pull_request=check.pull_request,
            may_ask_models=may_ask_models(active.store, check),
        )

    # Fields left at their default are not sent, so an older runner still understands it.
    @router.post(RUNNER_PREFIX + "{run_id}/start", response_model=AppCheckStart, response_model_exclude_defaults=True)
    async def start(run_id: str, request: Request) -> AppCheckStart:
        active, check, access = await enter(request, run_id, starting=True)
        if check.result is not None:
            raise HTTPException(409, "this check is over")
        try:
            info = await access.github.get_repo()
        except GithubFailure as error:
            raise HTTPException(502, "GitHub is unavailable") from error
        return AppCheckStart(
            run_id=run_id, repo=access.settings.repo, default_branch=info.default_branch,
            journeys=read_journeys(active.store, check.repo_id),
        )

    @router.post(RUNNER_PREFIX + "{run_id}/stage", status_code=204)
    async def stage(run_id: str, request: Request, body: AppCheckStage) -> None:
        active, _, _ = await enter_open(request, run_id)
        update_check(active.store, run_id, active.poller.clock(), stage=body.stage)

    @router.post(RUNNER_PREFIX + "{run_id}/activity", status_code=204)
    async def activity(run_id: str, request: Request, body: AppCheckActivityBatch) -> None:
        active, check, _ = await enter_open(request, run_id)
        try:
            add_events(active.store, run_id, check.repo_id, body.items)
        except NotAPicture as error:
            raise HTTPException(422, str(error)) from error
        except StoryFull as error:
            raise HTTPException(429, str(error)) from error

    @router.post(RUNNER_PREFIX + "{run_id}/model", response_model=ModelOutcome)
    async def model(run_id: str, request: Request, body: ModelCallRequest) -> ModelOutcome:
        active, check, access = await enter_open(request, run_id)
        # A fix is a run of its own, named after the check.
        if body.run_id.partition(":")[0] != run_id or body.role not in _ROLES:
            raise HTTPException(422, "that call does not belong to this check")
        if check.kind == "repeat" and not claim_models(active.store, check):
            raise HTTPException(429, "the repeats that may ask models are used up")
        spend(run_id)
        call = body.model_copy(
            # The run may not choose its model, or how much octo trusts what it sends.
            update={"target": access.settings.repo, "model": None, "source": "app_check", "taint": max(body.taint, 2)}
        )
        try:
            return await active.workflow.call_model(call)
        except WorkflowUnavailable as error:
            raise HTTPException(503, "octo's models are unavailable") from error

    @router.get(RUNNER_PREFIX + "{run_id}/offers/{finding_id}")
    async def offer(run_id: str, request: Request, finding_id: str = Path(pattern=_FINDING)) -> dict[str, Any]:
        _, _, access = await enter_open(request, run_id)
        try:
            pull = await access.github.find_offer(head_branch=f"agent/octo-{finding_id}")
        except GithubFailure as error:
            raise HTTPException(502, "GitHub is unavailable") from error
        return {"pr_number": pull.number if pull else None, "pr_url": pull.html_url if pull else None}

    @router.post(RUNNER_PREFIX + "{run_id}/prs", response_model=GithubWriteOutcome)
    async def pull_request(run_id: str, request: Request, body: OpenPrRequest) -> GithubWriteOutcome:
        active, check, access = await enter_open(request, run_id)
        if check.pull_request is not None:
            raise HTTPException(422, "octo only comments on a pull request; it does not open one for it")
        finding = body.issue_id.removeprefix("octo-")
        if (
            body.issue_id == finding
            or re.fullmatch(_FINDING, finding) is None
            or body.idempotency_key != f"{run_id}:{finding}:open-pr"
            or any(file.path.casefold().startswith(".github/") for file in body.files)
        ):
            raise HTTPException(422, "octo can't offer that change")
        offered[run_id].add(finding)
        if len(offered[run_id]) > PRS_PER_CHECK:
            raise HTTPException(429, "this check opened enough pull requests")
        try:
            return await open_draft_pull_request(
                settings=access.settings, github=access.github, store=access.store,
                clock=active.poller.clock, request=body,
            )
        except WriteConflictError as error:
            raise HTTPException(409, str(error)) from error

    @router.post(RUNNER_PREFIX + "{run_id}/finish", status_code=204)
    async def finish(run_id: str, request: Request, body: AppCheckResult) -> None:
        active, check, access = await enter(request, run_id)
        if check.result is None:
            # A repeat's commit is the one GitHub signed for, whatever the run says.
            commit = check.commit if check.kind == "repeat" else body.commit
            result = body.model_copy(
                update={
                    "run_id": run_id,
                    "repo": access.settings.repo,
                    "kind": check.kind,
                    "commit": commit,
                    # The pull request has the change; there is no need to keep it twice.
                    "findings": [f.model_copy(update={"patch": None}) if f.pr_url else f for f in body.findings],
                }
            )
            finish_check(active.store, check, access.settings.repo, result, active.poller.clock())
            await active.store.flush()
            check = read_check(active.store, run_id)
            await keep_story(active, check)
            used.pop(run_id, None)
            offered.pop(run_id, None)
        # Also when sent again: the answer may have been lost before the owner was told.
        if check.kind == "repeat":
            await tell(
                access, active.poller.clock, run_id=run_id, github_run=check.github_run, commit=check.commit,
                pull_request=check.pull_request, result=check.result, goals=check.goals,
            )
            await active.store.flush()

    async def keep_story(active: Runtime, check: CheckRow) -> None:
        result = check.result
        if check.kind == "repeat":
            if result.status == "completed" and all(item.outcome == "works" for item in result.outcomes):
                forget_story(active.store, check.run_id)
                return
            forget_older(active.store, check.run_id, check.repo_id)
        # The website offers to show a run only while its story is kept.
        story = check.run_id if read_events(active.store, check.run_id) else ""
        active.store.for_repo(check.repo_id).set_meta(f"story:{check.run_id[0]}", story)
        await asyncio.to_thread(save_story, active.store, check.run_id, check.repo_id)

    return router
