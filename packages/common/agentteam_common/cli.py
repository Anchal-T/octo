from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import quote

import httpx
from agentteam_contracts import ApprovalRequest, ApprovalResult, OperatorRunStatus
from pydantic import ValidationError

from .detect_repo import DetectError, detect_repository
from .manifest import ManifestError, compile_manifest, manifest_digest
from .manifest_approval import ApprovalError, ApprovalStore
from .recovery import RecoveryError, recover_issue_run
from .runtime_collector import (
    CollectorError,
    CollectRequest,
    RuntimeSnapshot,
    collect_runtime,
    docker_runtime_snapshot,
)
from .runtime_plan import RuntimePlanError, compile_runtime_plan
from .runtime_run import (
    HttpProbe,
    RuntimeRunError,
    RuntimeRunRequest,
    reconcile_owned_runtime,
    run_approved_runtime,
)
from .runtime_stack import StackPlanError, supervise_stack
from .runtime_state import RuntimeStateError
from .runtime_supervisor import (
    SuperviseRequest,
    restore_snapshot,
    supervise_approved_runtime,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentteam")
    sub = parser.add_subparsers(dest="command", required=True)

    approve = sub.add_parser(
        "approve",
        help="Approve or reject an IssueRunV2 pull request (CLI fallback for D1).",
    )
    approve.add_argument("issue_id", help="Issue key, e.g. gh-1450220110-7")
    approve.add_argument(
        "--attempt",
        type=int,
        default=1,
        help="Run attempt number (1..99, default 1)",
    )
    approve.add_argument(
        "--by",
        required=True,
        help="Maintainer login recording the decision",
    )
    approve.add_argument(
        "--reject",
        action="store_true",
        help="Reject the PR instead of approving",
    )
    approve.add_argument(
        "--reason",
        default=None,
        help="Optional reason (recorded on rejection)",
    )
    approve.add_argument(
        "--head-sha",
        default=None,
        help="Optional expected PR head commit SHA",
    )
    approve.add_argument(
        "--workflow-url",
        default=os.getenv("WORKFLOW_URL", "http://127.0.0.1:8002"),
        help="Workflow service base URL",
    )
    recover = sub.add_parser(
        "recover", help="Preview or recover a failed IssueRunV2 invocation."
    )
    recover.add_argument("invocation_id")
    recover.add_argument(
        "--attempt", type=int, help="New attempt number for a terminal failure"
    )
    recover.add_argument(
        "--apply", action="store_true", help="Apply the recovery preview"
    )
    recover.add_argument(
        "--admin-url", default=os.getenv("RESTATE_ADMIN_URL", "http://127.0.0.1:9070")
    )
    recover.add_argument(
        "--memory-url", default=os.getenv("MEMORY_URL", "http://127.0.0.1:8001")
    )
    recover.add_argument(
        "--workflow-url", default=os.getenv("WORKFLOW_URL", "http://127.0.0.1:8002")
    )
    detect = sub.add_parser("detect", help="Scan a git checkout and draft a manifest.")
    detect.add_argument("path")
    detect.add_argument("--app-id", required=True)
    detect.add_argument("--repo-id", type=int, required=True)
    detect.add_argument("--store", type=Path)
    approve_manifest = sub.add_parser(
        "approve-manifest", help="Approve one staged manifest digest."
    )
    approve_manifest.add_argument("--store", type=Path, required=True)
    approve_manifest.add_argument("--app-id", required=True)
    approve_manifest.add_argument("--digest", required=True)
    plan_runtime = sub.add_parser(
        "plan-runtime", help="Compile an approved offline runtime plan."
    )
    _add_approved_runtime_args(plan_runtime)
    run_runtime = sub.add_parser(
        "run-runtime",
        help="Build, probe, and stop one approved single-Dockerfile app.",
    )
    _add_approved_runtime_args(run_runtime)
    run_runtime.add_argument("--state-dir", type=Path)
    reconcile_runtime = sub.add_parser(
        "reconcile-runtime",
        help="Remove leftover owned runtime resources after an interrupted run.",
    )
    reconcile_runtime.add_argument("--store", type=Path, required=True)
    reconcile_runtime.add_argument("--app-id", required=True)
    reconcile_runtime.add_argument("--state-dir", type=Path)
    supervise = sub.add_parser(
        "supervise-runtime",
        help="Build, seed, probe, snapshot, and label one approved app.",
    )
    _add_approved_runtime_args(supervise)
    supervise.add_argument("--state-dir", type=Path)
    supervise.add_argument("--snapshot-dir", type=Path)
    supervise.add_argument("--seed-argv", nargs="*", default=[])
    supervise.add_argument("--restart-limit", type=int, default=3)
    supervise.add_argument("--require-secret", action="append", default=[])
    supervise.add_argument("--available-secret", action="append", default=[])
    supervise.add_argument("--auth-wall", action="store_true")
    supervise.add_argument("--degraded-external", action="append", default=[])
    stack = sub.add_parser(
        "supervise-stack",
        help="Build a source recipe, optional database sidecar, probe, and stop.",
    )
    _add_approved_runtime_args(stack)
    restore = sub.add_parser(
        "restore-snapshot",
        help="Verify a runtime snapshot archive before restore.",
    )
    restore.add_argument("--archive", type=Path, required=True)
    restore.add_argument("--digest", required=True)
    collect = sub.add_parser(
        "collect-runtime",
        help="Collect bounded runtime observations from a supervised app.",
    )
    collect.add_argument("--app-id", required=True)
    collect.add_argument("--repo-id", type=int, required=True)
    collect.add_argument("--source-sha", required=True)
    collect.add_argument("--manifest-digest", required=True)
    collect.add_argument("--environment-digest", required=True)
    collect.add_argument("--run-id", required=True)
    collect.add_argument("--collection-id", required=True)
    collect.add_argument("--container", required=True)
    collect.add_argument("--artifact-dir", type=Path)
    collect.add_argument("--interval-s", type=float, default=30.0)
    collect.add_argument("--warm-threshold-ms", type=int, default=500)
    collect.add_argument("--container-port", type=int, default=8080)
    collect.add_argument(
        "--workflow-url",
        default=None,
        help="Optional Workflow base URL for POST /v1/apps/observations/collect",
    )
    status = sub.add_parser(
        "status", help="Read run status, checkpoints and model spend."
    )
    status.add_argument("issue_id")
    status.add_argument("--attempt", type=int, default=1)
    status.add_argument(
        "--workflow-url", default=os.getenv("WORKFLOW_URL", "http://127.0.0.1:8002")
    )
    return parser


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    docker_runner=None,
    http_probe: HttpProbe | None = None,
    runtime_snapshot: RuntimeSnapshot | None = None,
) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    if args.command == "recover":
        return _run_recovery(args, transport)
    if args.command == "detect":
        return _run_detect(args)
    if args.command == "approve-manifest":
        return _run_approve_manifest(args)
    if args.command == "plan-runtime":
        return _run_plan_runtime(args)
    if args.command == "run-runtime":
        return _run_runtime(args, docker_runner=docker_runner, http_probe=http_probe)
    if args.command == "reconcile-runtime":
        return _run_reconcile_runtime(args, docker_runner=docker_runner)
    if args.command == "supervise-stack":
        return _run_supervise_stack(
            args, docker_runner=docker_runner, http_probe=http_probe
        )
    if args.command == "supervise-runtime":
        return _run_supervise_runtime(
            args, docker_runner=docker_runner, http_probe=http_probe
        )
    if args.command == "restore-snapshot":
        return _run_restore_snapshot(args, docker_runner=docker_runner)
    if args.command == "collect-runtime":
        return _run_collect_runtime(
            args,
            docker_runner=docker_runner,
            http_probe=http_probe,
            runtime_snapshot=runtime_snapshot,
            transport=transport,
        )
    if args.command == "status":
        return _run_status(args, transport)

    request = ApprovalRequest(
        issue_id=args.issue_id,
        attempt=args.attempt,
        approved=not args.reject,
        by=args.by,
        reason=args.reason,
        head_sha=args.head_sha,
        source="cli",
    )
    base_url = str(args.workflow_url).rstrip("/")
    encoded_id = quote(request.issue_id, safe="")
    try:
        with httpx.Client(transport=transport, timeout=15.0) as client:
            response = client.post(
                f"{base_url}/v2/issues/{encoded_id}/approve",
                json=request.model_dump(mode="json"),
            )
    except httpx.HTTPError as error:
        print(f"Workflow request failed: {type(error).__name__}", file=sys.stderr)
        return 1

    if response.status_code >= 400:
        print(
            f"Workflow returned HTTP {response.status_code}: {response.text}",
            file=sys.stderr,
        )
        return 1

    result = ApprovalResult.model_validate(response.json())
    if result.status == "stale_head":
        print(
            f"Stale head SHA for {result.issue_id} (attempt {result.attempt}); "
            "re-check the current PR head before approving.",
            file=sys.stderr,
        )
        return 1
    if result.status == "already_decided":
        print(
            f"Already decided for {result.issue_id} (attempt {result.attempt}, "
            f"stage={result.stage})."
        )
        return 0
    verb = "Approved" if request.approved else "Rejected"
    print(f"{verb} {result.issue_id} (attempt {result.attempt}, stage={result.stage}).")
    return 0


def _run_recovery(
    args: argparse.Namespace, transport: httpx.BaseTransport | None
) -> int:
    try:
        with httpx.Client(transport=transport, timeout=15, trust_env=False) as client:
            result = recover_issue_run(
                client,
                admin_url=args.admin_url.rstrip("/"),
                memory_url=args.memory_url.rstrip("/"),
                workflow_url=args.workflow_url.rstrip("/"),
                invocation_id=args.invocation_id,
                attempt=args.attempt,
                apply=args.apply,
            )
    except RecoveryError as error:
        print(f"Recovery stopped: {error}", file=sys.stderr)
        return 1
    except httpx.HTTPStatusError as error:
        print(
            f"Recovery service returned HTTP {error.response.status_code}",
            file=sys.stderr,
        )
        return 1
    except httpx.HTTPError as error:
        print(f"Recovery service unavailable: {type(error).__name__}", file=sys.stderr)
        return 1
    except (TypeError, ValueError, KeyError, RecursionError):
        print("Recovery service returned invalid data", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def _add_approved_runtime_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path")
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--repo-id", type=int, required=True)
    parser.add_argument("--digest", required=True)


def _run_detect(args: argparse.Namespace) -> int:
    try:
        manifest = compile_manifest(
            detect_repository(args.path),
            app_id=args.app_id,
            repo_id=args.repo_id,
        )
        digest = (
            ApprovalStore(args.store).stage(manifest)
            if args.store is not None
            else manifest_digest(manifest)
        )
    except (DetectError, ManifestError, ApprovalError, ValidationError, OSError):
        print("Manifest detection failed", file=sys.stderr)
        return 1
    print(json.dumps({"digest": digest, "manifest": manifest.model_dump(mode="json")}))
    return 0


def _run_approve_manifest(args: argparse.Namespace) -> int:
    try:
        ApprovalStore(args.store).approve(args.app_id, args.digest)
    except (ApprovalError, ValidationError, OSError):
        print("Manifest approval failed", file=sys.stderr)
        return 1
    print(json.dumps({"app_id": args.app_id, "digest": args.digest}))
    return 0


def _run_plan_runtime(args: argparse.Namespace) -> int:
    try:
        plan = compile_runtime_plan(
            args.path,
            app_id=args.app_id,
            repo_id=args.repo_id,
            digest=args.digest,
            approvals=ApprovalStore(args.store),
        )
    except RuntimePlanError as error:
        print(f"Runtime plan failed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print(
            "Runtime plan failed: check the checkout, scope, and approval store.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(plan))
    return 0


def _run_runtime(
    args: argparse.Namespace,
    *,
    docker_runner=None,
    http_probe: HttpProbe | None = None,
) -> int:
    try:
        result = run_approved_runtime(
            RuntimeRunRequest(
                path=Path(args.path),
                app_id=args.app_id,
                repo_id=args.repo_id,
                digest=args.digest,
                approvals=ApprovalStore(args.store),
                state_dir=args.state_dir,
            ),
            docker_runner=docker_runner,
            http_probe=http_probe,
        )
    except (RuntimePlanError, RuntimeRunError) as error:
        print(f"Runtime run failed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print(
            "Runtime run failed: check the checkout, scope, approval store, and Docker.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result))
    return 0


def _run_reconcile_runtime(args: argparse.Namespace, *, docker_runner=None) -> int:
    store = ApprovalStore(args.store)
    state_dir = args.state_dir or (store.root / ".runtime")
    try:
        result = reconcile_owned_runtime(
            app_id=args.app_id,
            state_dir=state_dir,
            docker_runner=docker_runner,
        )
    except (RuntimeRunError, RuntimeStateError) as error:
        print(f"Runtime reconcile failed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print(
            "Runtime reconcile failed: check the approval store and Docker.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result))
    return 0


def _run_supervise_stack(
    args: argparse.Namespace,
    *,
    docker_runner=None,
    http_probe: HttpProbe | None = None,
) -> int:
    try:
        result = supervise_stack(
            Path(args.path),
            app_id=args.app_id,
            repo_id=args.repo_id,
            digest=args.digest,
            approvals=ApprovalStore(args.store),
            docker_runner=docker_runner,
            http_probe=http_probe,
        )
    except (StackPlanError, RuntimePlanError, RuntimeRunError) as error:
        print(f"Runtime stack failed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print(
            "Runtime stack failed: check the checkout, scope, approval store, and Docker.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result))
    return 0


def _run_supervise_runtime(
    args: argparse.Namespace,
    *,
    docker_runner=None,
    http_probe: HttpProbe | None = None,
) -> int:
    try:
        result = supervise_approved_runtime(
            SuperviseRequest(
                path=Path(args.path),
                app_id=args.app_id,
                repo_id=args.repo_id,
                digest=args.digest,
                approvals=ApprovalStore(args.store),
                state_dir=args.state_dir,
                snapshot_dir=args.snapshot_dir,
                seed_argv=tuple(args.seed_argv),
                restart_limit=args.restart_limit,
                required_secrets=tuple(args.require_secret),
                available_secrets=tuple(args.available_secret),
                auth_wall=args.auth_wall,
                degraded_externals=tuple(args.degraded_external),
            ),
            docker_runner=docker_runner,
            http_probe=http_probe,
        )
    except (RuntimePlanError, RuntimeRunError) as error:
        print(f"Runtime supervise failed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print(
            "Runtime supervise failed: check the checkout, scope, approval store, and Docker.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result))
    label = result.get("capability", {})
    if isinstance(label, dict) and label.get("label") == "ready":
        return 0
    if isinstance(label, dict) and label.get("label") in {
        "degraded-externals",
        "needs-secret",
        "auth-wall",
        "unbuildable",
        "unsupported",
    }:
        return 0
    return 1


def _run_restore_snapshot(args: argparse.Namespace, *, docker_runner=None) -> int:
    try:
        result = restore_snapshot(
            {"archive": str(args.archive), "digest": args.digest},
            docker_runner=docker_runner,
        )
    except RuntimeRunError as error:
        print(f"Snapshot restore failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def _run_collect_runtime(
    args: argparse.Namespace,
    *,
    docker_runner=None,
    http_probe: HttpProbe | None = None,
    runtime_snapshot: RuntimeSnapshot | None = None,
    transport: httpx.BaseTransport | None = None,
) -> int:
    try:
        snapshot = runtime_snapshot or docker_runtime_snapshot(
            args.container,
            docker_runner=docker_runner,
            http_probe=http_probe,
            container_port=args.container_port,
        )
        result = collect_runtime(
            CollectRequest(
                app_id=args.app_id,
                repo_id=args.repo_id,
                source_sha=args.source_sha,
                manifest_digest=args.manifest_digest,
                environment_digest=args.environment_digest,
                run_id=args.run_id,
                collection_id=args.collection_id,
                container=args.container,
                collection_interval_s=args.interval_s,
                warm_threshold_ms=args.warm_threshold_ms,
                artifact_dir=args.artifact_dir,
            ),
            snapshot=snapshot,
        )
        if args.workflow_url:
            _post_collect(args.workflow_url, result["collect_request"], transport)
    except CollectorError as error:
        print(f"Runtime collect failed: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print(
            "Runtime collect failed: check the container, identity fields, and Docker.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result))
    return 0


def _post_collect(
    workflow_url: str,
    payload: object,
    transport: httpx.BaseTransport | None,
) -> None:
    base_url = str(workflow_url).rstrip("/")
    with httpx.Client(transport=transport, timeout=15.0, trust_env=False) as client:
        response = client.post(
            f"{base_url}/v1/apps/observations/collect",
            json=payload,
        )
    if response.status_code >= 400:
        raise CollectorError("observation collect request failed")


def _run_status(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> int:
    issue_id = quote(args.issue_id, safe="")
    url = f"{args.workflow_url.rstrip('/')}/v2/issues/{issue_id}/status"
    try:
        with httpx.Client(transport=transport, timeout=15, trust_env=False) as client:
            response = client.get(url, params={"attempt": args.attempt})
            response.raise_for_status()
            view = OperatorRunStatus.model_validate(response.json())
    except httpx.HTTPStatusError as error:
        print(
            f"Status request returned HTTP {error.response.status_code}",
            file=sys.stderr,
        )
        return 1
    except httpx.HTTPError:
        print("Workflow status is unavailable", file=sys.stderr)
        return 1
    except ValueError:
        print("Workflow returned invalid status data", file=sys.stderr)
        return 1
    print(view.model_dump_json(indent=2))
    return 0


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
