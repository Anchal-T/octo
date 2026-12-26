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
are let in, and only for the check that octo itself started for that repo.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
import jwt
from agentteam_contracts import (
    AppCheckActivityBatch,
    AppCheckResult,
    AppCheckStage,
    AppCheckStart,
    AppCheckState,
    GithubWriteOutcome,
    ModelCallRequest,
    ModelOutcome,
    OpenPrRequest,
)
from fastapi import APIRouter, HTTPException, Path, Request

from .check_story import (
    NotAPicture,
    StoryFull,
    add_events,
    forget_older,
    save_story,
)
from .client import GithubFailure
from .jwks import JwksError, JwksKeys, JwksUnavailable
from .pr_service import open_draft_pull_request
from .repo_access import RepoAccess, RepoNotConnected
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

WAITING = "waiting_for_github"
WAIT_FOR_START = timedelta(minutes=15)
# The workflow stops itself after 60 minutes, so a longer silence means it is gone.
WAIT_FOR_STAGE = timedelta(minutes=70)
MODEL_CALLS_PER_CHECK = 250
PRS_PER_CHECK = 5
_ROLES = ("reproducer", "fixer", "tester")
_FINDING = r"^[0-9a-f]{16}$"


def setup_file(workflow_ref: str) -> str:
    return f"""\
# Lets octo try this app and offer fixes: https://github.com/Anchal-T/octo
# It runs only when octo starts it. It can read this repo, not change it.
name: octo
on:
  repository_dispatch:
    types: [{EVENT}]
permissions:
  contents: read
  id-token: write # proves to octo which repo is running
jobs:
  check:
    uses: {workflow_ref.replace("@refs/heads/", "@")}
"""


def setup_needed(repo: str, branch: str, workflow_ref: str) -> dict[str, str]:
    content = setup_file(workflow_ref)
    return {
        "path": SETUP_PATH,
        "content": content,
        "url": (
            f"https://github.com/{repo}/new/{quote(branch, safe='')}"
            f"?filename={quote(SETUP_PATH, safe='')}&value={quote(content, safe='')}"
        ),
    }


# -- what is stored ------------------------------------------------------------


@dataclass(frozen=True)
class CheckRow:
    run_id: str
    repo_id: int
    stage: str
    github_run: str | None
    result: AppCheckResult | None
    updated_at: datetime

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
            result = AppCheckResult(run_id=self.run_id, repo=repo, status="failed", reason=reason)
        return AppCheckState(
            run_id=self.run_id, repo=repo, stage="done" if result else self.stage, result=result,
            github_url=f"https://github.com/{repo}/actions/runs/{self.github_run}" if self.github_run else None,
        )


def read_check(store: Store, run_id: str) -> CheckRow | None:
    with store.connection() as connection:
        row = connection.execute(
            "SELECT r.*, c.repo_id FROM app_check_run r JOIN app_checks c USING (run_id) WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    if row is None:
        return None
    return CheckRow(
        run_id=row["run_id"],
        repo_id=row["repo_id"],
        stage=row["stage"],
        github_run=row["github_run"],
        result=AppCheckResult.model_validate_json(row["result_json"]) if row["result_json"] else None,
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def add_check(store: Store, run_id: str, now: datetime) -> None:
    with store.connection() as connection:
        connection.execute(
            "INSERT INTO app_check_run (run_id, stage, updated_at) VALUES (?, ?, ?)",
            (run_id, WAITING, now.astimezone(UTC).isoformat()),
        )


def update_check(store: Store, run_id: str, now: datetime, **values: str) -> None:
    values["updated_at"] = now.astimezone(UTC).isoformat()
    with store.connection() as connection:
        connection.execute(
            f"UPDATE app_check_run SET {', '.join(f'{name} = ?' for name in values)} WHERE run_id = ?",
            (*values.values(), run_id),
        )


# -- who is asking ---------------------------------------------------------------


@dataclass(frozen=True)
class RunnerClaims:
    repo: str
    repo_id: int
    github_run: str


class RunnerIdentity:
    def __init__(self, http: httpx.AsyncClient, workflow_ref: str) -> None:
        self._keys = JwksKeys(http)
        self._workflow_ref = workflow_ref

    async def verify(self, authorization: str | None) -> RunnerClaims:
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
            "event_name": "repository_dispatch",
            # The owner of a self-hosted machine could read the token and use it elsewhere.
            "runner_environment": "github-hosted",
        }
        for name, value in expected.items():
            if claims.get(name) != value:
                raise HTTPException(403, f"octo does not accept this run ({name})")
        try:
            return RunnerClaims(str(claims["repository"]), int(claims["repository_id"]), str(claims["run_id"]))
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

    async def enter(request: Request, run_id: str, *, starting: bool = False) -> tuple[Runtime, CheckRow, RepoAccess]:
        active = runtime(request)
        if active.settings.app_checks_run_on != "github":
            raise HTTPException(404, "not found")
        identity = identities.setdefault(
            id(active), RunnerIdentity(active.github_http, active.settings.app_check_workflow)
        )
        claims = await identity.verify(request.headers.get("authorization"))
        check = read_check(active.store, run_id)
        if check is None or check.repo_id != claims.repo_id:
            raise HTTPException(404, "octo did not start this check")
        if check.stopped(active.poller.clock()):
            raise HTTPException(409, "this check is over")
        if check.github_run != claims.github_run and not (starting and check.github_run is None):
            raise HTTPException(409, "another run has this check")
        try:
            access = await active.repos.access(claims.repo)
        except RepoNotConnected as error:
            raise HTTPException(403, "that repository is no longer connected") from error
        except GithubFailure as error:
            raise HTTPException(502, "GitHub is unavailable") from error
        if starting and check.github_run is None:
            update_check(
                active.store, run_id, active.poller.clock(), github_run=claims.github_run, stage="starting_app"
            )
            forget_older(active.store, run_id, check.repo_id)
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

    @router.post(RUNNER_PREFIX + "{run_id}/start", response_model=AppCheckStart)
    async def start(run_id: str, request: Request) -> AppCheckStart:
        _, check, access = await enter(request, run_id, starting=True)
        if check.result is not None:
            raise HTTPException(409, "this check is over")
        try:
            info = await access.github.get_repo()
        except GithubFailure as error:
            raise HTTPException(502, "GitHub is unavailable") from error
        return AppCheckStart(run_id=run_id, repo=access.settings.repo, default_branch=info.default_branch)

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
        active, _, access = await enter_open(request, run_id)
        # A fix is a run of its own, named after the check.
        if body.run_id.partition(":")[0] != run_id or body.role not in _ROLES:
            raise HTTPException(422, "that call does not belong to this check")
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
        active, _, access = await enter_open(request, run_id)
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
        if check.result is not None:
            return  # sent again after a lost answer
        result = body.model_copy(
            update={
                "run_id": run_id,
                "repo": access.settings.repo,
                # The pull request has the change; there is no need to keep it twice.
                "findings": [f.model_copy(update={"patch": None}) if f.pr_url else f for f in body.findings],
            }
        )
        update_check(
            active.store, run_id, active.poller.clock(), stage="done",
            result_json=json.dumps(result.model_dump(mode="json")),
        )
        await active.store.flush()
        await asyncio.to_thread(save_story, active.store, run_id, check.repo_id)
        used.pop(run_id, None)
        offered.pop(run_id, None)

    return router
