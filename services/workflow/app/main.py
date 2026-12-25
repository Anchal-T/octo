import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import restate
from agentteam_common import (
    Settings,
    load_agentteam_config,
    strip_root_path,
    workflow_key,
)
from agentteam_common.findings import (
    classify_signal,
    deterministic_triage,
    fingerprint_signal,
)
from agentteam_contracts import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResult,
    FindingIngestRequest,
    FindingIngestResult,
    FindingOccurrenceWrite,
    FindingUpsertResult,
    IssueRunRequest,
    IssueRunRequestV2,
    IssueRunResult,
    IssueRunResultV2,
    LogObservation,
    LogSample,
    MaintenanceQueue,
    ModelCallRequest,
    ModelOutcome,
    ObservationBatch,
    ObservationCollectRequest,
    ObservationReceipt,
    OperatorRunStatus,
    RunProgress,
    RunStartAccepted,
    RunStatus,
    RunStatusV2,
    Sampling,
    TaskActionRequest,
    TaskLaunchResult,
    TaskResolveResult,
)
from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from restate.client_types import HttpError as RestateHttpError

from .app_check_run import app_check
from .app_check_run import router as app_check_router
from .caretaker import caretaker
from .checkpoints import CheckpointError
from .failure_reconciliation import reconciler
from .issue_run_v2 import (
    approve_issue_v2,
    info_issue_v2,
    issue_run_v2,
    run_issue_v2,
)
from .models import Ledger, ModelClient, Store
from .models.pools import pin_for
from .operator_status import inspect_progress, inspect_run
from .plan import (
    build_issue_plan,
    build_issue_plan_v1,
    build_triage_proposal_v1,
    map_triage_commit_v1,
    map_triage_return_v1,
    map_triage_run_v1,
)
from .retries import WaitDecision, decide_delay, decide_wait
from .triage import parse_triage, triage_messages

settings = Settings.from_env()
agentteam_config = load_agentteam_config()
issue_run = restate.Workflow("IssueRun")
issue_run_v1 = restate.Workflow("IssueRunV1")
_model_client: ModelClient | None = None
app = FastAPI(title="Agent Team Workflow")
app.include_router(app_check_router)

COLLECT_PATH = "/v1/apps/observations/collect"
MEMORY_OBSERVATIONS_PATH = "/v1/apps/observations"
FINDINGS_INGEST_PATH = "/v1/apps/findings/ingest"
MEMORY_FINDINGS_PATH = "/v1/apps/findings"
TASK_QUEUE_PATH = "/v1/apps/tasks/queue"
TASK_RESOLVE_PATH = "/v1/apps/tasks/resolve"
TASK_LAUNCH_PATH = "/v1/apps/tasks/launch"
ISSUE_MIRRORING = False
_FINDING_ROUTE_PREFIXES = (
    "/v1/apps/findings",
    "/v1/apps/tasks",
)


@app.exception_handler(RequestValidationError)
async def handle_request_validation_error(
    request: Request, error: RequestValidationError
):
    route_path = strip_root_path(request.url.path, request.scope.get("root_path", ""))
    if route_path == COLLECT_PATH:
        return JSONResponse(
            status_code=422,
            content={"detail": "invalid observation collection request"},
        )
    if any(
        route_path == prefix or route_path.startswith(prefix + "/")
        for prefix in _FINDING_ROUTE_PREFIXES
    ):
        return JSONResponse(
            status_code=422, content={"detail": "invalid finding request"}
        )
    details = [
        {"loc": item["loc"], "msg": item["msg"], "type": item["type"]}
        for item in error.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": details})


@app.exception_handler(HTTPException)
async def handle_http_exception(request: Request, error: HTTPException):
    if isinstance(error.__cause__, RecursionError):
        return JSONResponse(
            status_code=422, content={"detail": "request body is nested too deeply"}
        )
    return await http_exception_handler(request, error)


@app.exception_handler(RecursionError)
async def handle_recursion_error(request: Request, error: RecursionError):
    return JSONResponse(
        status_code=422, content={"detail": "request body is nested too deeply"}
    )


def current_basis() -> str:
    return datetime.now(UTC).isoformat()


def call_model(request: ModelCallRequest) -> ModelOutcome:
    global _model_client
    if _model_client is None:
        store = Store(settings)
        _model_client = ModelClient(
            settings=settings,
            ledger=Ledger(settings, store),
            store=store,
            http=httpx.Client(),
            now=lambda: datetime.now(UTC),
        )
    return _model_client.call(request)


async def post_memory(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=settings.memory_url, timeout=10) as client:
        response = await client.post(path, json=payload)
        response.raise_for_status()
        return response.json()


async def get_memory(path: str, params: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(base_url=settings.memory_url, timeout=10) as client:
        response = await client.get(path, params=params)
        response.raise_for_status()
        return response.json()


@issue_run.main()
async def run_issue(
    ctx: restate.WorkflowContext, request: IssueRunRequest
) -> IssueRunResult:
    if request.read_basis is None:
        basis = await ctx.run_typed("read-basis", current_basis)
        request = request.model_copy(
            update={"read_basis": datetime.fromisoformat(basis)}
        )
    plan = build_issue_plan(request)

    await ctx.run_typed(
        "create-round",
        post_memory,
        path="/v1/rounds",
        payload=plan.round.model_dump(mode="json"),
    )
    await ctx.run_typed(
        "record-issue",
        post_memory,
        path="/v1/events",
        payload=plan.event.model_dump(mode="json"),
    )
    await ctx.run_typed(
        "record-triage-run",
        post_memory,
        path="/v1/runs",
        payload=plan.run.model_dump(mode="json"),
    )
    await ctx.run_typed(
        "write-stub-proposal",
        post_memory,
        path=f"/v1/rounds/{plan.round_id}/proposals",
        payload=plan.proposal.model_dump(mode="json"),
    )
    await ctx.run_typed(
        "commit-round",
        post_memory,
        path=f"/v1/rounds/{plan.round_id}/commit",
        payload={},
    )

    return IssueRunResult(
        issue_id=request.issue_id,
        round_id=plan.round_id,
        event_id=plan.event_id,
        run_id=plan.run_id,
        proposal_id=plan.proposal_id,
        status="committed",
    )


@issue_run_v1.main()
async def run_issue_v1(
    ctx: restate.WorkflowContext, request: IssueRunRequest
) -> IssueRunResult:
    try:
        allowed_areas = agentteam_config.repo(request.repo).allowed_area_names
    except ValueError as error:
        raise restate.TerminalError("repository is not configured") from error

    if request.read_basis is None:
        basis = await ctx.run_typed("read-basis", current_basis)
        request = request.model_copy(
            update={"read_basis": datetime.fromisoformat(basis)}
        )
    try:
        plan = build_issue_plan_v1(request)
    except (ValidationError, ValueError) as error:
        raise restate.TerminalError("invalid triager issue plan") from error

    await ctx.run_typed(
        "open-round",
        post_memory,
        path="/v1/rounds",
        payload=plan.round.model_dump(mode="json"),
    )
    await ctx.run_typed(
        "record-issue",
        post_memory,
        path="/v1/events",
        payload=plan.event.model_dump(mode="json"),
    )

    triager_provider = pin_for("triager", settings).pool
    model_request = ModelCallRequest(
        run_id=plan.run_id,
        step="triage",
        role="triager",
        target=f"{request.repo}/issues/{request.issue_id}",
        messages=triage_messages(
            request.title, request.body, allowed_areas=allowed_areas
        ),
        sampling=Sampling(),
        taint=2,
        source="github_issue",
    )
    for call_number in (1, 2):
        outcome = await ctx.run_typed(
            f"triage-call:{call_number}",
            call_model,
            restate.RunOptions(type_hint=ModelOutcome, max_attempts=2),
            request=model_request,
        )
        if outcome.outcome == "completed":
            break
        if outcome.outcome in ("failed", "ledger_unavailable"):
            raise restate.TerminalError(
                f"triager {outcome.outcome}: {outcome.error_code or 'unspecified'}"
            )
        if outcome.outcome == "throttled":
            if outcome.retry_in is None:
                raise restate.TerminalError("triager throttle is missing retry_in")
            if call_number == 2:
                return map_triage_return_v1(plan, outcome, provider=triager_provider)
            wait = await ctx.run_typed(
                f"triage-throttle-wait:{call_number}",
                decide_delay,
                restate.RunOptions(type_hint=WaitDecision),
                delay_s=outcome.retry_in,
                cap_s=settings.triager_wait_cap_s,
            )
            if wait["action"] == "return":
                return map_triage_return_v1(plan, outcome, provider=triager_provider)
            wait_s = wait["wait_s"]
            if wait_s is None:
                raise restate.TerminalError("triager wait decision is missing wait_s")
            await ctx.sleep(
                timedelta(seconds=wait_s),
                name=f"triage-throttle:{call_number}",
            )
            continue

        if outcome.retry_at is None:
            raise restate.TerminalError("triager quota stop is missing retry_at")
        wait = await ctx.run_typed(
            f"triage-wait:{call_number}",
            decide_wait,
            restate.RunOptions(type_hint=WaitDecision),
            retry_at=outcome.retry_at,
            decided_at=outcome.decided_at,
            cap_s=settings.triager_wait_cap_s,
        )
        if wait["action"] == "return" or call_number == 2:
            return map_triage_return_v1(plan, outcome, provider=triager_provider)
        wait_s = wait["wait_s"]
        if wait_s is None:
            raise restate.TerminalError("triager wait decision is missing wait_s")
        await ctx.sleep(
            timedelta(seconds=wait_s),
            name=f"triage-quota:{call_number}",
        )

    else:
        raise restate.TerminalError("triager did not complete within two calls")

    triage = parse_triage(outcome.text, allowed_areas=allowed_areas)
    try:
        run = map_triage_run_v1(plan, outcome)
        proposal = build_triage_proposal_v1(plan, outcome, triage)
        result = map_triage_commit_v1(plan, outcome, triage, provider=triager_provider)
    except (ValidationError, ValueError) as error:
        raise restate.TerminalError("invalid triage result") from error
    await ctx.run_typed(
        "record-triager-run",
        post_memory,
        path="/v1/runs",
        payload=run.model_dump(mode="json"),
    )
    await ctx.run_typed(
        "write-route-proposal",
        post_memory,
        path=f"/v1/rounds/{plan.round_id}/proposals",
        payload=proposal.model_dump(mode="json"),
    )
    await ctx.run_typed(
        "commit-round",
        post_memory,
        path=f"/v1/rounds/{plan.round_id}/commit",
        payload={},
    )
    return result


app.mount(
    "/restate/v1",
    restate.app(
        services=[
            issue_run,
            issue_run_v1,
            issue_run_v2,
            app_check,
            reconciler,
            caretaker,
        ]
    ),
)


@app.get("/healthz")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/issues/{issue_id}/run", response_model=IssueRunResult)
async def start_issue(issue_id: str, request: IssueRunRequest) -> IssueRunResult:
    if issue_id != request.issue_id:
        raise HTTPException(status_code=422, detail="issue_id does not match the path")
    key = workflow_key(issue_id, request.attempt)
    try:
        async with restate.create_client(settings.restate_ingress) as client:
            return await client.workflow_call(run_issue_v1, key=key, arg=request)
    except RestateHttpError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.body or error.message,
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Restate is unavailable") from error


@app.post(
    "/v1/issues/{issue_id}/start",
    response_model=RunStartAccepted,
    status_code=202,
)
async def start_issue_async(
    issue_id: str, request: IssueRunRequest
) -> RunStartAccepted:
    if issue_id != request.issue_id:
        raise HTTPException(status_code=422, detail="issue_id does not match the path")
    key = workflow_key(issue_id, request.attempt)
    try:
        async with restate.create_client(settings.restate_ingress) as client:
            handle = await client.workflow_send(
                run_issue_v1,
                key=key,
                arg=request,
            )
        return RunStartAccepted(
            issue_id=issue_id,
            invocation_id=handle.invocation_id,
            attempt=request.attempt,
        )
    except RestateHttpError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.body or error.message,
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Restate is unavailable") from error


@app.get(
    "/v1/issues/{issue_id}/run",
    response_model=IssueRunResult | RunStatus,
)
async def issue_run_status(
    issue_id: str,
    attempt: int = Query(default=1, ge=1, le=99),
) -> IssueRunResult | RunStatus | JSONResponse:
    key = workflow_key(issue_id, attempt)
    try:
        async with httpx.AsyncClient(
            base_url=settings.restate_ingress, timeout=5
        ) as client:
            response = await client.post(
                "/restate/output",
                json={
                    "target": "workflow",
                    "workflowName": "IssueRunV1",
                    "workflowKey": key,
                },
            )
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Restate is unavailable") from error

    try:
        output = response.json()
    except ValueError as error:
        raise HTTPException(status_code=502, detail="Invalid Restate output") from error

    if response.status_code == 470 or (
        isinstance(output, dict) and output.get("message") == "not ready"
    ):
        status = RunStatus(issue_id=issue_id, attempt=attempt)
        return JSONResponse(
            status_code=202,
            content=status.model_dump(mode="json"),
        )
    if response.status_code == 404 or (
        isinstance(output, dict) and output.get("message") == "not found"
    ):
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if response.is_error:
        raise HTTPException(
            status_code=response.status_code,
            detail=output.get("message", "Restate request failed")
            if isinstance(output, dict)
            else "Restate request failed",
        )
    try:
        return IssueRunResult.model_validate(output)
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=502, detail="Invalid Restate output") from error


@app.post("/v2/issues/{issue_id}/run", response_model=IssueRunResultV2)
async def start_issue_v2(issue_id: str, request: IssueRunRequestV2) -> IssueRunResultV2:
    if issue_id != request.issue_id:
        raise HTTPException(status_code=422, detail="issue_id does not match the path")
    key = workflow_key(issue_id, request.attempt)
    try:
        async with restate.create_client(settings.restate_ingress) as client:
            return await client.workflow_call(run_issue_v2, key=key, arg=request)
    except RestateHttpError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.body or error.message,
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Restate is unavailable") from error


@app.post(
    "/v2/issues/{issue_id}/start",
    response_model=RunStartAccepted,
    status_code=202,
)
async def start_issue_v2_async(
    issue_id: str, request: IssueRunRequestV2
) -> RunStartAccepted:
    if issue_id != request.issue_id:
        raise HTTPException(status_code=422, detail="issue_id does not match the path")
    key = workflow_key(issue_id, request.attempt)
    try:
        async with restate.create_client(settings.restate_ingress) as client:
            handle = await client.workflow_send(
                run_issue_v2,
                key=key,
                arg=request,
            )
        return RunStartAccepted(
            issue_id=issue_id,
            invocation_id=handle.invocation_id,
            attempt=request.attempt,
        )
    except RestateHttpError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.body or error.message,
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Restate is unavailable") from error


@app.get(
    "/v2/issues/{issue_id}/run",
    response_model=IssueRunResultV2 | RunStatusV2,
)
async def issue_run_v2_status(
    issue_id: str,
    attempt: int = Query(default=1, ge=1, le=99),
) -> IssueRunResultV2 | RunStatusV2 | JSONResponse:
    key = workflow_key(issue_id, attempt)
    try:
        async with httpx.AsyncClient(
            base_url=settings.restate_ingress, timeout=5
        ) as http:
            response = await http.post(
                "/restate/output",
                json={
                    "target": "workflow",
                    "workflowName": "IssueRunV2",
                    "workflowKey": key,
                },
            )
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Restate is unavailable") from error

    try:
        output = response.json()
    except ValueError as error:
        raise HTTPException(status_code=502, detail="Invalid Restate output") from error

    if response.status_code == 470 or (
        isinstance(output, dict) and output.get("message") == "not ready"
    ):
        status_v2 = RunStatusV2(issue_id=issue_id, attempt=attempt)
        try:
            async with restate.create_client(settings.restate_ingress) as client:
                status_v2 = await client.workflow_call(info_issue_v2, key=key, arg=None)
        except (RestateHttpError, httpx.HTTPError):
            status_v2 = RunStatusV2(issue_id=issue_id, attempt=attempt)
        return JSONResponse(
            status_code=202,
            content=status_v2.model_dump(mode="json"),
        )
    if response.status_code == 404 or (
        isinstance(output, dict) and output.get("message") == "not found"
    ):
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if response.is_error:
        raise HTTPException(
            status_code=response.status_code,
            detail=output.get("message", "Restate request failed")
            if isinstance(output, dict)
            else "Restate request failed",
        )
    try:
        return IssueRunResultV2.model_validate(output)
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=502, detail="Invalid Restate output") from error


@app.get("/v2/issues/{issue_id}/status", response_model=OperatorRunStatus)
def operator_run_status(
    issue_id: str = Path(min_length=1, max_length=200),
    attempt: int = Query(default=1, ge=1, le=99),
) -> OperatorRunStatus:
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            result = inspect_run(client, settings, issue_id, attempt)
    except (httpx.HTTPError, OSError, sqlite3.Error, CheckpointError) as error:
        raise HTTPException(
            status_code=503, detail="Run status evidence is unavailable"
        ) from error
    except (ValueError, TypeError, KeyError) as error:
        raise HTTPException(
            status_code=502, detail="Invalid run status evidence"
        ) from error
    if result is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    return result


@app.get("/v2/issues/{issue_id}/progress", response_model=RunProgress)
def run_progress(
    issue_id: str = Path(min_length=1, max_length=200),
    attempt: int = Query(default=1, ge=1, le=99),
) -> RunProgress:
    """Public-safe progress of one run attempt (read-only; feeds the gateway)."""
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            result = inspect_progress(client, settings, issue_id, attempt)
    except (httpx.HTTPError, OSError) as error:
        raise HTTPException(
            status_code=503, detail="Run progress evidence is unavailable"
        ) from error
    except (ValueError, TypeError, KeyError) as error:
        raise HTTPException(
            status_code=502, detail="Invalid run progress evidence"
        ) from error
    if result is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    return result


@app.post(
    "/v2/issues/{issue_id}/approve",
    response_model=ApprovalResult,
)
async def approve_issue_v2_route(
    issue_id: str, request: ApprovalRequest
) -> ApprovalResult:
    if issue_id != request.issue_id:
        raise HTTPException(status_code=422, detail="issue_id does not match the path")
    key = workflow_key(issue_id, request.attempt)
    decision = ApprovalDecision(
        approved=request.approved,
        by=request.by,
        reason=request.reason,
        head_sha=request.head_sha,
        review_id=request.review_id,
        source=request.source,
    )
    try:
        async with restate.create_client(settings.restate_ingress) as client:
            return await client.workflow_call(
                approve_issue_v2,
                key=key,
                arg=decision,
            )
    except RestateHttpError as error:
        if error.status_code == 409:
            return ApprovalResult(
                issue_id=issue_id,
                attempt=request.attempt,
                status="already_decided",
            )
        raise HTTPException(
            status_code=error.status_code,
            detail=error.body or error.message,
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Restate is unavailable") from error


@app.post(
    COLLECT_PATH,
    response_model=ObservationReceipt,
    status_code=201,
)
async def collect_observations(
    request: ObservationCollectRequest,
) -> ObservationReceipt:
    # Drop raw log text before any HTTP call: keep only its line count
    # (``str.splitlines`` universal-newline semantics). Request already
    # validated; Memory revalidates the batch on receipt.
    safe_observations = [
        LogObservation(line_count=len(item.text.splitlines()))
        if isinstance(item, LogSample)
        else item
        for item in request.observations
    ]
    batch = ObservationBatch(
        **request.model_dump(exclude={"observations"}),
        observations=safe_observations,
    )
    try:
        raw_receipt = await post_memory(
            MEMORY_OBSERVATIONS_PATH, batch.model_dump(mode="json")
        )
        return ObservationReceipt.model_validate(raw_receipt)
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 409:
            raise HTTPException(
                status_code=409, detail="observation collection conflict"
            ) from error
        if error.response.status_code == 503:
            raise HTTPException(
                status_code=503, detail="Memory is unavailable"
            ) from error
        raise HTTPException(
            status_code=502, detail="Invalid Memory response"
        ) from error
    except httpx.HTTPError as error:
        raise HTTPException(status_code=503, detail="Memory is unavailable") from error
    except (TypeError, ValueError) as error:
        raise HTTPException(
            status_code=502, detail="Invalid Memory response"
        ) from error


def _memory_http_error(error: Exception, conflict_detail: str) -> HTTPException:
    if isinstance(error, httpx.HTTPStatusError):
        if error.response.status_code == 409:
            return HTTPException(status_code=409, detail=conflict_detail)
        if error.response.status_code == 503:
            return HTTPException(status_code=503, detail="Memory is unavailable")
        if error.response.status_code == 404:
            return HTTPException(status_code=404, detail="task not found")
        return HTTPException(status_code=502, detail="Invalid Memory response")
    if isinstance(error, httpx.HTTPError):
        return HTTPException(status_code=503, detail="Memory is unavailable")
    return HTTPException(status_code=502, detail="Invalid Memory response")


@app.post(
    FINDINGS_INGEST_PATH,
    response_model=FindingIngestResult,
    status_code=201,
)
async def ingest_findings(request: FindingIngestRequest) -> FindingIngestResult:
    # Fingerprint and classify before any model or GitHub call. Issue mirroring
    # stays off unless an owner decision turns it on; V7 never writes issues.
    if ISSUE_MIRRORING:
        raise HTTPException(
            status_code=501, detail="issue mirroring is not implemented"
        )
    items: list[FindingUpsertResult] = []
    try:
        for signal in request.signals:
            fingerprint = fingerprint_signal(
                request.scope,
                signal,
                environment_digest=request.environment_digest,
                source_sha=request.source_sha,
            )
            classification, eligible, _exclusion = classify_signal(signal)
            write = FindingOccurrenceWrite(
                scope=request.scope,
                source_sha=request.source_sha,
                manifest_digest=request.manifest_digest,
                environment_digest=request.environment_digest,
                run_id=request.run_id,
                cycle_id=request.cycle_id,
                producer=request.producer,
                collection_id=request.collection_id,
                seen_at=request.seen_at,
                profile=request.profile,
                fingerprint=fingerprint,
                classification=classification,
                admission_eligible=eligible,
                triage=deterministic_triage(signal),
                signal=signal,
            )
            raw = await post_memory(MEMORY_FINDINGS_PATH, write.model_dump(mode="json"))
            items.append(FindingUpsertResult.model_validate(raw))
        return FindingIngestResult(items=items)
    except (httpx.HTTPError, TypeError, ValueError) as error:
        raise _memory_http_error(error, "finding occurrence conflict") from error


@app.get(TASK_QUEUE_PATH, response_model=MaintenanceQueue)
async def read_maintenance_queue(app_id: str, repo_id: int) -> MaintenanceQueue:
    try:
        raw = await get_memory(TASK_QUEUE_PATH, {"app_id": app_id, "repo_id": repo_id})
        return MaintenanceQueue.model_validate(raw)
    except (httpx.HTTPError, TypeError, ValueError) as error:
        raise _memory_http_error(error, "finding occurrence conflict") from error


@app.post(TASK_RESOLVE_PATH, response_model=TaskResolveResult)
async def resolve_maintenance_task(request: TaskActionRequest) -> TaskResolveResult:
    try:
        raw = await post_memory(TASK_RESOLVE_PATH, request.model_dump(mode="json"))
        return TaskResolveResult.model_validate(raw)
    except (httpx.HTTPError, TypeError, ValueError) as error:
        raise _memory_http_error(error, "task resolve conflict") from error


@app.post(TASK_LAUNCH_PATH, response_model=TaskLaunchResult, status_code=201)
async def launch_maintenance_task(request: TaskActionRequest) -> TaskLaunchResult:
    try:
        raw = await post_memory(TASK_LAUNCH_PATH, request.model_dump(mode="json"))
        return TaskLaunchResult.model_validate(raw)
    except (httpx.HTTPError, TypeError, ValueError) as error:
        raise _memory_http_error(error, "task launch conflict") from error
