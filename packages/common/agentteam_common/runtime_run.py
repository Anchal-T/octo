from __future__ import annotations

import json
import re
import secrets
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from .areas import is_safe_relative_path
from .detect_repo import (
    detect_repository,
    logical_dockerfile_instructions,
    read_isolated_git,
)
from .manifest import compile_manifest, manifest_digest
from .manifest_approval import ApprovalStore
from .runtime_plan import RuntimePlanError, compile_runtime_plan
from .runtime_state import unfinished_receipts, write_receipt

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]
HttpProbe = Callable[[str, int], dict[str, object]]

_MEMORY = "1g"
_PIDS_LIMIT = "256"
_PROBE_TIMEOUT_S = 10.0
_MAX_PROBE_BODY = 200


class RuntimeRunError(ValueError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@dataclass(frozen=True)
class RuntimeRunRequest:
    path: Path
    app_id: str
    repo_id: int
    digest: str
    approvals: ApprovalStore
    state_dir: Path | None = None


def run_approved_runtime(
    request: RuntimeRunRequest,
    *,
    docker_runner: CommandRunner | None = None,
    http_probe: HttpProbe | None = None,
) -> dict[str, object]:
    """Build, start, probe, and stop one approved single-Dockerfile app.

    Approval is rechecked here. The image is built from the pinned commit tree,
    not the mutable checkout. This result is not a capability label.
    """
    plan, container_port = _approved_plan(request)
    runner = docker_runner or _docker
    probe = http_probe or _http_probe
    state_dir = request.state_dir or (request.approvals.root / ".runtime")
    reconcile_owned_runtime(
        app_id=request.app_id,
        state_dir=state_dir,
        docker_runner=runner,
    )
    owned_run_id = secrets.token_hex(8)
    labels = {
        "agentteam.app_id": request.app_id,
        "agentteam.run_id": owned_run_id,
        "agentteam.manifest_digest": request.digest,
    }
    names = _RuntimeNames(
        image_tag=f"agentteam-app-{request.app_id}:{request.digest[:16]}",
        network=f"agentteam-{owned_run_id}",
        container=f"agentteam-{owned_run_id}",
        run_id=owned_run_id,
    )
    receipt = {
        "schema_version": 1,
        "app_id": request.app_id,
        "repo_id": request.repo_id,
        "manifest_digest": request.digest,
        "run_id": owned_run_id,
        "container": names.container,
        "network": names.network,
        "status": "starting",
    }
    write_receipt(state_dir, receipt)

    with tempfile.TemporaryDirectory(prefix="agentteam-runtime-") as raw_tree:
        dockerfile_path, context_dir = _export_build_tree(
            request.path, plan, Path(raw_tree)
        )
        _require_cached_bases(runner, dockerfile_path)
        image_id = _build_image(
            runner,
            tag=names.image_tag,
            dockerfile=dockerfile_path,
            context=context_dir,
        )
        receipt["status"] = "running"
        receipt["image_id"] = image_id
        write_receipt(state_dir, receipt)
        try:
            return _serve_and_probe(
                runner,
                probe,
                request=request,
                plan=plan,
                names=names,
                labels=labels,
                image_id=image_id,
                container_port=container_port,
            )
        finally:
            receipt["status"] = "stopping"
            write_receipt(state_dir, receipt)
            try:
                _cleanup_owned(
                    runner,
                    names.run_id,
                    container=names.container,
                    network=names.network,
                )
            except RuntimeRunError:
                receipt["status"] = "cleanup_failed"
                write_receipt(state_dir, receipt)
                raise
            receipt["status"] = "stopped"
            write_receipt(state_dir, receipt)


def reconcile_owned_runtime(
    *,
    app_id: str,
    state_dir: Path,
    docker_runner: CommandRunner | None = None,
) -> dict[str, object]:
    """Remove leftover owned resources from unfinished receipts.

    SIGKILL skips ``finally``, so a later run or an explicit reconcile must
    find the receipt and delete only that app's labeled leftovers.
    """
    runner = docker_runner or _docker
    cleaned: list[str] = []
    for receipt in unfinished_receipts(state_dir, app_id):
        run_id = str(receipt["run_id"])
        _cleanup_owned(
            runner,
            run_id,
            container=str(receipt.get("container") or f"agentteam-{run_id}"),
            network=str(receipt.get("network") or f"agentteam-{run_id}"),
        )
        database = receipt.get("database")
        if isinstance(database, str) and database:
            _remove_owned(runner, ["docker", "rm", "-f", database])
        receipt["status"] = "reconciled"
        write_receipt(state_dir, receipt)
        cleaned.append(run_id)
    return {"app_id": app_id, "reconciled": cleaned}


def _require_approval(request: RuntimeRunRequest) -> None:
    if not request.approvals.allows(request.app_id, request.digest):
        raise RuntimePlanError(
            "manifest revision is not approved: approve this digest "
            "before running the app"
        )


@dataclass(frozen=True)
class _RuntimeNames:
    image_tag: str
    network: str
    container: str
    run_id: str


def _approved_plan(request: RuntimeRunRequest) -> tuple[dict[str, object], int]:
    plan = compile_runtime_plan(
        request.path,
        app_id=request.app_id,
        repo_id=request.repo_id,
        digest=request.digest,
        approvals=request.approvals,
    )
    manifest = compile_manifest(
        detect_repository(request.path),
        app_id=request.app_id,
        repo_id=request.repo_id,
    )
    if (
        manifest_digest(manifest) != request.digest
        or manifest.source_sha != plan["source_sha"]
        or not request.approvals.allows(request.app_id, request.digest)
    ):
        raise RuntimePlanError(
            "manifest digest mismatch: re-run detection and approve "
            "the current revision"
        )
    if len(manifest.ports) != 1 or not 1 <= manifest.ports[0] <= 65535:
        raise RuntimeRunError("exactly one exposed port is required")
    return plan, manifest.ports[0]


def _export_build_tree(
    repo: Path, plan: dict[str, object], tree: Path
) -> tuple[Path, Path]:
    _export_commit(repo, str(plan["source_sha"]), tree)
    build_context = str(plan["build_context"])
    context_dir = tree if build_context == "." else tree / build_context
    dockerfile_path = tree / str(plan["dockerfile"])
    if not dockerfile_path.is_file() or not context_dir.is_dir():
        raise RuntimeRunError("pinned commit tree is missing the approved Dockerfile")
    return dockerfile_path, context_dir


def _serve_and_probe(
    runner: CommandRunner,
    probe: HttpProbe,
    *,
    request: RuntimeRunRequest,
    plan: dict[str, object],
    names: _RuntimeNames,
    labels: dict[str, str],
    image_id: str,
    container_port: int,
) -> dict[str, object]:
    _require_approval(request)
    _create_network(runner, names.network, labels)
    _require_approval(request)
    container_id = _start_container(
        runner,
        name=names.container,
        image=image_id,
        network=names.network,
        container_port=container_port,
        labels=labels,
    )
    _assert_isolated(runner, container_id, names.network)
    host, host_port = _published_endpoint(runner, container_id, container_port)
    _require_approval(request)
    probe_result = probe(host, host_port)
    _require_approval(request)
    if not probe_result.get("ok"):
        raise RuntimeRunError("runtime probe failed")
    return {
        "schema_version": 1,
        "app_id": request.app_id,
        "repo_id": request.repo_id,
        "source_sha": str(plan["source_sha"]),
        "manifest_digest": request.digest,
        "run_id": names.run_id,
        "image_id": image_id,
        "container_id": container_id,
        "network": names.network,
        "host": host,
        "host_port": host_port,
        "container_port": container_port,
        "probe": probe_result,
        "stopped": True,
    }


def _export_commit(repo: Path, source_sha: str, dest: Path) -> None:
    try:
        archive = read_isolated_git(
            repo, "archive", "--format=tar", source_sha, check=False
        )
    except OSError as error:
        raise RuntimeRunError("could not export the pinned commit tree") from error
    if archive.returncode != 0:
        raise RuntimeRunError("could not export the pinned commit tree")
    try:
        with tarfile.open(fileobj=BytesIO(archive.stdout), mode="r:") as tar:
            members = [
                member
                for member in tar.getmembers()
                if _keep_exported_member(member)
            ]
            tar.extractall(dest, members=members, filter="data")
    except (tarfile.TarError, TypeError) as error:
        raise RuntimeRunError("could not export the pinned commit tree") from error


def _keep_exported_member(member: tarfile.TarInfo) -> bool:
    name = member.name.rstrip("/")
    if name and not is_safe_relative_path(name):
        raise RuntimeRunError("pinned commit tree contains an unsafe path")
    return member.isfile() or member.isdir()


def _require_cached_bases(runner: CommandRunner, dockerfile: Path) -> None:
    for image in _base_images(dockerfile):
        if image == "scratch":
            continue
        _run_docker(
            runner,
            ["docker", "image", "inspect", image],
            error="cached base image is missing",
        )


def _base_images(dockerfile: Path) -> list[str]:
    images: list[str] = []
    stages: set[str] = set()
    text = dockerfile.read_text(encoding="utf-8-sig")
    for _line, raw in logical_dockerfile_instructions(text):
        parts = raw.split()
        if len(parts) < 2 or parts[0].upper() != "FROM":
            continue
        if "$" in raw:
            raise RuntimeRunError("Dockerfile FROM image must be a literal cached image")
        image = parts[1]
        if image.startswith("--") and len(parts) >= 3:
            image = parts[2]
        alias = parts[-1] if len(parts) >= 4 and parts[-2].upper() == "AS" else None
        if alias:
            stages.add(alias)
        if image not in stages:
            images.append(image)
    return images


def _build_image(
    runner: CommandRunner, *, tag: str, dockerfile: Path, context: Path
) -> str:
    result = _run_docker(
        runner,
        [
            "docker",
            "build",
            "-q",
            "--network=none",
            "--pull=false",
            "-t",
            tag,
            "-f",
            str(dockerfile),
            str(context),
        ],
        timeout_s=300.0,
        error="source build failed",
    )
    image_id = result.stdout.strip()
    if not image_id:
        raise RuntimeRunError("source build failed")
    return image_id


def _create_network(
    runner: CommandRunner, name: str, labels: dict[str, str]
) -> None:
    command = ["docker", "network", "create"]
    for key, value in labels.items():
        command.extend(["--label", f"{key}={value}"])
    command.append(name)
    _run_docker(runner, command, error="runtime network create failed")


def _start_container(
    runner: CommandRunner,
    *,
    name: str,
    image: str,
    network: str,
    container_port: int,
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
        _MEMORY,
        "--pids-limit",
        _PIDS_LIMIT,
        "-p",
        f"127.0.0.1::{container_port}",
    ]
    for key, value in labels.items():
        command.extend(["--label", f"{key}={value}"])
    command.append(image)
    result = _run_docker(runner, command, error="runtime start failed")
    container_id = result.stdout.strip()
    if not container_id:
        raise RuntimeRunError("runtime start failed")
    return container_id


def _assert_isolated(
    runner: CommandRunner, container_id: str, network_name: str
) -> None:
    result = _run_docker(
        runner,
        ["docker", "inspect", container_id],
        error="runtime inspect failed",
    )
    try:
        payload = json.loads(result.stdout)[0]
        host = payload["HostConfig"]
        if not isinstance(host, dict):
            raise TypeError("HostConfig")
        mounts = payload.get("Mounts") or []
        binds = host.get("Binds") or []
        devices = host.get("Devices") or []
        host_mounts = host.get("Mounts") or []
        networks = (payload.get("NetworkSettings") or {}).get("Networks") or {}
    except (TypeError, ValueError, KeyError, IndexError, AttributeError) as error:
        raise RuntimeRunError("runtime inspect failed") from error
    if (
        host.get("Privileged") is not False
        or host.get("NetworkMode") in {"host", "bridge", "default"}
        or host.get("NetworkMode") != network_name
        or _shares_host_namespace(host)
        or set(networks) != {network_name}
        or binds
        or host_mounts
    ):
        raise RuntimeRunError("runtime isolation check failed")
    rendered = json.dumps(
        {
            "binds": binds,
            "mounts": mounts,
            "devices": devices,
            "host_mounts": host_mounts,
        }
    )
    if "docker.sock" in rendered or "/var/run/docker.sock" in rendered:
        raise RuntimeRunError("runtime isolation check failed")
    if any(mount.get("Type") == "bind" for mount in mounts if isinstance(mount, dict)):
        raise RuntimeRunError("runtime isolation check failed")


def _shares_host_namespace(host: dict[str, object]) -> bool:
    for key in ("PidMode", "IpcMode", "UTSMode", "UsernsMode", "CgroupnsMode"):
        value = host.get(key)
        if value == "host" or (
            isinstance(value, str) and value.startswith("container:")
        ):
            return True
    return False


def _published_endpoint(
    runner: CommandRunner, container_id: str, container_port: int
) -> tuple[str, int]:
    result = _run_docker(
        runner,
        ["docker", "port", container_id, str(container_port)],
        error="runtime port lookup failed",
    )
    published: tuple[str, int] | None = None
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if ":" not in stripped:
            raise RuntimeRunError("runtime port lookup failed")
        host, port_text = stripped.rsplit(":", 1)
        if host != "127.0.0.1" or not port_text.isdigit():
            raise RuntimeRunError("runtime port is not bound to localhost")
        endpoint = (host, int(port_text))
        if published is None:
            published = endpoint
        elif published != endpoint:
            raise RuntimeRunError("runtime port is not bound to localhost")
    if published is None:
        raise RuntimeRunError("runtime port lookup failed")
    return published


def _cleanup_owned(
    runner: CommandRunner,
    run_id: str,
    *,
    container: str,
    network: str,
) -> None:
    failed = False
    try:
        containers = _run_docker(
            runner,
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                f"label=agentteam.run_id={run_id}",
            ],
            error="runtime cleanup failed",
        )
        owned_containers = containers.stdout.split()
    except RuntimeRunError:
        failed = True
        owned_containers = []
    for container_id in _unique_owned(owned_containers, container):
        try:
            _remove_owned(runner, ["docker", "rm", "-f", container_id])
        except RuntimeRunError:
            failed = True
    try:
        networks = _run_docker(
            runner,
            [
                "docker",
                "network",
                "ls",
                "-q",
                "--filter",
                f"label=agentteam.run_id={run_id}",
            ],
            error="runtime cleanup failed",
        )
        owned_networks = networks.stdout.split()
    except RuntimeRunError:
        failed = True
        owned_networks = []
    for network_id in _unique_owned(owned_networks, network):
        try:
            _remove_owned(runner, ["docker", "network", "rm", network_id])
        except RuntimeRunError:
            failed = True
    if failed:
        raise RuntimeRunError("runtime cleanup failed")


def _unique_owned(listed: list[str], known: str) -> list[str]:
    owned = list(listed)
    if known not in owned:
        owned.append(known)
    return owned


def _remove_owned(runner: CommandRunner, command: list[str]) -> None:
    try:
        result = runner(command, timeout_s=60.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeRunError("runtime cleanup failed") from exc
    if result.returncode == 0:
        return
    if _already_gone(f"{result.stdout}\n{result.stderr}"):
        return
    raise RuntimeRunError("runtime cleanup failed")


def _already_gone(detail: str) -> bool:
    text = detail.lower()
    return (
        "no such container" in text
        or "no such network" in text
        or re.search(r"\b(container|network)\b.+\bnot found\b", text) is not None
    )


def _http_probe(host: str, port: int) -> dict[str, object]:
    expected = f"http://{host}:{port}/"
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect,
    )
    deadline = time.monotonic() + _PROBE_TIMEOUT_S
    last_status: int | None = None
    while time.monotonic() < deadline:
        try:
            with opener.open(expected, timeout=1) as response:
                final_url = response.geturl()
                status = int(response.status)
                body = response.read(_MAX_PROBE_BODY).decode("utf-8", "replace")
                if final_url != expected or not 200 <= status <= 299:
                    return {"ok": False, "status_code": status}
                return {"ok": True, "status_code": status, "body": body}
        except urllib.error.HTTPError as error:
            last_status = int(error.code)
            if 300 <= last_status <= 399:
                return {"ok": False, "status_code": last_status}
        except (urllib.error.URLError, TimeoutError, OSError):
            last_status = None
        time.sleep(0.2)
    result: dict[str, object] = {"ok": False}
    if last_status is not None:
        result["status_code"] = last_status
    return result


def _run_docker(
    runner: CommandRunner,
    command: list[str],
    *,
    error: str,
    timeout_s: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    try:
        result = runner(command, timeout_s=timeout_s)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeRunError(error) from exc
    if result.returncode != 0:
        raise RuntimeRunError(error)
    return result


def _docker(
    command: list[str], timeout_s: float = 60.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
