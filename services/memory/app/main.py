import base64
import subprocess
from collections.abc import Callable
from threading import Lock
from typing import Any, TypeVar

from agentteam_common import Settings, strip_root_path
from agentteam_contracts import (
    AdmissionRequest,
    AppScope,
    CloseByIssueRequest,
    CloseByIssueResponse,
    CommitRound,
    EventRecord,
    EventWrite,
    FactQuery,
    FactQueryResponse,
    FactView,
    FindingOccurrenceWrite,
    FindingUpsertResult,
    MaintenanceQueue,
    ObservationBatch,
    ObservationReceipt,
    ProposalRecord,
    ProposalWrite,
    RepoPush,
    RepoPushResponse,
    RoundRecord,
    RoundWrite,
    RunRecord,
    RuntimeLessonClose,
    RuntimeLessonClosureRecord,
    RuntimeLessonQuery,
    RuntimeLessonQueryResult,
    RuntimeLessonRecord,
    RuntimeLessonWrite,
    RunWrite,
    ScopedArtifactWrite,
    ScopedProposalWrite,
    ScopedQuery,
    ScopedQueryResponse,
    ScopedRecordWrite,
    StoredObservationBatch,
    SymbolsResolve,
    SymbolsResolveResponse,
    TaskActionRequest,
    TaskLaunchResult,
    TaskResolveResult,
)
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .dag import UnknownCommit
from .fact_query import FactExpiryConfig, filter_valid
from .git_repo import GitRepo
from .namespace import (
    NamespaceConflict,
    NamespaceError,
    NamespaceMiss,
    NamespaceStore,
    NamespaceUnreadable,
    decode_artifact,
)
from .repo import Repo
from .scip_indexer import IndexNotCached
from .store import IdempotencyConflict, MemoryStore, RoundConflict

app = FastAPI(title="Agent Team Memory")
store = MemoryStore()
namespace_store: NamespaceStore | None = None
repo_push_lock = Lock()

OBSERVATIONS_PATH = "/v1/apps/observations"
OBSERVATION_PATH = "/v1/apps/observations/{observation_id}"
FINDINGS_PATH = "/v1/apps/findings"
TASK_QUEUE_PATH = "/v1/apps/tasks/queue"
TASK_RESOLVE_PATH = "/v1/apps/tasks/resolve"
TASK_LAUNCH_PATH = "/v1/apps/tasks/launch"
LESSONS_PATH = "/v1/apps/lessons"
LESSON_QUERY_PATH = "/v1/apps/lessons/query"
LESSON_CLOSE_PATH = "/v1/apps/lessons/close"
_FINDING_ROUTE_PREFIXES = (
    FINDINGS_PATH,
    "/v1/apps/tasks",
)


@app.exception_handler(RequestValidationError)
async def handle_request_validation_error(
    request: Request, error: RequestValidationError
):
    route_path = strip_root_path(request.url.path, request.scope.get("root_path", ""))
    if route_path == OBSERVATIONS_PATH or route_path.startswith(
        OBSERVATIONS_PATH + "/"
    ):
        # Observation validation errors can embed discriminator values and
        # unknown field names in loc/msg. Never echo either for these routes.
        return JSONResponse(
            status_code=422, content={"detail": "invalid observation request"}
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


def _event(row: dict[str, Any]) -> EventRecord:
    return EventRecord(
        id=row["_id"],
        source=row["source"],
        kind=row["kind"],
        taint=row["taint"],
        taint_label=row["taint_label"],
        payload=row["payload"],
    )


def _round(row: dict[str, Any]) -> RoundRecord:
    return RoundRecord(
        id=row["_id"],
        seq=row["seq"],
        status=row["status"],
        base_commit=row.get("base_commit"),
        read_basis=row["read_basis"],
        committed_proposals=list(row.get("committed_proposals") or []),
    )


def _run(row: dict[str, Any]) -> RunRecord:
    return RunRecord(
        id=row["_id"],
        agent_id=row["agent_id"],
        role=row["role"],
        round_id=row["round_id"],
        workflow_id=row["workflow_id"],
        step=row["step"],
        model=row.get("model"),
        base_commit=row.get("base_commit"),
        tokens_in=row["tokens_in"],
        tokens_out=row["tokens_out"],
        cost_usd=row["cost_usd"],
        outcome=row["outcome"],
        event_ids=list(row.get("event_ids") or []),
        fact_ids_injected=list(row.get("fact_ids_injected") or []),
        fact_ids_cited=list(row.get("fact_ids_cited") or []),
        started_at=row["started_at"],
        ended_at=row.get("ended_at"),
    )


def _proposal(row: dict[str, Any]) -> ProposalRecord:
    return ProposalRecord(
        id=row["_id"],
        round_id=row["round_id"],
        agent_id=row["agent_id"],
        run_id=row["run_id"],
        op=row["op"],
        status=row["status"],
        reason=row.get("reason"),
        evidence_event_ids=list(row.get("evidence_event_ids") or []),
        payload=row["payload"],
    )


@app.get("/healthz")
def health() -> dict[str, str]:
    try:
        store.ping()
    except Exception as error:
        raise HTTPException(status_code=503, detail="XTDB is unavailable") from error
    return {"status": "ok"}


@app.post("/v1/repo/push", response_model=RepoPushResponse)
def repo_push(request: RepoPush):
    if not store.settings.scip_repo_path or store.scip_indexer is None:
        raise HTTPException(status_code=503, detail="scip_not_configured")
    with repo_push_lock:
        git = GitRepo(store.settings.scip_repo_path)
        required = [sha for sha in (request.before, request.after) if sha]
        if any(not git.has_commit(sha) for sha in required):
            try:
                git.fetch()
            except (subprocess.SubprocessError, OSError) as error:
                raise HTTPException(status_code=503, detail="fetch_failed") from error
            for sha in required:
                if not git.has_commit(sha):
                    return JSONResponse(
                        status_code=409, content={"detail": "unknown_sha", "sha": sha}
                    )
        if request.before and not git.is_ancestor(request.before, request.after):
            return JSONResponse(
                status_code=409,
                content={
                    "detail": "non_fast_forward",
                    "before": request.before,
                    "after": request.after,
                },
            )
        recorded = {commit.sha for commit in store.get_commits()}
        # A fresh memory store must include the boundary's ancestry as well.
        before = request.before if request.before in recorded else None
        shas = git.rev_list(request.after, before=before)
        old_closures = {
            (row["fact_id"], row["closing_commit"]) for row in store.all_fact_closures()
        }
        processor = Repo(store, git, store.scip_indexer)
        # Repo skips recorded commits' indexing, but retries their idempotent
        # closures so a crash after record_commit cannot lose invalidations.
        try:
            processor.on_push(shas, request.branch)
        except IndexNotCached as error:
            # SCIP_INDEX_MODE=cache_only and nobody has pre-indexed this commit yet.
            # Commits recorded before it stay recorded, so a retry resumes here.
            return JSONResponse(
                status_code=503,
                content={"detail": "index_not_ready", "sha": error.sha},
            )
        if not shas:
            processor.advance_main(request.after)
        closed = sorted(
            {
                row["fact_id"]
                for row in store.all_fact_closures()
                if (row["fact_id"], row["closing_commit"]) not in old_closures
            }
        )
        return RepoPushResponse(
            processed=[sha for sha in shas if sha not in recorded],
            already_recorded=[sha for sha in shas if sha in recorded],
            closed_fact_ids=closed,
            main_head=request.after,
        )


@app.post("/v1/events", response_model=EventRecord)
def write_event(request: EventWrite) -> EventRecord:
    try:
        return _event(store.create_event(request))
    except IdempotencyConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/v1/events/{event_id}", response_model=EventRecord)
def read_event(event_id: str) -> EventRecord:
    row = store.get_event(event_id)
    if row is None:
        raise HTTPException(status_code=404, detail="event not found")
    return _event(row)


@app.post("/v1/rounds", response_model=RoundRecord)
def write_round(request: RoundWrite) -> RoundRecord:
    try:
        return _round(store.create_round(request))
    except IdempotencyConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/v1/rounds/{round_id}", response_model=RoundRecord)
def read_round(round_id: str) -> RoundRecord:
    row = store.get_round(round_id)
    if row is None:
        raise HTTPException(status_code=404, detail="round not found")
    return _round(row)


@app.get("/v1/runs/{run_id}", response_model=RunRecord)
def read_run(run_id: str) -> RunRecord:
    row = store.get_run(run_id)
    if row is None:
        raise HTTPException(status_code=404, detail="run not found")
    return _run(row)


@app.post("/v1/runs", status_code=201)
def write_run(request: RunWrite) -> dict[str, str]:
    try:
        row = store.create_run(request)
    except (IdempotencyConflict, RoundConflict) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"id": row["_id"]}


@app.post("/v1/rounds/{round_id}/proposals", response_model=ProposalRecord)
def write_proposal(round_id: str, request: ProposalWrite) -> ProposalRecord:
    if round_id != request.round_id:
        raise HTTPException(status_code=422, detail="round_id does not match the path")
    try:
        return _proposal(store.create_proposal(request))
    except (IdempotencyConflict, RoundConflict) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/v1/proposals/{proposal_id}", response_model=ProposalRecord)
def read_proposal(proposal_id: str) -> ProposalRecord:
    row = store.get_proposal(proposal_id)
    if row is None:
        raise HTTPException(status_code=404, detail="proposal not found")
    return _proposal(row)


@app.post("/v1/rounds/{round_id}/commit", response_model=RoundRecord)
def commit_round(round_id: str, request: CommitRound) -> RoundRecord:
    try:
        return _round(store.commit_round(round_id))
    except RoundConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.post("/v1/facts/query", response_model=FactQueryResponse)
def query_facts(request: FactQuery) -> FactQueryResponse:
    try:
        dag = store.get_dag()
    except Exception as error:
        raise HTTPException(status_code=503, detail="commit DAG unavailable") from error

    if request.base_commit not in dag.commits:
        raise HTTPException(status_code=404, detail="unknown base_commit")

    try:
        raw_facts = store.facts_for_symbols(request.symbols, full=True)
        for issue_ref in request.issue_refs:
            raw_facts.extend(
                fact
                for fact in store.facts_for_issue(issue_ref)
                if fact.get("kind") == "user_report"
            )
        raw_facts = list({fact["_id"]: fact for fact in raw_facts}.values())
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    fact_ids = [f["_id"] for f in raw_facts if "_id" in f or "id" in f]
    closures_rows = store.closures_for_facts(fact_ids)
    closures: dict[str, set[str]] = {fid: set() for fid in fact_ids}
    for row in closures_rows:
        closures[row["fact_id"]].add(row["closing_commit"])

    cfg = FactExpiryConfig(
        user_report_ttl_commits=store.settings.fact_user_report_ttl_commits,
        user_report_half_life_days=store.settings.fact_user_report_half_life_days,
        min_effective_confidence=store.settings.fact_min_effective_confidence,
        user_report_initial_confidence=store.settings.fact_user_report_initial_confidence,
    )
    base_time = dag.commits[request.base_commit].committed_at
    try:
        valid_facts, dropped = filter_valid(
            raw_facts,
            closures,
            dag,
            request.base_commit,
            ancestry_filter=request.ancestry_filter,
            cfg=cfg,
            base_time=base_time,
        )
    except (UnknownCommit, KeyError) as error:
        raise HTTPException(status_code=404, detail="unknown base_commit") from error

    if request.limit is not None and request.limit > 0:
        valid_facts = valid_facts[: request.limit]

    fact_views = [
        FactView(
            id=f.get("_id") or f.get("id"),
            claim=f.get("claim") or "",
            kind=f.get("kind") or "",
            area=f.get("area") or "",
            anchors=f.get("anchors") or [],
            valid_from_commit=f["valid_from_commit"],
            closing_commits=sorted(
                closures.get(f.get("_id") or f.get("id"))
                or f.get("closing_commits")
                or []
            ),
            confidence=float(
                f.get("confidence") if f.get("confidence") is not None else 1.0
            ),
            decay_half_life_days=float(
                f.get("decay_half_life_days")
                if f.get("decay_half_life_days") is not None
                else 90.0
            ),
            last_confirmed_at=f.get("last_confirmed_at"),
            taint=int(f.get("taint", 0)),
            evidence_test=f.get("evidence_test"),
            source_issue=f.get("source_issue"),
            supersedes=f.get("supersedes"),
        )
        for f in valid_facts
    ]

    return FactQueryResponse(
        base_commit=request.base_commit,
        facts=fact_views,
        dropped=dropped,
    )


@app.post("/v1/symbols/resolve", response_model=SymbolsResolveResponse)
def resolve_symbols(request: SymbolsResolve) -> SymbolsResolveResponse:
    if store.scip_indexer is None:
        raise HTTPException(status_code=503, detail="scip_not_configured")
    with repo_push_lock:
        try:
            index = store.scip_indexer.load(request.base_commit)
        except (subprocess.SubprocessError, FileNotFoundError) as error:
            raise HTTPException(status_code=503, detail="index_unavailable") from error
        symbols = {symbol for name in request.names if (symbol := index.resolve(name))}
        for location in request.locations:
            symbol = index.innermost(location.file, location.line - 1, location.line)
            if symbol:
                symbols.add(symbol)
    return SymbolsResolveResponse(symbols=sorted(symbols))


@app.post("/v1/facts/close-by-issue", response_model=CloseByIssueResponse)
def close_by_issue(request: CloseByIssueRequest) -> CloseByIssueResponse:
    try:
        closed_fact_ids = store.close_facts_by_issue(
            issue_ref=request.issue_ref,
            closing_commit=request.closing_commit,
            reason=request.reason,
        )
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    return CloseByIssueResponse(closed_fact_ids=closed_fact_ids)


def _catalog() -> NamespaceStore:
    global namespace_store
    if namespace_store is not None:
        return namespace_store
    configured = (
        store.settings.app_namespace_dir or Settings.from_env().app_namespace_dir
    )
    if not configured:
        raise HTTPException(
            status_code=503, detail="app namespace store is not configured"
        )
    namespace_store = NamespaceStore(configured)
    return namespace_store


def _scope(app_id: str, repo_id: int) -> AppScope:
    try:
        return AppScope(app_id=app_id, repo_id=repo_id)
    except ValidationError as error:
        raise HTTPException(status_code=422, detail="invalid app scope") from error


def _namespace_error(error: NamespaceError) -> HTTPException:
    if isinstance(error, NamespaceMiss):
        return HTTPException(status_code=404, detail=str(error))
    if isinstance(error, NamespaceConflict):
        return HTTPException(status_code=409, detail=str(error))
    if isinstance(error, NamespaceUnreadable):
        return HTTPException(status_code=500, detail=str(error))
    return HTTPException(status_code=422, detail=str(error))


_ResultT = TypeVar("_ResultT")


def _run_scoped(action: Callable[[], _ResultT]) -> _ResultT:
    try:
        return action()
    except NamespaceError as error:
        raise _namespace_error(error) from error


@app.post("/v1/apps/records", status_code=201)
def write_scoped_record(request: ScopedRecordWrite) -> dict[str, str]:
    return _run_scoped(
        lambda: {
            "id": _catalog().write_record(
                request.scope,
                request.idempotency_key,
                request.claim,
                request.commit,
            )
        }
    )


@app.post("/v1/apps/records/query", response_model=ScopedQueryResponse)
def query_scoped_records(request: ScopedQuery) -> ScopedQueryResponse:
    return _run_scoped(
        lambda: ScopedQueryResponse(
            records=_catalog().query(request.scope, request.claim, request.commit)
        )
    )


@app.post("/v1/apps/proposals", status_code=201)
def write_scoped_proposal(request: ScopedProposalWrite) -> dict[str, str]:
    return _run_scoped(
        lambda: {
            "id": _catalog().write_proposal(
                request.scope,
                request.idempotency_key,
                request.op,
                request.claim,
                request.commit,
            )
        }
    )


@app.post("/v1/apps/admission")
def admit_scoped_execution(request: AdmissionRequest) -> dict[str, bool]:
    def admit() -> dict[str, bool]:
        _catalog()
        return {"admitted": True}

    return _run_scoped(admit)


@app.post("/v1/apps/artifacts", status_code=201)
def write_scoped_artifact(request: ScopedArtifactWrite) -> dict[str, str]:
    def write() -> dict[str, str]:
        catalog = _catalog()
        content = decode_artifact(request.content_base64)
        return {"digest": catalog.write_artifact(request.scope, content)}

    return _run_scoped(write)


@app.get("/v1/apps/artifacts/{digest}")
def read_scoped_artifact(digest: str, app_id: str, repo_id: int) -> dict[str, str]:
    def read() -> dict[str, str]:
        content = _catalog().read_artifact(_scope(app_id, repo_id), digest)
        return {
            "digest": digest,
            "content_base64": base64.b64encode(content).decode(),
        }

    return _run_scoped(read)


@app.post(OBSERVATIONS_PATH, status_code=201, response_model=ObservationReceipt)
def write_scoped_observation(request: ObservationBatch) -> ObservationReceipt:
    return _run_scoped(
        lambda: ObservationReceipt(id=_catalog().write_observation(request))
    )


@app.get(OBSERVATION_PATH, response_model=StoredObservationBatch)
def read_scoped_observation(
    observation_id: str, app_id: str, repo_id: int
) -> StoredObservationBatch:
    def read() -> StoredObservationBatch:
        return _catalog().read_observation(_scope(app_id, repo_id), observation_id)

    return _run_scoped(read)


@app.post(FINDINGS_PATH, status_code=201, response_model=FindingUpsertResult)
def upsert_scoped_finding(request: FindingOccurrenceWrite) -> FindingUpsertResult:
    return _run_scoped(lambda: _catalog().upsert_finding(request))


@app.get(TASK_QUEUE_PATH, response_model=MaintenanceQueue)
def read_maintenance_queue(app_id: str, repo_id: int) -> MaintenanceQueue:
    return _run_scoped(
        lambda: _catalog().list_maintenance_queue(_scope(app_id, repo_id))
    )


@app.post(TASK_RESOLVE_PATH, response_model=TaskResolveResult)
def resolve_scoped_task(request: TaskActionRequest) -> TaskResolveResult:
    return _run_scoped(
        lambda: _catalog().resolve_task(request.scope, request.task_id)
    )


@app.post(TASK_LAUNCH_PATH, status_code=201, response_model=TaskLaunchResult)
def launch_scoped_task(request: TaskActionRequest) -> TaskLaunchResult:
    return _run_scoped(
        lambda: _catalog().launch_task(request.scope, request.task_id)
    )


@app.post(LESSONS_PATH, status_code=201, response_model=RuntimeLessonRecord)
def write_scoped_lesson(request: RuntimeLessonWrite) -> RuntimeLessonRecord:
    return _run_scoped(lambda: _catalog().write_lesson(request))


@app.post(LESSON_QUERY_PATH, response_model=RuntimeLessonQueryResult)
def query_scoped_lessons(request: RuntimeLessonQuery) -> RuntimeLessonQueryResult:
    ancestors: list[str] = []
    try:
        dag = store.get_dag()
        if request.commit in dag.commits:
            ancestors = sorted(dag.ancestors(request.commit))
    except Exception as error:
        raise HTTPException(status_code=503, detail="commit DAG unavailable") from error
    trusted = request.model_copy(update={"ancestors": ancestors})
    return _run_scoped(lambda: _catalog().query_lessons(trusted))


@app.post(LESSON_CLOSE_PATH, status_code=201, response_model=RuntimeLessonClosureRecord)
def close_scoped_lesson(request: RuntimeLessonClose) -> RuntimeLessonClosureRecord:
    return _run_scoped(lambda: _catalog().close_lesson(request))
