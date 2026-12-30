import asyncio
import hmac
import logging
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path as FilePath
from typing import Any

import httpx
from agentteam_contracts import (
    AppCheckAllowance,
    AppCheckRequest,
    AppCheckState,
    AppMap,
    AppSetup,
    CommitStatusRequest,
    EvidenceCommentRequest,
    GithubActivity,
    GithubWriteOutcome,
    OpenPrRequest,
    RepoHeadResponse,
)
from fastapi import FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from .activity import ACTIVITY_MAX_ITEMS, ActivityReader
from .auth import GithubAppTokenSource, StaticTokenSource, TokenSource
from .check_story import fetch_story, read_events, read_picture
from .clerk_auth import ClerkAuthError, ClerkJwtVerifier, ClerkVerifier
from .client import GithubClient, GithubFailure
from .connections import (
    WAITING,
    MonthUsedUp,
    RepoConnection,
    RepoConnectionError,
    app_check_allowance,
    connect_repo,
    disconnect_repo,
    get_connection,
    latest_app_check,
    owns_app_check,
    release_app_check,
    reserve_app_check,
)
from .durable import DurableCopy, DurableError
from .github_checks import (
    MAX_BODY_BYTES,
    RUNNER_PREFIX,
    add_check,
    dispatch,
    is_set_up,
    read_check,
    runner_router,
    setup_needed,
    setup_state,
)
from .install_verify import (
    InstallVerificationError,
    VerifiedRepoInstallation,
    list_verified_repo_installations,
    verified_repo_from_item,
    verify_installation_and_list_repositories,
    verify_repo_for_installation,
)
from .journeys import read_map
from .memory_client import MemoryClient
from .poller import Poller
from .pr_service import (
    fetch_repo_head,
    open_draft_pull_request,
    set_commit_status,
    upsert_pr_evidence_comment,
)
from .repo_access import ConnectedRepos, RepoAccess, RepoNotConnected
from .schemas import Clock, CycleSummary, IssueView, Sleep
from .settings import APP_CHECKS_PER_DAY, GithubSettings, SettingsError
from .store import IssueState, Store, WriteConflictError
from .workflow_client import WorkflowClient, WorkflowUnavailable


def utc_now() -> datetime:
    return datetime.now(UTC)


class ConnectRepoRequest(BaseModel):
    installation_id: int | None = None
    code: str
    repo_id: int | None = None
    repo_full_name: str | None = None


logger = logging.getLogger(__name__)

NO_REPO_ACCESS = "octo can't open that repository any more"
CONNECTIONS_NOT_CONFIGURED = "connections are not configured"


@dataclass
class Runtime:
    settings: GithubSettings
    store: Store
    poller: Poller
    github: GithubClient
    workflow: WorkflowClient
    github_http: httpx.AsyncClient
    workflow_http: httpx.AsyncClient
    activity: ActivityReader
    repos: ConnectedRepos


async def close_runtime(runtime: Runtime) -> None:
    await runtime.github_http.aclose()
    if runtime.workflow_http is not runtime.github_http:
        await runtime.workflow_http.aclose()
    # Waits for the last rows to be saved, so it must not block the event loop.
    await asyncio.to_thread(runtime.store.close)


def _adopt_repo_files(store: Store, folder: FilePath) -> None:
    for path in sorted(folder.glob("*.sqlite")):
        if path.stem.isdecimal():
            store.adopt_repo_file(path, int(path.stem))
            path.rename(path.with_suffix(".sqlite.adopted"))


def build_runtime(
    settings: GithubSettings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Clock = utc_now,
    sleep: Sleep = asyncio.sleep,
) -> Runtime:
    store = Store(
        settings.sqlite_path,
        durable=DurableCopy(settings.database_url) if settings.database_url else None,
    )
    _adopt_repo_files(store, FilePath(settings.sqlite_path).parent / "repos")
    github_http = httpx.AsyncClient(transport=transport)
    workflow_http = httpx.AsyncClient(transport=transport)
    token_source: TokenSource
    if settings.auth_mode == "app":
        token_source = GithubAppTokenSource(
            app_id=settings.app_id,
            private_key_pem=settings.load_private_key_pem(),
            repo=settings.repo,
            clock=clock,
            installation_id=settings.app_installation_id,
        )
    else:
        token_source = StaticTokenSource(settings.token)
    github = GithubClient(
        token=settings.token,
        repo=settings.repo,
        http=github_http,
        clock=clock,
        sleep=sleep,
        token_source=token_source,
    )
    workflow = WorkflowClient(
        base_url=settings.workflow_url,
        http=workflow_http,
        version=settings.workflow_version,
        internal_token=settings.internal_token,
    )
    poller = Poller(
        settings=settings,
        github=github,
        workflow=workflow,
        store=store,
        clock=clock,
        sleep=sleep,
        holder=uuid.uuid4().hex,
        memory=MemoryClient(base_url=settings.memory_url, http=workflow_http),
    )
    return Runtime(
        settings=settings,
        store=store,
        poller=poller,
        github=github,
        workflow=workflow,
        github_http=github_http,
        workflow_http=workflow_http,
        activity=ActivityReader(store=store, github=github, repo=settings.repo),
        repos=ConnectedRepos(
            settings=settings,
            store=store,
            main=github,
            http=github_http,
            clock=clock,
            sleep=sleep,
        ),
    )


def create_app(
    runtime: Runtime | None = None,
    *,
    clerk_verifier: ClerkVerifier | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if runtime is not None:
            yield
            return

        try:
            settings = GithubSettings.from_env()
            settings.validate_for_start()
        except SettingsError as error:
            print(str(error), file=sys.stderr)
            raise SystemExit(2) from error

        active_runtime = build_runtime(settings)
        prepared = False
        try:
            try:
                await active_runtime.poller.prepare()
            except GithubFailure as error:
                # Losing one repo, or GitHub for a moment, must not take octo away from
                # everybody else. The poll loop tries again.
                logger.error("poller_not_ready reason=%s", error)
            prepared = True
        finally:
            if not prepared:
                await close_runtime(active_runtime)

        app.state.runtime = active_runtime
        stop = asyncio.Event()
        task = asyncio.create_task(active_runtime.poller.run_forever(stop))
        try:
            yield
        finally:
            stop.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await close_runtime(active_runtime)

    app = FastAPI(title="Agent Team GitHub", lifespan=lifespan)
    app.state.runtime = runtime
    app.state.clerk_verifier = clerk_verifier

    @app.middleware("http")
    async def require_edge_token(request: Request, call_next):
        # Railway gives this service a public address. Only Vercel's route and the
        # other octo services know a secret, so a direct caller gets the same refusal
        # whatever the route is. In polling mode the runtime only exists once the app
        # has started, so the settings are read per request.
        active = app.state.runtime
        if request.url.path.startswith(RUNNER_PREFIX):
            # A check on GitHub's machines. The route checks its identity token, but
            # the body is read before that, so its size is limited here.
            length = request.headers.get("content-length", "0")
            if "transfer-encoding" in request.headers or not length.isdecimal() or int(length) > MAX_BODY_BYTES:
                return JSONResponse(status_code=413, content={"detail": "request is too large"})
            return await call_next(request)
        if active is None or not active.settings.edge_token:
            return await call_next(request)
        if (
            request.url.path == "/healthz"
            or _has_secret(request, "x-edge-token", active.settings.edge_token)
            or _has_secret(request, "x-octo-internal", active.settings.internal_token)
        ):
            return await call_next(request)
        return JSONResponse(status_code=401, content={"detail": "edge token required"})

    @app.exception_handler(DurableError)
    async def not_saved(request: Request, error: DurableError) -> JSONResponse:
        return JSONResponse(
            status_code=503, content={"detail": "octo could not save that; try again"}
        )

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/status")
    def status(request: Request) -> dict[str, object]:
        active = _runtime(request)
        now = active.poller.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise HTTPException(
                status_code=500, detail="poller clock is not timezone-aware"
            )
        day_start = now.astimezone(UTC).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return {
            "repo": active.store.get_meta("repo_full_name") or active.settings.repo,
            "self_login": active.store.get_meta("self_login"),
            "auth_state": active.poller.auth_state,
            "last_cycle": active.poller.last_cycle,
            "starts_today": active.store.count_admitted_since(day_start),
        }

    @app.get("/v1/issues", response_model=list[IssueView])
    def issues(request: Request, state: IssueState | None = None) -> list[IssueView]:
        active = _runtime(request)
        return [
            IssueView(
                issue_key=row.issue_key,
                number=row.number,
                state=row.state,
                reason=row.reason,
                start_attempts=row.start_attempts,
                result_status=row.result_status,
            )
            for row in active.store.list_issues(state=state)
        ]

    @app.get("/v1/activity", response_model=GithubActivity)
    async def activity(
        request: Request,
        limit: int = Query(default=20, ge=1, le=ACTIVITY_MAX_ITEMS),
    ) -> GithubActivity:
        """Processed issues and their PRs, newest first (read-only; feeds the gateway)."""
        return await _runtime(request).activity.read(limit)

    @app.post("/v1/poll/once", response_model=CycleSummary)
    async def poll_once(request: Request) -> CycleSummary:
        summary = await _runtime(request).poller.run_cycle()
        if summary.aborted_reason == "cycle_in_progress":
            raise HTTPException(status_code=409, detail="cycle_in_progress")
        return summary

    @app.get("/v1/repo/head", response_model=RepoHeadResponse)
    async def repo_head(request: Request) -> RepoHeadResponse:
        active = _runtime(request)
        try:
            return await fetch_repo_head(active.github)
        except GithubFailure as error:
            raise HTTPException(
                status_code=502,
                detail=error.outcome.reason or error.outcome.outcome,
            ) from error

    @app.post("/v1/prs", response_model=GithubWriteOutcome)
    async def open_pr(request: Request, body: OpenPrRequest) -> GithubWriteOutcome:
        active = _runtime(request)
        try:
            return await open_draft_pull_request(
                settings=active.settings,
                github=active.github,
                store=active.store,
                clock=active.poller.clock,
                request=body,
            )
        except WriteConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.get("/v1/prs/{pr_number}")
    def read_pr(pr_number: int, request: Request) -> dict[str, object]:
        row = _runtime(request).store.get_pull_request(pr_number)
        if row is None:
            raise HTTPException(status_code=404, detail="pull request not found")
        return {
            "pr_number": row.pr_number,
            "issue_key": row.issue_key,
            "attempt": row.attempt,
            "head_sha": row.head_sha,
            "state": row.state,
            "decision": row.decision,
        }

    @app.put("/v1/prs/{pr_number}/evidence", response_model=GithubWriteOutcome)
    async def upsert_evidence(
        pr_number: int,
        request: Request,
        body: EvidenceCommentRequest,
    ) -> GithubWriteOutcome:
        active = _runtime(request)
        try:
            return await upsert_pr_evidence_comment(
                github=active.github,
                store=active.store,
                clock=active.poller.clock,
                pr_number=pr_number,
                request=body,
            )
        except WriteConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/v1/commits/{sha}/status", response_model=GithubWriteOutcome)
    async def commit_status(
        sha: str,
        request: Request,
        body: CommitStatusRequest,
    ) -> GithubWriteOutcome:
        active = _runtime(request)
        try:
            return await set_commit_status(
                github=active.github,
                store=active.store,
                clock=active.poller.clock,
                sha=sha,
                request=body,
            )
        except WriteConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/v1/connections")
    async def connect(request: Request, body: ConnectRepoRequest) -> Any:
        active = _runtime(request)
        clerk_user_id = await _clerk_user_id(request, active)
        if body.installation_id is None and (
            body.repo_id is not None or body.repo_full_name is not None
        ):
            raise HTTPException(
                status_code=422,
                detail="send installation_id with the repo fields",
            )
        if (body.repo_id is None) != (body.repo_full_name is None):
            raise HTTPException(
                status_code=422,
                detail="send both repo_id and repo_full_name, or neither",
            )
        try:
            if body.installation_id is None:
                pairs = await list_verified_repo_installations(
                    active.github_http,
                    active.settings,
                    body.code,
                )
                if not pairs:
                    raise HTTPException(
                        status_code=422,
                        detail="install octo on one repository",
                    )
                if len(pairs) > 1:
                    return _choose_one(
                        "choose exactly one repository for octo, then try again", pairs
                    )
                verified = pairs[0]
            elif body.repo_id is not None and body.repo_full_name is not None:
                verified = await verify_repo_for_installation(
                    active.github_http,
                    active.settings,
                    body.code,
                    body.installation_id,
                    body.repo_id,
                    body.repo_full_name,
                )
            else:
                listed = await verify_installation_and_list_repositories(
                    active.github_http,
                    active.settings,
                    body.code,
                    body.installation_id,
                )
                if not listed.repositories:
                    raise HTTPException(
                        status_code=422,
                        detail="install octo on one repository",
                    )
                if len(listed.repositories) > 1:
                    return _choose_one(
                        "choose exactly one repository on GitHub's install page",
                        [
                            verified_repo_from_item(listed.installation, item)
                            for item in listed.repositories
                        ],
                    )
                verified = verified_repo_from_item(
                    listed.installation,
                    listed.repositories[0],
                )
            record = connect_repo(
                active.store,
                clerk_user_id,
                verified.installation_id,
                verified.repo_id,
                verified.repo_full_name,
                active.poller.clock(),
            )
            await active.store.flush()
        except InstallVerificationError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except RepoConnectionError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except SettingsError as error:
            raise HTTPException(
                status_code=503, detail=CONNECTIONS_NOT_CONFIGURED
            ) from error
        return _connection_payload(record)

    @app.get("/v1/connections/me")
    async def read_connection(request: Request) -> dict[str, object]:
        active = _runtime(request)
        clerk_user_id = await _clerk_user_id(request, active)
        record = get_connection(active.store, clerk_user_id)
        if record is None:
            raise HTTPException(status_code=404, detail="connection not found")
        return _connection_payload(record)

    @app.delete("/v1/connections/me", status_code=204)
    async def delete_connection(request: Request) -> Response:
        active = _runtime(request)
        clerk_user_id = await _clerk_user_id(request, active)
        if not disconnect_repo(active.store, clerk_user_id):
            raise HTTPException(status_code=404, detail="connection not found")
        await active.store.flush()
        return Response(status_code=204)

    # The next four serve the workflow service. They reach private source code,
    # so they need the shared token and stay off without one.

    @app.get("/v1/repos/{owner}/{name}/head", response_model=RepoHeadResponse)
    async def connected_repo_head(
        owner: str, name: str, request: Request
    ) -> RepoHeadResponse:
        access = await _repo_access(request, owner, name)
        try:
            return await fetch_repo_head(access.github)
        except GithubFailure as error:
            raise _github_error(error) from error

    @app.get("/v1/repos/{owner}/{name}/archive/{sha}")
    async def connected_repo_archive(
        owner: str,
        name: str,
        request: Request,
        sha: str = Path(pattern=r"^[0-9a-f]{40}$"),
    ) -> StreamingResponse:
        access = await _repo_access(request, owner, name)
        chunks = access.github.download_archive(sha)
        try:
            first = await anext(chunks, b"")
        except GithubFailure as error:
            raise _github_error(error) from error

        async def body() -> AsyncIterator[bytes]:
            yield first
            async for chunk in chunks:
                yield chunk

        return StreamingResponse(body(), media_type="application/gzip")

    @app.post("/v1/repos/{owner}/{name}/prs", response_model=GithubWriteOutcome)
    async def connected_repo_pr(
        owner: str, name: str, request: Request, body: OpenPrRequest
    ) -> GithubWriteOutcome:
        access = await _repo_access(request, owner, name)
        try:
            return await open_draft_pull_request(
                settings=access.settings,
                github=access.github,
                store=access.store,
                clock=_runtime(request).poller.clock,
                request=body,
            )
        except WriteConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.get("/v1/repos/{owner}/{name}/offers/{finding_id}")
    async def connected_repo_offer(
        owner: str,
        name: str,
        request: Request,
        finding_id: str = Path(pattern=r"^[0-9a-f]{16}$"),
    ) -> dict[str, int | str | None]:
        """The PR octo already opened for this finding, if its owner has not merged it."""
        access = await _repo_access(request, owner, name)
        try:
            pr = await access.github.find_offer(head_branch=f"agent/octo-{finding_id}")
        except GithubFailure as error:
            raise _github_error(error) from error
        return {
            "pr_number": pr.number if pr else None,
            "pr_url": pr.html_url if pr else None,
        }

    @app.get("/v1/connections/me/map", response_model=AppMap)
    async def read_app_map(request: Request) -> AppMap:
        """What people do in the signed-in person's app, and on which commits it worked."""
        active = _runtime(request)
        record = await _own_connection(request, active)
        return read_map(active.store, record.repo_id, record.repo_full_name)

    @app.get("/v1/connections/me/setup", response_model=AppSetup)
    async def read_app_setup(request: Request) -> AppSetup:
        """Whether the repo's workflow file lets octo work, and how many checks are left."""
        active = _runtime(request)
        record = await _own_connection(request, active)
        if active.settings.app_checks_run_on != "github":
            # Checks that run on the server need no file in the repo.
            return AppSetup(state="ready", path="", content="", url="", allowance=_allowance(active, record))
        async with _reaching_repo():
            access = await active.repos.access(record.repo_full_name)
            setup = await setup_state(access, active.settings.app_check_workflow)
        return setup.model_copy(update={"allowance": _allowance(active, record)})

    @app.get("/v1/connections/me/check", response_model=AppCheckState | None)
    async def read_app_check(
        request: Request,
        after: int = Query(default=0, ge=0),
        run_id: str | None = Query(default=None, max_length=40),
    ) -> AppCheckState | None:
        """A check of the signed-in person's app; by default the latest one they asked for.

        `after` leaves out the activity that the page already has. Null before the first.
        """
        active = _runtime(request)
        record = await _own_connection(request, active)
        if run_id is not None and not owns_app_check(active.store, record.repo_id, run_id):
            raise HTTPException(status_code=404, detail="there is no such check")
        state = await _check_state(active, record, run_id)
        if state is None:
            return None
        if state.result is not None:
            await asyncio.to_thread(fetch_story, active.store, state.run_id)
        return state.model_copy(update={"activity": read_events(active.store, state.run_id, after)})

    @app.get("/v1/connections/me/check/pictures/{seq}", response_class=Response)
    async def read_app_check_picture(
        request: Request, seq: int, run_id: str = Query(max_length=40)
    ) -> Response:
        """The app as octo saw it after one step of a check."""
        active = _runtime(request)
        record = await _own_connection(request, active)
        picture = None
        if owns_app_check(active.store, record.repo_id, run_id):
            picture = read_picture(active.store, run_id, seq)
        if picture is None:
            raise HTTPException(status_code=404, detail="there is no such picture")
        return Response(
            picture,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post(
        "/v1/connections/me/check", status_code=202, response_model=AppCheckState
    )
    async def start_app_check(request: Request) -> AppCheckState:
        """Have octo use the signed-in person's app now."""
        active = _runtime(request)
        record = await _own_connection(request, active)
        latest = await _latest_check(active, record)
        if latest is not None and latest.result is None:
            return latest  # one at a time
        on_github = active.settings.app_checks_run_on == "github"
        access: RepoAccess | None = None
        if on_github:
            async with _reaching_repo():
                access = await active.repos.access(record.repo_full_name)
                ready = await is_set_up(access)
                branch = "" if ready else (await access.github.get_repo()).default_branch
            if not ready:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "reason": "setup_needed",
                        **setup_needed(record.repo_full_name, branch, active.settings.app_check_workflow),
                    },
                )
        try:
            run_id = reserve_app_check(
                active.store,
                record.clerk_user_id,
                record.repo_id,
                active.poller.clock(),
                per_day=APP_CHECKS_PER_DAY,
                per_month=active.settings.checks_per_month(record.clerk_user_id),
            )
        except MonthUsedUp as error:
            raise HTTPException(
                status_code=429,
                detail={"reason": "month_used_up", **_allowance(active, record).model_dump(mode="json")},
            ) from error
        if run_id is None:
            raise HTTPException(
                status_code=429,
                detail=f"octo checks an app at most {APP_CHECKS_PER_DAY} times a day",
            )
        check = AppCheckRequest(run_id=run_id, repo=record.repo_full_name)
        try:
            if access is not None:
                add_check(active.store, run_id, active.poller.clock())
            await active.store.flush()
            if access is not None:
                await dispatch(access, run_id)
                return AppCheckState(run_id=run_id, repo=record.repo_full_name, stage=WAITING)
            await active.workflow.start_app_check(check)
        except DurableError:
            release_app_check(active.store, run_id)
            raise
        except GithubFailure as error:
            release_app_check(active.store, run_id)
            if error.outcome.outcome in {"forbidden", "not_found"}:
                raise HTTPException(status_code=403, detail=NO_REPO_ACCESS) from error
            raise _github_error(error) from error
        except WorkflowUnavailable as error:
            release_app_check(active.store, run_id)
            raise HTTPException(
                status_code=503, detail="octo can't check apps right now"
            ) from error
        return AppCheckState(
            run_id=run_id, repo=record.repo_full_name, stage="starting_app"
        )

    app.include_router(runner_router(_runtime))
    return app


def _choose_one(detail: str, repos: list[VerifiedRepoInstallation]) -> JSONResponse:
    """The person can connect several repos. They see only ones they can write to."""
    return JSONResponse(
        status_code=409,
        content={
            "detail": detail,
            "repositories": [
                {
                    "installation_id": repo.installation_id,
                    "repo_id": repo.repo_id,
                    "repo_full_name": repo.repo_full_name,
                }
                for repo in repos
            ],
        },
    )


def _allowance(active: Runtime, record: RepoConnection) -> AppCheckAllowance:
    return app_check_allowance(
        active.store, record.clerk_user_id, record.repo_id, active.poller.clock(),
        per_month=active.settings.checks_per_month(record.clerk_user_id),
    )


async def _own_connection(request: Request, active: Runtime) -> RepoConnection:
    record = get_connection(active.store, await _clerk_user_id(request, active))
    if record is None:
        raise HTTPException(status_code=404, detail="connection not found")
    return record


@asynccontextmanager
async def _reaching_repo() -> AsyncIterator[None]:
    """Says plainly why octo can't open a person's repository."""
    try:
        yield
    except RepoNotConnected as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except GithubFailure as error:
        if error.outcome.outcome not in {"unavailable", "rate_limited"}:
            raise HTTPException(status_code=403, detail=NO_REPO_ACCESS) from error
        raise _github_error(error) from error


async def _latest_check(
    active: Runtime, record: RepoConnection
) -> AppCheckState | None:
    """The latest check a person asked for. One at a time holds for these only."""
    return await _check_state(active, record, None)


async def _check_state(
    active: Runtime, record: RepoConnection, run_id: str | None
) -> AppCheckState | None:
    run_id = run_id or latest_app_check(active.store, record.repo_id)
    if run_id is None:
        return None
    on_github = read_check(active.store, run_id)
    if on_github is not None:
        return on_github.state(record.repo_full_name, active.poller.clock())
    try:
        return await active.workflow.app_check(run_id)
    except WorkflowUnavailable as error:
        raise HTTPException(
            status_code=503, detail="octo can't check apps right now"
        ) from error


def _has_secret(request: Request, header: str, expected: str) -> bool:
    given = request.headers.get(header, "")
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


async def _repo_access(request: Request, owner: str, name: str) -> RepoAccess:
    active = _runtime(request)
    expected = active.settings.internal_token
    if not expected:
        raise HTTPException(status_code=503, detail="OCTO_INTERNAL_TOKEN is not set")
    if not _has_secret(request, "x-octo-internal", expected):
        raise HTTPException(status_code=401, detail="not allowed")
    try:
        return await active.repos.access(f"{owner}/{name}")
    except RepoNotConnected as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except GithubFailure as error:
        raise _github_error(error) from error


def _github_error(error: GithubFailure) -> HTTPException:
    missing = error.outcome.outcome == "not_found"
    return HTTPException(
        status_code=404 if missing else 502,
        detail=error.outcome.reason or error.outcome.outcome,
    )


async def _clerk_user_id(request: Request, active: Runtime) -> str:
    verifier = getattr(request.app.state, "clerk_verifier", None)
    if verifier is None:
        verifier = ClerkJwtVerifier(active.settings, active.github_http)
        request.app.state.clerk_verifier = verifier
    try:
        return await verifier(request.headers.get("authorization"))
    except ClerkAuthError as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    except SettingsError as error:
        raise HTTPException(
            status_code=503, detail=CONNECTIONS_NOT_CONFIGURED
        ) from error


def _connection_payload(record: RepoConnection) -> dict[str, object]:
    return {
        "clerk_user_id": record.clerk_user_id,
        "installation_id": record.installation_id,
        "repo_id": record.repo_id,
        "repo_full_name": record.repo_full_name,
        "created_at": record.created_at,
    }


def _runtime(request: Request) -> Runtime:
    active = getattr(request.app.state, "runtime", None)
    if active is None:
        raise HTTPException(status_code=503, detail="GitHub service is starting")
    return active


app = create_app()
