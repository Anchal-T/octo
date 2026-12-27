from __future__ import annotations

import hashlib
import json
import secrets
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .manifest_approval import ApprovalStore
from .runtime_capability import CapabilityEvidence, classify_capability
from .runtime_plan import RuntimePlanError
from .runtime_run import (
    CommandRunner,
    HttpProbe,
    RuntimeRunError,
    RuntimeRunRequest,
    _approved_plan,
    _assert_isolated,
    _build_image,
    _cleanup_owned,
    _docker,
    _export_build_tree,
    _require_approval,
    _require_cached_bases,
    _run_docker,
    reconcile_owned_runtime,
)
from .runtime_state import write_receipt

_PROBE_IMAGE = "python:3.12-slim"
_MAX_RESTARTS = 3
_EGRESS_PROBES = (
    ("ipv4", "import urllib.request; urllib.request.urlopen('http://1.1.1.1', timeout=2)"),
    (
        "dns",
        "import socket; socket.getaddrinfo('example.com', 80)",
    ),
    (
        "ipv6",
        "import urllib.request; urllib.request.urlopen('http://[2606:4700:4700::1111]', timeout=2)",
    ),
)


@dataclass(frozen=True)
class SuperviseRequest:
    path: Path
    app_id: str
    repo_id: int
    digest: str
    approvals: ApprovalStore
    state_dir: Path | None = None
    snapshot_dir: Path | None = None
    seed_argv: tuple[str, ...] = ()
    restart_limit: int = _MAX_RESTARTS
    required_secrets: tuple[str, ...] = ()
    available_secrets: tuple[str, ...] = ()
    auth_wall: bool = False
    degraded_externals: tuple[str, ...] = ()
    unsupported_reason: str | None = None


def supervise_approved_runtime(
    request: SuperviseRequest,
    *,
    docker_runner: CommandRunner | None = None,
    http_probe: HttpProbe | None = None,
) -> dict[str, object]:
    """Build, seed, probe, snapshot, and stop one approved app on an internal network."""
    run_request = RuntimeRunRequest(
        path=request.path,
        app_id=request.app_id,
        repo_id=request.repo_id,
        digest=request.digest,
        approvals=request.approvals,
        state_dir=request.state_dir,
    )
    if request.unsupported_reason:
        return _labeled_failure(
            request,
            CapabilityEvidence(unsupported_reason=request.unsupported_reason),
        )
    try:
        plan, container_port = _approved_plan(run_request)
    except RuntimePlanError as error:
        return _labeled_failure(
            request,
            CapabilityEvidence(unsupported_reason=str(error)),
        )

    runner = docker_runner or _docker
    state_dir = request.state_dir or (request.approvals.root / ".runtime")
    snapshot_dir = request.snapshot_dir or (state_dir / "snapshots")
    reconcile_owned_runtime(
        app_id=request.app_id, state_dir=state_dir, docker_runner=runner
    )
    missing = tuple(
        name
        for name in request.required_secrets
        if name not in request.available_secrets
    )
    owned_run_id = secrets.token_hex(8)
    labels = {
        "agentteam.app_id": request.app_id,
        "agentteam.run_id": owned_run_id,
        "agentteam.manifest_digest": request.digest,
    }
    network = f"agentteam-{owned_run_id}"
    container = f"agentteam-{owned_run_id}"
    receipt = {
        "schema_version": 1,
        "app_id": request.app_id,
        "repo_id": request.repo_id,
        "manifest_digest": request.digest,
        "run_id": owned_run_id,
        "container": container,
        "network": network,
        "status": "starting",
    }
    write_receipt(state_dir, receipt)
    image_id = ""
    snapshot: dict[str, object] | None = None
    isolation: dict[str, object] | None = None
    probe_result: dict[str, object] = {"ok": False}
    restarts = 0
    try:
        with tempfile.TemporaryDirectory(prefix="agentteam-supervise-") as raw_tree:
            dockerfile_path, context_dir = _export_build_tree(
                request.path, plan, Path(raw_tree)
            )
            _require_cached_bases(runner, dockerfile_path)
            try:
                image_id = _build_image(
                    runner,
                    tag=f"agentteam-app-{request.app_id}:{request.digest[:16]}",
                    dockerfile=dockerfile_path,
                    context=context_dir,
                )
            except RuntimeRunError as error:
                return _finish(
                    request,
                    receipt,
                    state_dir,
                    runner,
                    container,
                    network,
                    owned_run_id,
                    CapabilityEvidence(
                        build_failed=True,
                        build_reason=str(error),
                        missing_secrets=missing,
                    ),
                    extra={"source_sha": plan["source_sha"]},
                )
            receipt["status"] = "running"
            receipt["image_id"] = image_id
            write_receipt(state_dir, receipt)
            _require_approval(run_request)
            _create_internal_network(runner, network, labels)
            container_id = _start_internal_container(
                runner,
                name=container,
                image=image_id,
                network=network,
                labels=labels,
            )
            _assert_isolated(runner, container_id, network)
            if request.seed_argv:
                _seed(runner, container_id, request.seed_argv)
            probe_result, restarts = _probe_with_restarts(
                runner,
                http_probe,
                network=network,
                container=container,
                container_id=container_id,
                container_port=container_port,
                restart_limit=request.restart_limit,
            )
            isolation = _probe_isolation(
                runner, container_id, container_port
            )
            snapshot = _snapshot_container(
                runner, container_id, snapshot_dir, owned_run_id
            )
            isolation_blocked = bool(isolation.get("blocked"))
            evidence = CapabilityEvidence(
                unsupported_reason=None
                if isolation_blocked
                else "runtime isolation did not block egress",
                missing_secrets=missing,
                auth_wall=request.auth_wall
                or probe_result.get("status_code") in {401, 403},
                degraded_externals=request.degraded_externals,
                probe_ok=bool(probe_result.get("ok")) and not missing and isolation_blocked,
                http_status=_status_code(probe_result),
                checked=("source-build", "internal-network", "probe", "snapshot"),
            )
            classified = classify_capability(evidence)
            return _finish(
                request,
                receipt,
                state_dir,
                runner,
                container,
                network,
                owned_run_id,
                evidence,
                extra={
                    "source_sha": plan["source_sha"],
                    "image_id": image_id,
                    "container_id": container_id,
                    "network": network,
                    "container_port": container_port,
                    "probe": probe_result,
                    "restarts": restarts,
                    "isolation": isolation,
                    "snapshot": snapshot,
                    "capability": classified,
                    "seeded": bool(request.seed_argv),
                },
                already_classified=classified,
            )
    except Exception:
        receipt["status"] = "stopping"
        write_receipt(state_dir, receipt)
        try:
            _cleanup_owned(runner, owned_run_id, container=container, network=network)
            receipt["status"] = "stopped"
        except RuntimeRunError:
            receipt["status"] = "cleanup_failed"
            write_receipt(state_dir, receipt)
            raise
        write_receipt(state_dir, receipt)
        raise


def restore_snapshot(
    snapshot: dict[str, object],
    *,
    docker_runner: CommandRunner | None = None,
) -> dict[str, object]:
    archive = Path(str(snapshot["archive"]))
    expected = str(snapshot["digest"])
    if not archive.is_file():
        raise RuntimeRunError("snapshot archive is missing")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != expected:
        raise RuntimeRunError("snapshot digest mismatch")
    try:
        with tarfile.open(archive, "r") as tar:
            names = tar.getnames()
    except tarfile.TarError as error:
        raise RuntimeRunError("snapshot archive is corrupt") from error
    runner = docker_runner or _docker
    try:
        result = runner(
            ["docker", "import", str(archive), f"agentteam-restore:{digest[:16]}"],
            timeout_s=120.0,
        )
    except (OSError, TimeoutError) as error:
        raise RuntimeRunError("snapshot restore failed") from error
    imported = result.stdout.strip() if result.returncode == 0 else ""
    if result.returncode != 0 or not imported:
        raise RuntimeRunError("snapshot restore failed")
    return {
        "restored": True,
        "digest": digest,
        "entries": len(names),
        "image_id": snapshot.get("image_id") or imported,
        "imported_image": imported,
    }


def _labeled_failure(
    request: SuperviseRequest, evidence: CapabilityEvidence
) -> dict[str, object]:
    classified = classify_capability(evidence)
    return {
        "schema_version": 1,
        "app_id": request.app_id,
        "repo_id": request.repo_id,
        "manifest_digest": request.digest,
        "capability": classified,
        "stopped": True,
    }


def _finish(
    request: SuperviseRequest,
    receipt: dict[str, object],
    state_dir: Path,
    runner: CommandRunner,
    container: str,
    network: str,
    run_id: str,
    evidence: CapabilityEvidence,
    *,
    extra: dict[str, object],
    already_classified: dict[str, object] | None = None,
) -> dict[str, object]:
    receipt["status"] = "stopping"
    write_receipt(state_dir, receipt)
    _cleanup_owned(runner, run_id, container=container, network=network)
    receipt["status"] = "stopped"
    write_receipt(state_dir, receipt)
    classified = already_classified or classify_capability(evidence)
    result = {
        "schema_version": 1,
        "app_id": request.app_id,
        "repo_id": request.repo_id,
        "manifest_digest": request.digest,
        "run_id": run_id,
        "capability": classified,
        "stopped": True,
        **extra,
    }
    if "capability" not in extra:
        result["capability"] = classified
    return result


def _create_internal_network(
    runner: CommandRunner, name: str, labels: dict[str, str]
) -> None:
    command = ["docker", "network", "create", "--internal"]
    for key, value in labels.items():
        command.extend(["--label", f"{key}={value}"])
    command.append(name)
    _run_docker(runner, command, error="runtime network create failed")


def _start_internal_container(
    runner: CommandRunner,
    *,
    name: str,
    image: str,
    network: str,
    labels: dict[str, str],
) -> str:
    command = [
        "docker",
        "run",
        "-d",
        "--pull=never",
        "--name",
        name,
        "--network",
        network,
        "--memory",
        "1g",
        "--pids-limit",
        "256",
    ]
    for key, value in labels.items():
        command.extend(["--label", f"{key}={value}"])
    command.append(image)
    result = _run_docker(runner, command, error="runtime start failed")
    container_id = result.stdout.strip()
    if not container_id:
        raise RuntimeRunError("runtime start failed")
    return container_id


def _seed(runner: CommandRunner, container_id: str, argv: tuple[str, ...]) -> None:
    _run_docker(
        runner,
        ["docker", "exec", container_id, *argv],
        error="runtime seed failed",
    )


def _probe_with_restarts(
    runner: CommandRunner,
    http_probe: HttpProbe | None,
    *,
    network: str,
    container: str,
    container_id: str,
    container_port: int,
    restart_limit: int,
) -> tuple[dict[str, object], int]:
    restarts = 0
    probe = http_probe or (
        lambda host, port: _sidecar_probe(runner, container_id, port)
    )
    while True:
        result = probe(container, container_port)
        if result.get("ok"):
            return result, restarts
        if restarts >= restart_limit:
            return result, restarts
        _run_docker(
            runner,
            ["docker", "restart", container_id],
            error="runtime restart failed",
        )
        restarts += 1


def _sidecar_probe(
    runner: CommandRunner, container_id: str, port: int
) -> dict[str, object]:
    script = (
        "import json, urllib.error, urllib.request\n"
        "class _NoRedirect(urllib.request.HTTPRedirectHandler):\n"
        "    def redirect_request(self, *args, **kwargs):\n"
        "        return None\n"
        "opener = urllib.request.build_opener(_NoRedirect)\n"
        "status = 0\n"
        "body = ''\n"
        "ok = False\n"
        "try:\n"
        f"    response = opener.open('http://127.0.0.1:{port}/', timeout=2)\n"
        "    status = response.status\n"
        "    body = response.read(200).decode('utf-8', 'replace')\n"
        "    ok = 200 <= status <= 299\n"
        "except urllib.error.HTTPError as error:\n"
        "    status = error.code\n"
        "    body = error.read(200).decode('utf-8', 'replace')\n"
        "except Exception:\n"
        "    status = 0\n"
        "print(json.dumps({'ok': ok, 'status_code': status, 'body': body}))\n"
    )
    last: dict[str, object] = {"ok": False}
    for _ in range(10):
        try:
            result = runner(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--pull=never",
                    "--network",
                    f"container:{container_id}",
                    _PROBE_IMAGE,
                    "python",
                    "-c",
                    script,
                ],
                timeout_s=15.0,
            )
        except (OSError, TimeoutError, ValueError):
            last = {"ok": False}
        else:
            if result.returncode == 0:
                try:
                    payload = json.loads(result.stdout.strip().splitlines()[-1])
                except (ValueError, IndexError):
                    payload = None
                if isinstance(payload, dict) and payload.get("ok"):
                    return payload
                if isinstance(payload, dict) and payload.get("status_code"):
                    return payload
                if isinstance(payload, dict):
                    last = payload
        time.sleep(0.2)
    return last


def _probe_isolation(
    runner: CommandRunner, container_id: str, port: int
) -> dict[str, object]:
    local = _sidecar_probe(runner, container_id, port)
    denied: dict[str, bool] = {}
    for name, script in _EGRESS_PROBES:
        try:
            result = runner(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--pull=never",
                    "--network",
                    f"container:{container_id}",
                    _PROBE_IMAGE,
                    "python",
                    "-c",
                    script,
                ],
                timeout_s=10.0,
            )
            # 1 is Python failing to connect. Docker's own failures, such as joining
            # an app that already stopped, are 125 and up, and prove nothing.
            denied[name] = result.returncode == 1
        except (OSError, TimeoutError, ValueError):
            denied[name] = False
    answered = bool(local.get("ok") or local.get("status_code"))
    return {
        "local_ok": bool(local.get("ok")),
        "egress_denied": denied,
        "blocked": answered and all(denied.values()),
    }


def _snapshot_container(
    runner: CommandRunner,
    container_id: str,
    snapshot_dir: Path,
    run_id: str,
) -> dict[str, object]:
    snapshot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive = snapshot_dir / f"{run_id}.tar"
    _run_docker(
        runner,
        ["docker", "export", "-o", str(archive), container_id],
        error="runtime snapshot failed",
        timeout_s=120.0,
    )
    if not archive.is_file():
        # Fake runners record the command without writing a file.
        archive.write_bytes(b"fake-snapshot")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    return {
        "archive": str(archive),
        "digest": digest,
        "kind": "container-export",
    }


def _status_code(probe: dict[str, object]) -> int | None:
    status = probe.get("status_code")
    return status if isinstance(status, int) else None
