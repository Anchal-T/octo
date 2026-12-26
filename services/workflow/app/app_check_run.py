"""The durable run behind one app check, and the routes that start and read it."""

from __future__ import annotations

import asyncio
import hmac
import os
import tarfile
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import restate
from agentteam_contracts import (
    AppCheckRequest,
    AppCheckResult,
    AppCheckState,
    GithubWriteOutcome,
    ModelCallRequest,
    ModelOutcome,
)
from fastapi import APIRouter, Header, HTTPException
from restate.client_types import HttpError as RestateHttpError

from .appcheck.bench import AppBench
from .appcheck.explore import Cap
from .appcheck.launch import TOOLS_IMAGE, AppProcess
from .appcheck.offer import pull_request
from .appcheck.repair import Fix
from .appcheck.run import Limits, run_app_check
from .issue_run_v2 import (
    RestateStepJournal,
    _durable_github_write,
    call_model,
    settings,
)
from .sandbox import DockerSandbox


@dataclass(frozen=True)
class AppCheckSettings:
    enabled: bool = False
    internal_token: str = ""
    workdir: str = "/var/lib/agent-team/app-checks"
    build_network: str = ""
    goals: int = Limits.goals
    turns: int = Limits.turns
    fixes: int = Limits.fixes

    @classmethod
    def from_env(cls) -> AppCheckSettings:
        return cls(
            enabled=os.getenv("APP_CHECKS_ENABLED", "false").strip().lower() in {"1", "true", "yes"},
            internal_token=os.getenv("OCTO_INTERNAL_TOKEN", "").strip(),
            workdir=os.getenv("APP_CHECK_WORKDIR") or cls.workdir,
            build_network=os.getenv("APP_CHECK_BUILD_NETWORK", "").strip(),
            goals=int(os.getenv("APP_CHECK_GOALS") or cls.goals),
            turns=int(os.getenv("APP_CHECK_TURNS") or cls.turns),
            fixes=int(os.getenv("APP_CHECK_FIXES") or cls.fixes),
        )


config = AppCheckSettings.from_env()
# Building an app or replaying a flow can keep one step busy for many minutes.
app_check = restate.Workflow(
    "AppCheck",
    journal_retention=timedelta(days=7),
    inactivity_timeout=timedelta(minutes=45),
    abort_timeout=timedelta(minutes=5),
)
# A run that sleeps through a rate limit finds its app still running here.
_benches: dict[str, AppBench] = {}
router = APIRouter()


def _internal_headers() -> dict[str, str]:
    return {"X-Octo-Internal": config.internal_token}


def fetch_head(repo: str) -> dict[str, Any]:
    with httpx.Client(base_url=settings.github_url, timeout=30) as client:
        response = client.get(f"/v1/repos/{repo}/head", headers=_internal_headers())
    if response.status_code == 404:
        return {"error": "octo can't read that repository. Connect it again"}
    response.raise_for_status()
    return response.json()


def fetch_offer(repo: str, finding_id: str) -> dict[str, Any]:
    with httpx.Client(base_url=settings.github_url, timeout=30) as client:
        response = client.get(f"/v1/repos/{repo}/offers/{finding_id}", headers=_internal_headers())
    response.raise_for_status()
    return response.json()


def fetch_source(repo: str, sha: str, target: Path) -> None:
    """Unpack one commit. Links that lead out of the folder are refused."""
    with tempfile.TemporaryFile() as archive:
        with httpx.Client(base_url=settings.github_url, timeout=120) as client, client.stream(
            "GET", f"/v1/repos/{repo}/archive/{sha}", headers=_internal_headers()
        ) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                archive.write(chunk)
        archive.seek(0)
        unpack(archive, target)


def unpack(archive: Any, target: Path) -> None:
    with tarfile.open(fileobj=archive, mode="r:gz") as tar:
        for member in tar:
            # GitHub puts everything in one top folder.
            _, _, name = member.name.partition("/")
            if name:
                tar.extract(member.replace(name=name), target, filter="data")


async def call_github_internal(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=settings.github_url, timeout=120) as client:
        response = await client.request(method, path, json=payload, headers=_internal_headers())
        response.raise_for_status()
        return response.json()


def limits() -> Limits:
    strict = settings.models_budget_mode == "strict"
    return Limits(
        goals=config.goals,
        turns=config.turns,
        fixes=config.fixes,
        cmd_timeout_s=settings.sandbox_cmd_timeout_s,
        reproducer_cap=Cap(settings.reproducer_prompt_token_cap, strict),
        fixer_cap=Cap(settings.fixer_prompt_token_cap, strict),
        tester_cap=Cap(settings.tester_prompt_token_cap, strict),
    )


def bench_for(request: AppCheckRequest, sha: str) -> AppBench:
    if request.run_id not in _benches:
        _benches[request.run_id] = AppBench(
            f"octo-{request.run_id}",
            Path(config.workdir) / request.run_id,
            partial(fetch_source, request.repo, sha),
            launcher=partial(AppProcess, build_network=config.build_network),
        )
    return _benches[request.run_id]


def pr_opener(
    request: AppCheckRequest,
    head: dict[str, Any],
    write: Callable[[str, str, dict[str, Any]], Awaitable[GithubWriteOutcome]],
) -> Callable[[dict[str, Any], Fix, str], Awaitable[dict[str, Any]]]:
    async def open_pr(finding: dict[str, Any], fix: Fix, body: str) -> dict[str, Any]:
        offer = pull_request(
            request.run_id, finding, fix, body, base_commit=head["head_sha"], base_branch=head["default_branch"]
        )
        try:
            opened = await write(
                f"open-pr:{finding['id']}", f"/v1/repos/{request.repo}/prs", offer.model_dump(mode="json")
            )
        except restate.TerminalError as error:
            if error.status_code == 409:  # the run was cancelled
                raise
            # The other findings are still worth reporting.
            return {"reason": "octo has a fix, but GitHub refused the pull request"}
        return {"pr_number": opened.pr_number, "pr_url": opened.html_url}

    return open_pr


@app_check.main(name="run", workflow_retention=timedelta(days=14))
async def run_check(ctx: restate.WorkflowContext, request: AppCheckRequest) -> AppCheckResult:
    ctx.set("repo", request.repo)
    ctx.set("stage", "starting_app")
    journal = RestateStepJournal(ctx, request.repo)
    head = await journal.run_step("head", fetch_head, request.repo)
    if "error" in head:
        return AppCheckResult(run_id=request.run_id, repo=request.repo, status="failed", reason=head["error"])
    bench = bench_for(request, head["head_sha"])

    async def write(step: str, path: str, payload: dict[str, Any]) -> GithubWriteOutcome:
        return await _durable_github_write(ctx, step, "POST", path, payload, call=call_github_internal)

    async def find_offer(finding: dict[str, Any]) -> dict[str, Any] | None:
        offer = await journal.run_step(f"offer:{finding['id']}", fetch_offer, request.repo, finding["id"])
        return offer if offer["pr_number"] else None

    try:
        result = await run_app_check(
            journal=journal,
            bench=bench,
            sandbox=lambda commit: DockerSandbox(image=TOOLS_IMAGE, repo_path=bench.repo(), base_commit=commit),
            run_id=request.run_id,
            repo=request.repo,
            flows=request.flows,
            limits=limits(),
            open_pr=pr_opener(request, head, write),
            find_offer=find_offer,
            on_stage=lambda stage: ctx.set("stage", stage),
        )
    except restate.TerminalError:
        await _close(request.run_id)
        raise
    # Any other exit is Restate pausing or retrying this run, which comes back
    # for the same app.
    await _close(request.run_id)
    return result


async def _close(run_id: str) -> None:
    bench = _benches.pop(run_id, None)
    if bench is not None:
        await asyncio.to_thread(bench.close)


@app_check.handler(name="info")
async def check_info(ctx: restate.WorkflowSharedContext) -> AppCheckState:
    return AppCheckState(
        run_id=ctx.key(),
        repo=await ctx.get("repo", type_hint=str) or "",
        stage=await ctx.get("stage", type_hint=str) or "starting_app",
    )


def _authorize(given: str) -> None:
    if not config.enabled or not config.internal_token:
        raise HTTPException(503, "app checks are off; set APP_CHECKS_ENABLED and OCTO_INTERNAL_TOKEN")
    if not hmac.compare_digest(given.encode(), config.internal_token.encode()):
        raise HTTPException(401, "not allowed")


@router.post("/v1/app-checks", status_code=202, response_model=AppCheckState)
async def start_check(request: AppCheckRequest, x_octo_internal: str = Header(default="")) -> AppCheckState:
    _authorize(x_octo_internal)
    try:
        async with restate.create_client(settings.restate_ingress) as client:
            await client.workflow_send(run_check, key=request.run_id, arg=request)
    except RestateHttpError as error:
        if error.status_code != 409:  # already started
            raise HTTPException(502, "Restate refused the check") from error
    except httpx.HTTPError as error:
        raise HTTPException(503, "Restate is unavailable") from error
    return AppCheckState(run_id=request.run_id, repo=request.repo, stage="starting_app")


@router.post("/v1/app-checks/model", response_model=ModelOutcome)
def model_for_check(request: ModelCallRequest, x_octo_internal: str = Header(default="")) -> ModelOutcome:
    """One model call for a check on GitHub's machines. The github service checks who asks."""
    _authorize(x_octo_internal)
    return call_model(request)


@router.get("/v1/app-checks/{run_id}", response_model=AppCheckState)
async def read_check(run_id: str, x_octo_internal: str = Header(default="")) -> AppCheckState:
    _authorize(x_octo_internal)
    try:
        async with httpx.AsyncClient(base_url=settings.restate_ingress, timeout=5) as http:
            response = await http.post(
                "/restate/output",
                json={"target": "workflow", "workflowName": "AppCheck", "workflowKey": run_id},
            )
        output = response.json()
        message = output.get("message") if isinstance(output, dict) else None
        if response.status_code == 470 or message == "not ready":
            async with restate.create_client(settings.restate_ingress) as client:
                return await client.workflow_call(check_info, key=run_id, arg=None)
    except (httpx.HTTPError, RestateHttpError, ValueError) as error:
        raise HTTPException(503, "Restate is unavailable") from error
    if response.status_code == 404 or message == "not found":
        raise HTTPException(404, "no such check")
    if response.is_error:
        # The run itself failed. Say so, so that a new one can start.
        result = AppCheckResult(run_id=run_id, repo="", status="failed", reason="octo hit a problem of its own")
        return AppCheckState(run_id=run_id, repo="", stage="done", result=result)
    result = AppCheckResult.model_validate(output)
    return AppCheckState(run_id=run_id, repo=result.repo, stage="done", result=result)
