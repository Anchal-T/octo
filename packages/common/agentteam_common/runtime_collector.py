"""Collect bounded runtime observations from a supervised app or injected fakes.

The collector redacts secrets and auth headers before any persistence, then
emits a payload that matches the existing observation collect contract. It
makes zero model calls.

D7 recommendation (not an owner decision): performance findings need a warm
baseline. A delay that appears only on the cold sample is recorded as HTTP
timing and is not classified as a bug or as a performance finding.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agentteam_contracts import ObservationCollectRequest

from .atomic_write import canonical_json_bytes, publish_bytes_atomically
from .runtime_run import CommandRunner, _docker

_MAX_OBSERVATIONS = 64
_MAX_LOG_CHARS = 4096
_MAX_DURATION_MS = 3_600_000
_DEFAULT_LOG_TAIL = 200
_DEFAULT_ARTIFACT_BYTES = 65_536
_DEFAULT_WARM_SAMPLES = 2
_REDACTED = "[REDACTED]"

_AUTH_HEADER_RE = re.compile(
    r"(?im)^[ \t]*(?:authorization|proxy-authorization|cookie|set-cookie)\s*:.*$"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+\S+")
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(password|passwd|secret|secret_key|token|api[_-]?key|access[_-]?key)\s*[=:]\s*\S+"
)
_JSON_SECRET_RE = re.compile(
    r'(?i)("(?:password|passwd|secret|token|api[_-]?key|access[_-]?key)"\s*:\s*")([^"]*)(")'
)
_URL_CREDENTIAL_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")
_SYNTHETIC_MARKER_RE = re.compile(r"SYNTHETIC-(?:SECRET|AUTH)-[A-Za-z0-9]+")
_PROBE_IMAGE = "python:3.12-slim"
_EGRESS_PROBES = (
    (
        "ipv4",
        "import urllib.request; urllib.request.urlopen('http://1.1.1.1', timeout=2)",
    ),
    (
        "dns",
        "import socket; socket.getaddrinfo('example.com', 80)",
    ),
    (
        "ipv6",
        "import urllib.request; urllib.request.urlopen('http://[2606:4700:4700::1111]', timeout=2)",
    ),
)

HttpProbe = Callable[[str, int], dict[str, object]]
HealthProbe = Callable[[str, int], dict[str, object]]
BlockedProbe = Callable[[], Sequence[str]]


class CollectorError(ValueError):
    pass


@dataclass(frozen=True)
class CollectRequest:
    app_id: str
    repo_id: int
    source_sha: str
    manifest_digest: str
    environment_digest: str
    run_id: str
    collection_id: str
    container: str
    collection_interval_s: float = 30.0
    warm_threshold_ms: int = 500
    collected_at: datetime | None = None
    artifact_dir: Path | None = None
    max_log_chars: int = _MAX_LOG_CHARS
    max_artifact_bytes: int = _DEFAULT_ARTIFACT_BYTES
    producer: str = "collector"


@dataclass(frozen=True)
class RuntimeSnapshot:
    logs: str
    process_event: str
    exit_code: int | None
    health_ok: bool
    http_samples: tuple[dict[str, object], ...]
    blocked_externals: tuple[str, ...] = ()
    component_id: str = "web"
    health_probe_id: str = "readiness"


def redact_runtime_text(text: str) -> str:
    """Strip auth headers and secret assignments from runtime text."""
    redacted = _AUTH_HEADER_RE.sub(_REDACTED, text)
    redacted = _BEARER_RE.sub(_REDACTED, redacted)
    redacted = _SECRET_ASSIGN_RE.sub(rf"\1={_REDACTED}", redacted)
    redacted = _JSON_SECRET_RE.sub(rf"\1{_REDACTED}\3", redacted)
    redacted = _URL_CREDENTIAL_RE.sub(rf"\1{_REDACTED}@", redacted)
    redacted = _SYNTHETIC_MARKER_RE.sub(_REDACTED, redacted)
    return redacted


def collect_runtime(
    request: CollectRequest,
    *,
    snapshot: RuntimeSnapshot,
    clock: Callable[[], float] | None = None,
) -> dict[str, object]:
    """Gather one bounded collection and classify findings without a model."""
    now = clock or time.monotonic
    started = now()
    observations = _observations_from_snapshot(request, snapshot)
    if len(observations) > _MAX_OBSERVATIONS:
        raise CollectorError("observation cap exceeded")
    collected_at = request.collected_at or _replayed_collected_at(request) or datetime.now(UTC)
    if collected_at.tzinfo is None:
        raise CollectorError("collected_at must be timezone-aware")
    collect_request = {
        "schema_version": 1,
        "scope": {"app_id": request.app_id, "repo_id": request.repo_id},
        "source_sha": request.source_sha,
        "manifest_digest": request.manifest_digest,
        "environment_digest": request.environment_digest,
        "run_id": request.run_id,
        "producer": request.producer,
        "collection_id": request.collection_id,
        "collected_at": collected_at.astimezone(UTC).isoformat(),
        "observations": observations,
    }
    ObservationCollectRequest.model_validate(collect_request)
    findings = _classify_findings(request, snapshot, observations)
    summary = _model_ready_summary(request, collect_request, findings)
    elapsed_s = max(0.0, now() - started)
    result = {
        "schema_version": 1,
        "app_id": request.app_id,
        "repo_id": request.repo_id,
        "source_sha": request.source_sha,
        "manifest_digest": request.manifest_digest,
        "environment_digest": request.environment_digest,
        "run_id": request.run_id,
        "collection_id": request.collection_id,
        "producer": request.producer,
        "collected_at": collect_request["collected_at"],
        "collection_interval_s": request.collection_interval_s,
        "elapsed_s": elapsed_s,
        "observations": observations,
        "findings": findings,
        "summary": summary,
        "collect_request": collect_request,
        "model_calls": 0,
    }
    if request.artifact_dir is not None:
        _write_artifact(request, result)
    return result


def docker_runtime_snapshot(
    container: str,
    *,
    docker_runner: CommandRunner | None = None,
    http_probe: HttpProbe | None = None,
    health_probe: HealthProbe | None = None,
    blocked_probe: BlockedProbe | None = None,
    container_port: int = 8080,
    log_tail: int = _DEFAULT_LOG_TAIL,
    warm_samples: int = _DEFAULT_WARM_SAMPLES,
) -> RuntimeSnapshot:
    """Read bounded Docker logs, process state, probes, and blocked egress."""
    runner = docker_runner or _docker
    logs = _docker_logs(runner, container, log_tail=log_tail)
    process_event, exit_code = _docker_process(runner, container)
    probe = http_probe or (
        lambda host, port: _sidecar_timed_probe(runner, container, port)
    )
    health = health_probe or (
        lambda host, port: {
            "ok": bool(_sidecar_timed_probe(runner, container, port).get("ok"))
        }
    )
    samples = _http_samples(probe, container, container_port, warm_samples=warm_samples)
    health_result = health(container, container_port)
    blocked = tuple(
        blocked_probe()
        if blocked_probe is not None
        else _default_blocked_externals(runner, container)
    )
    return RuntimeSnapshot(
        logs=logs,
        process_event=process_event,
        exit_code=exit_code,
        health_ok=bool(health_result.get("ok")),
        http_samples=samples,
        blocked_externals=blocked,
    )


def _observations_from_snapshot(
    request: CollectRequest, snapshot: RuntimeSnapshot
) -> list[dict[str, object]]:
    observations: list[dict[str, object]] = [
        {
            "kind": "health",
            "probe_id": snapshot.health_probe_id,
            "healthy": snapshot.health_ok,
        },
        {
            "kind": "process",
            "component_id": snapshot.component_id,
            "event": snapshot.process_event,
            "exit_code": snapshot.exit_code,
        },
    ]
    for sample in snapshot.http_samples:
        observations.append(
            {
                "kind": "http",
                "probe_id": str(sample["probe_id"]),
                "status_code": sample.get("status_code"),
                "duration_ms": _clamp_duration(sample.get("duration_ms", 0)),
                "phase": sample["phase"],
            }
        )
    for probe_id in snapshot.blocked_externals:
        observations.append({"kind": "external_blocked", "probe_id": probe_id})
    log_text = _bounded_log(redact_runtime_text(snapshot.logs), request.max_log_chars)
    observations.append({"kind": "log", "text": log_text})
    return observations


def _classify_findings(
    request: CollectRequest,
    snapshot: RuntimeSnapshot,
    observations: list[dict[str, object]],
) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    if snapshot.process_event == "exited" and snapshot.exit_code not in {None, 0}:
        findings.append(
            {
                "kind": "crash",
                "signal": "bug",
                "component_id": snapshot.component_id,
                "exit_code": snapshot.exit_code,
            }
        )
    if not snapshot.health_ok:
        findings.append(
            {
                "kind": "health_failure",
                "signal": "bug",
                "probe_id": snapshot.health_probe_id,
            }
        )
    http_items = [item for item in observations if item["kind"] == "http"]
    if any(_is_route_failure(item) for item in http_items):
        findings.append(
            {
                "kind": "route_failure",
                "signal": "bug",
                "probe_id": next(
                    str(item["probe_id"])
                    for item in http_items
                    if _is_route_failure(item)
                ),
            }
        )
    warm_slow = [
        item
        for item in http_items
        if item.get("phase") == "warm"
        and isinstance(item.get("duration_ms"), int)
        and int(item["duration_ms"]) > request.warm_threshold_ms
    ]
    # Performance findings require repeated warm samples over the approved
    # threshold. A single cold-start delay is not a warm baseline.
    if len(warm_slow) >= 2:
        findings.append(
            {
                "kind": "performance",
                "signal": "performance",
                "probe_id": str(warm_slow[0]["probe_id"]),
                "warm_threshold_ms": request.warm_threshold_ms,
                "slow_warm_samples": len(warm_slow),
            }
        )
    for probe_id in snapshot.blocked_externals:
        findings.append(
            {
                "kind": "external_blocked",
                "signal": "environment",
                "probe_id": probe_id,
            }
        )
    return findings


def _model_ready_summary(
    request: CollectRequest,
    collect_request: dict[str, object],
    findings: list[dict[str, object]],
) -> dict[str, object]:
    safe_observations: list[dict[str, object]] = []
    for item in collect_request["observations"]:  # type: ignore[union-attr]
        if item["kind"] == "log":
            text = str(item.get("text", ""))
            safe_observations.append(
                {
                    "kind": "log",
                    "line_count": len(text.splitlines()),
                    "taint": 2,
                }
            )
        else:
            safe_observations.append(dict(item))
    return {
        "app_id": request.app_id,
        "repo_id": request.repo_id,
        "source_sha": request.source_sha,
        "environment_digest": request.environment_digest,
        "run_id": request.run_id,
        "collection_id": request.collection_id,
        "observations": safe_observations,
        "findings": findings,
        "model_calls": 0,
    }


def _write_artifact(request: CollectRequest, result: dict[str, object]) -> None:
    folder = request.artifact_dir
    if folder is None:
        return
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"{request.collection_id}.json"
    payload = {
        "app_id": result["app_id"],
        "repo_id": result["repo_id"],
        "source_sha": result["source_sha"],
        "environment_digest": result["environment_digest"],
        "run_id": result["run_id"],
        "collection_id": result["collection_id"],
        "collected_at": result["collected_at"],
        "summary": result["summary"],
        "findings": result["findings"],
        "collect_request": result["collect_request"],
        "model_calls": 0,
    }
    encoded = canonical_json_bytes(payload)
    if len(encoded) > request.max_artifact_bytes:
        payload["collect_request"] = {
            **result["collect_request"],  # type: ignore[arg-type]
            "observations": result["summary"]["observations"],  # type: ignore[index]
        }
        encoded = canonical_json_bytes(payload)
    if len(encoded) > request.max_artifact_bytes:
        raise CollectorError("artifact cap exceeded")
    if path.is_file():
        return
    publish_bytes_atomically(path, encoded)


def _replayed_collected_at(request: CollectRequest) -> datetime | None:
    folder = request.artifact_dir
    if folder is None:
        return None
    path = folder / f"{request.collection_id}.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        stamp = payload.get("collected_at")
        if not isinstance(stamp, str):
            return None
        parsed = datetime.fromisoformat(stamp)
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _bounded_log(text: str, max_chars: int) -> str:
    if max_chars < 1:
        raise CollectorError("log cap must be positive")
    if len(text) <= max_chars:
        return text
    return text[-max_chars:]


def _clamp_duration(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        return 0
    return max(0, min(value, _MAX_DURATION_MS))


def _is_route_failure(item: dict[str, object]) -> bool:
    status = item.get("status_code")
    return isinstance(status, int) and not 200 <= status <= 299


def _docker_logs(runner: CommandRunner, container: str, *, log_tail: int) -> str:
    try:
        result = runner(
            ["docker", "logs", "--tail", str(log_tail), container],
            timeout_s=15.0,
        )
    except (OSError, TimeoutError, ValueError) as error:
        raise CollectorError("runtime logs unavailable") from error
    return f"{result.stdout or ''}{result.stderr or ''}"


def _docker_process(runner: CommandRunner, container: str) -> tuple[str, int | None]:
    try:
        result = runner(["docker", "inspect", container], timeout_s=15.0)
    except (OSError, TimeoutError, ValueError) as error:
        raise CollectorError("runtime inspect failed") from error
    try:
        payload = json.loads(result.stdout)[0]
        state = payload["State"]
        status = str(state.get("Status", ""))
        exit_code = state.get("ExitCode")
        restarts = int(payload.get("RestartCount") or 0)
    except (TypeError, ValueError, KeyError, IndexError) as error:
        raise CollectorError("runtime inspect failed") from error
    if status == "exited":
        code = exit_code if isinstance(exit_code, int) else None
        return "exited", code
    if status == "restarting" or restarts > 0:
        return "restarted", None
    return "started", None


def _http_samples(
    probe: HttpProbe,
    container: str,
    container_port: int,
    *,
    warm_samples: int,
) -> tuple[dict[str, object], ...]:
    samples: list[dict[str, object]] = []
    total = 1 + max(0, warm_samples)
    for index in range(total):
        started = time.monotonic()
        result = probe(container, container_port)
        measured = int((time.monotonic() - started) * 1000)
        duration = result.get("duration_ms", measured)
        samples.append(
            {
                "probe_id": "home",
                "status_code": result.get("status_code"),
                "duration_ms": _clamp_duration(duration),
                "phase": "cold" if index == 0 else "warm",
            }
        )
    return tuple(samples)


def _sidecar_timed_probe(
    runner: CommandRunner, container: str, port: int
) -> dict[str, object]:
    script = (
        "import json,time,urllib.error,urllib.request\n"
        "started=time.monotonic()\n"
        "status=None\n"
        "ok=False\n"
        "try:\n"
        f"    r=urllib.request.urlopen('http://127.0.0.1:{port}/', timeout=2)\n"
        "    status=r.status\n"
        "    ok=200<=status<=299\n"
        "except urllib.error.HTTPError as error:\n"
        "    status=error.code\n"
        "except Exception:\n"
        "    status=None\n"
        "print(json.dumps({'ok': ok, 'status_code': status, "
        "'duration_ms': int((time.monotonic()-started)*1000)}))\n"
    )
    started = time.monotonic()
    try:
        result = runner(
            [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--network",
                f"container:{container}",
                _PROBE_IMAGE,
                "python",
                "-c",
                script,
            ],
            timeout_s=15.0,
        )
    except (OSError, TimeoutError, ValueError):
        return {
            "ok": False,
            "status_code": None,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    if result.returncode == 0:
        try:
            payload = json.loads(result.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            payload = None
        if isinstance(payload, dict):
            return payload
    return {
        "ok": False,
        "status_code": None,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


def _default_blocked_externals(
    runner: CommandRunner, container: str
) -> tuple[str, ...]:
    blocked: list[str] = []
    for name, script in _EGRESS_PROBES:
        try:
            result = runner(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--pull=never",
                    "--network",
                    f"container:{container}",
                    _PROBE_IMAGE,
                    "python",
                    "-c",
                    script,
                ],
                timeout_s=10.0,
            )
        except (OSError, TimeoutError, ValueError):
            blocked.append(name)
            continue
        if result.returncode != 0:
            blocked.append(name)
    return tuple(blocked)
