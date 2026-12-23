"""V4 live observation collector: bounded runtime signals into the collect contract.

Fakes stand in for Docker, HTTP, and process probes. Log text uses synthetic
markers only. The collector must not call a model.
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from agentteam_common.cli import run_cli
from agentteam_common.runtime_collector import (
    CollectorError,
    CollectRequest,
    RuntimeSnapshot,
    collect_runtime,
    docker_runtime_snapshot,
    redact_runtime_text,
)
from agentteam_contracts import ObservationCollectRequest

from services.memory.app import main as memory_main
from services.memory.app.namespace import NamespaceStore
from services.workflow.tests.test_observation_pipeline import (
    AUTH_MARKER,
    FORBIDDEN_MARKERS,
    SECRET_MARKER,
    assert_no_markers,
    collect,
    get_stored,
    memory_server,
    stored_files,
)

APP_ID = "demo-app"
REPO_ID = 11
SOURCE_SHA = "a" * 40
MANIFEST_DIGEST = "b" * 64
ENVIRONMENT_DESCRIPTOR = {"app_id": APP_ID, "profile": "synthetic-fixture-v1"}
ENVIRONMENT_DIGEST = sha256(
    json.dumps(ENVIRONMENT_DESCRIPTOR, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()
RUN_ID = "run-1"
COLLECTION_ID = "collection-1"
COLLECTED_AT = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
WARM_THRESHOLD_MS = 200
INTERVAL_S = 5.0


def anyio_backend():
    return "asyncio"


def _request(**overrides) -> CollectRequest:
    payload = {
        "app_id": APP_ID,
        "repo_id": REPO_ID,
        "source_sha": SOURCE_SHA,
        "manifest_digest": MANIFEST_DIGEST,
        "environment_digest": ENVIRONMENT_DIGEST,
        "run_id": RUN_ID,
        "collection_id": COLLECTION_ID,
        "container": "agentteam-run-1",
        "collection_interval_s": INTERVAL_S,
        "warm_threshold_ms": WARM_THRESHOLD_MS,
        "collected_at": COLLECTED_AT,
    }
    payload.update(overrides)
    return CollectRequest(**payload)


def _healthy_snapshot(**overrides) -> RuntimeSnapshot:
    payload = {
        "logs": "ready\nlistening on 8080\n",
        "process_event": "started",
        "exit_code": None,
        "health_ok": True,
        "http_samples": (
            {
                "probe_id": "home",
                "status_code": 200,
                "duration_ms": 40,
                "phase": "cold",
            },
            {
                "probe_id": "home",
                "status_code": 200,
                "duration_ms": 35,
                "phase": "warm",
            },
            {
                "probe_id": "home",
                "status_code": 200,
                "duration_ms": 32,
                "phase": "warm",
            },
        ),
        "blocked_externals": (),
        "component_id": "web",
        "health_probe_id": "readiness",
    }
    payload.update(overrides)
    return RuntimeSnapshot(**payload)


def _ids(result: dict[str, object]) -> None:
    assert result["app_id"] == APP_ID
    assert result["repo_id"] == REPO_ID
    assert result["source_sha"] == SOURCE_SHA
    assert result["environment_digest"] == ENVIRONMENT_DIGEST
    assert result["run_id"] == RUN_ID
    assert result["collection_id"] == COLLECTION_ID
    assert result["model_calls"] == 0


def _kinds(observations: list[dict[str, object]]) -> set[str]:
    return {str(item["kind"]) for item in observations}


def test_redact_runtime_text_strips_synthetic_secret_and_auth_header():
    raw = f"boot\nAuthorization: Bearer {AUTH_MARKER}\ntoken={SECRET_MARKER}\nready\n"
    redacted = redact_runtime_text(raw)
    assert AUTH_MARKER not in redacted
    assert SECRET_MARKER not in redacted
    assert "Authorization" not in redacted
    assert "ready" in redacted
    leaked = redact_runtime_text(
        '  Authorization: Basic abc\nCookie: session=hunter2\n'
        '{"password": "hunter2"}\nSECRET_KEY=abcd\n'
        "https://user:pass@example.test/x\n"
    )
    assert "hunter2" not in leaked
    assert "abcd" not in leaked
    assert "user:pass" not in leaked


def test_route_failure_yields_structured_http_evidence(tmp_path):
    snapshot = _healthy_snapshot(
        http_samples=(
            {
                "probe_id": "home",
                "status_code": 503,
                "duration_ms": 40,
                "phase": "cold",
            },
            {
                "probe_id": "home",
                "status_code": 503,
                "duration_ms": 38,
                "phase": "warm",
            },
        )
    )
    result = collect_runtime(
        _request(artifact_dir=tmp_path),
        snapshot=snapshot,
    )
    _ids(result)
    assert result["elapsed_s"] <= INTERVAL_S
    http = [item for item in result["observations"] if item["kind"] == "http"]
    assert http
    assert all(item["status_code"] == 503 for item in http)
    assert any(item["kind"] == "route_failure" for item in result["findings"])
    ObservationCollectRequest.model_validate(result["collect_request"])


def test_crash_yields_structured_process_evidence(tmp_path):
    snapshot = _healthy_snapshot(
        process_event="exited",
        exit_code=137,
        health_ok=False,
        http_samples=(
            {
                "probe_id": "home",
                "status_code": None,
                "duration_ms": 12,
                "phase": "cold",
            },
        ),
    )
    result = collect_runtime(_request(artifact_dir=tmp_path), snapshot=snapshot)
    _ids(result)
    process = next(item for item in result["observations"] if item["kind"] == "process")
    assert process["event"] == "exited"
    assert process["exit_code"] == 137
    assert process["component_id"] == "web"
    assert any(item["kind"] == "crash" for item in result["findings"])


def test_health_failure_yields_structured_health_evidence(tmp_path):
    snapshot = _healthy_snapshot(health_ok=False)
    result = collect_runtime(_request(artifact_dir=tmp_path), snapshot=snapshot)
    _ids(result)
    health = next(item for item in result["observations"] if item["kind"] == "health")
    assert health["healthy"] is False
    assert health["probe_id"] == "readiness"
    assert any(item["kind"] == "health_failure" for item in result["findings"])


def test_replay_same_collection_id_does_not_duplicate_artifact(tmp_path):
    request = _request(artifact_dir=tmp_path)
    first = collect_runtime(request, snapshot=_healthy_snapshot())
    second = collect_runtime(request, snapshot=_healthy_snapshot())
    assert first["collection_id"] == second["collection_id"]
    artifacts = list(tmp_path.rglob("*.json"))
    assert len(artifacts) == 1
    stored = json.loads(artifacts[0].read_text())
    assert stored["collection_id"] == COLLECTION_ID
    assert stored["run_id"] == RUN_ID


def test_secrets_absent_from_payload_artifact_and_summary(tmp_path):
    snapshot = _healthy_snapshot(
        logs=(
            f"boot\nAuthorization: Bearer {AUTH_MARKER}\n"
            f"password={SECRET_MARKER}\nserving\n"
        )
    )
    result = collect_runtime(_request(artifact_dir=tmp_path), snapshot=snapshot)
    artifact_bytes = b"".join(
        path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()
    )
    assert_no_markers(
        result["collect_request"],
        result["observations"],
        result["summary"],
        result["findings"],
        artifact_bytes.decode(),
    )
    log = next(item for item in result["observations"] if item["kind"] == "log")
    assert SECRET_MARKER not in log["text"]
    assert AUTH_MARKER not in log["text"]
    summary_log = next(
        item for item in result["summary"]["observations"] if item["kind"] == "log"
    )
    assert summary_log["taint"] == 2
    assert "text" not in summary_log
    numeric = [
        item
        for item in result["summary"]["observations"]
        if item["kind"] in {"health", "process", "http", "external_blocked"}
    ]
    assert numeric
    assert all("kind" in item for item in numeric)
    http = next(item for item in numeric if item["kind"] == "http")
    assert "duration_ms" in http
    assert "status_code" in http


def test_repeated_slow_warm_responses_exceed_threshold(tmp_path):
    snapshot = _healthy_snapshot(
        http_samples=(
            {
                "probe_id": "home",
                "status_code": 200,
                "duration_ms": 40,
                "phase": "cold",
            },
            {
                "probe_id": "home",
                "status_code": 200,
                "duration_ms": WARM_THRESHOLD_MS + 50,
                "phase": "warm",
            },
            {
                "probe_id": "home",
                "status_code": 200,
                "duration_ms": WARM_THRESHOLD_MS + 80,
                "phase": "warm",
            },
        )
    )
    result = collect_runtime(_request(artifact_dir=tmp_path), snapshot=snapshot)
    performance = [item for item in result["findings"] if item["kind"] == "performance"]
    assert performance
    assert all(item["signal"] == "performance" for item in performance)
    assert not any(item["signal"] == "bug" for item in result["findings"])


def test_cold_start_delay_does_not_create_a_bug(tmp_path):
    snapshot = _healthy_snapshot(
        http_samples=(
            {
                "probe_id": "home",
                "status_code": 200,
                "duration_ms": WARM_THRESHOLD_MS + 400,
                "phase": "cold",
            },
            {
                "probe_id": "home",
                "status_code": 200,
                "duration_ms": 30,
                "phase": "warm",
            },
            {
                "probe_id": "home",
                "status_code": 200,
                "duration_ms": 28,
                "phase": "warm",
            },
        )
    )
    result = collect_runtime(_request(artifact_dir=tmp_path), snapshot=snapshot)
    assert not any(item["signal"] == "bug" for item in result["findings"])
    assert not any(item["kind"] == "performance" for item in result["findings"])
    cold = next(
        item
        for item in result["observations"]
        if item["kind"] == "http" and item["phase"] == "cold"
    )
    assert cold["duration_ms"] > WARM_THRESHOLD_MS


def test_blocked_external_requests_remain_environment_signals(tmp_path):
    snapshot = _healthy_snapshot(blocked_externals=("payments-outbound", "dns"))
    result = collect_runtime(_request(artifact_dir=tmp_path), snapshot=snapshot)
    blocked = [
        item for item in result["observations"] if item["kind"] == "external_blocked"
    ]
    assert {item["probe_id"] for item in blocked} == {"payments-outbound", "dns"}
    findings = [
        item for item in result["findings"] if item["kind"] == "external_blocked"
    ]
    assert findings
    assert all(item["signal"] == "environment" for item in findings)
    assert not any(item["signal"] == "bug" for item in result["findings"])


def test_collector_obeys_log_and_artifact_caps(tmp_path):
    oversized = ("line\n" * 2000) + SECRET_MARKER
    snapshot = _healthy_snapshot(logs=oversized)
    result = collect_runtime(
        _request(artifact_dir=tmp_path, max_log_chars=4096, max_artifact_bytes=8192),
        snapshot=snapshot,
    )
    log = next(item for item in result["observations"] if item["kind"] == "log")
    assert len(log["text"]) <= 4096
    assert SECRET_MARKER not in log["text"]
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert path.stat().st_size <= 8192
    ObservationCollectRequest.model_validate(result["collect_request"])
    assert len(result["observations"]) <= 64


def test_collector_rejects_more_than_contract_observation_cap(tmp_path):
    samples = tuple(
        {
            "probe_id": f"probe-{index}",
            "status_code": 200,
            "duration_ms": 10,
            "phase": "warm",
        }
        for index in range(70)
    )
    snapshot = _healthy_snapshot(http_samples=samples)
    with pytest.raises(CollectorError, match="observation cap"):
        collect_runtime(_request(artifact_dir=tmp_path), snapshot=snapshot)


def test_cli_collect_runtime_prints_redacted_summary(tmp_path, capsys):
    snapshot = _healthy_snapshot(
        logs=f"Authorization: Bearer {AUTH_MARKER}\n{SECRET_MARKER}\n"
    )
    code = run_cli(
        [
            "collect-runtime",
            "--app-id",
            APP_ID,
            "--repo-id",
            str(REPO_ID),
            "--source-sha",
            SOURCE_SHA,
            "--manifest-digest",
            MANIFEST_DIGEST,
            "--environment-digest",
            ENVIRONMENT_DIGEST,
            "--run-id",
            RUN_ID,
            "--collection-id",
            COLLECTION_ID,
            "--container",
            "agentteam-run-1",
            "--artifact-dir",
            str(tmp_path),
            "--warm-threshold-ms",
            str(WARM_THRESHOLD_MS),
            "--interval-s",
            str(INTERVAL_S),
        ],
        runtime_snapshot=snapshot,
    )
    assert code == 0
    captured = capsys.readouterr()
    printed = json.loads(captured.out)
    _ids(printed)
    assert_no_markers(printed, captured.err)
    for marker in FORBIDDEN_MARKERS:
        assert marker not in json.dumps(printed)


def test_docker_snapshot_reads_bounded_logs_and_inspect(monkeypatch):
    commands: list[list[str]] = []

    def runner(args, timeout_s=60.0):
        command = list(args)
        commands.append(command)
        if command[:2] == ["docker", "logs"]:
            return subprocess.CompletedProcess(
                command, 0, f"Authorization: Bearer {AUTH_MARKER}\nok\n", ""
            )
        if command[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps(
                    [
                        {
                            "State": {
                                "Status": "exited",
                                "ExitCode": 137,
                                "Running": False,
                            },
                            "RestartCount": 0,
                        }
                    ]
                ),
                "",
            )
        return subprocess.CompletedProcess(command, 0, "", "")

    snapshot = docker_runtime_snapshot(
        "agentteam-run-1",
        docker_runner=runner,
        http_probe=lambda host, port: {
            "ok": False,
            "status_code": 503,
            "duration_ms": 25,
        },
        health_probe=lambda host, port: {"ok": False},
        blocked_probe=lambda: ("ipv4",),
        container_port=8080,
        warm_samples=2,
    )
    assert snapshot.process_event == "exited"
    assert snapshot.exit_code == 137
    assert snapshot.health_ok is False
    assert AUTH_MARKER in snapshot.logs
    assert any(command[:2] == ["docker", "logs"] for command in commands)
    log_cmd = next(command for command in commands if command[:2] == ["docker", "logs"])
    assert "--tail" in log_cmd


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    root = tmp_path / "namespace"
    monkeypatch.setattr(memory_main, "namespace_store", NamespaceStore(root))
    return SimpleNamespace(root=root)


@pytest.mark.anyio
async def test_collector_payload_round_trips_through_collect_without_duplicating(
    pipeline, monkeypatch, tmp_path
):
    snapshot = _healthy_snapshot(
        logs=f"boot\nAuthorization: Bearer {AUTH_MARKER}\ntoken={SECRET_MARKER}\n",
        http_samples=(
            {
                "probe_id": "home",
                "status_code": 503,
                "duration_ms": 40,
                "phase": "warm",
            },
        ),
        health_ok=False,
        process_event="exited",
        exit_code=1,
        blocked_externals=("payments-outbound",),
    )
    result = collect_runtime(
        _request(artifact_dir=tmp_path / "artifacts"), snapshot=snapshot
    )
    payload = result["collect_request"]
    async with memory_server(monkeypatch):
        created = await collect(payload)
        replay = await collect(payload)
    assert created.status_code == replay.status_code == 201
    assert created.json()["id"] == replay.json()["id"]
    stored = (await get_stored(created.json()["id"])).json()
    assert stored["scope"] == {"app_id": APP_ID, "repo_id": REPO_ID}
    assert stored["source_sha"] == SOURCE_SHA
    assert stored["environment_digest"] == ENVIRONMENT_DIGEST
    assert stored["run_id"] == RUN_ID
    log = next(item for item in stored["observations"] if item["kind"] == "log")
    assert log["taint"] == 2
    assert "text" not in log
    numeric = [
        item
        for item in stored["observations"]
        if item["kind"] in {"health", "process", "http", "external_blocked"}
    ]
    assert {item["kind"] for item in numeric} == {
        "health",
        "process",
        "http",
        "external_blocked",
    }
    files = stored_files(pipeline.root)
    assert list(files) == [f"{created.json()['id']}.json"]
    artifact_text = "".join(
        path.read_text()
        for path in (tmp_path / "artifacts").rglob("*")
        if path.is_file()
    )
    assert_no_markers(created.text, stored, files, artifact_text, result["summary"])


def _docker_daemon_available() -> bool:
    try:
        completed = subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except FileNotFoundError:
        return False
    return completed.returncode == 0


@pytest.mark.skipif(
    not _docker_daemon_available(),
    reason="Docker daemon is required for live collector verification",
)
def test_live_collector_reads_fixture_container_logs(tmp_path):
    name = f"agentteam-collect-{sha256(str(tmp_path).encode()).hexdigest()[:12]}"
    subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)
    started = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--pull=never",
            "--name",
            name,
            "python:3.12-slim",
            "python",
            "-c",
            "print('fixture-ready', flush=True); import time; time.sleep(30)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        pytest.skip("python:3.12-slim is required for live collector verification")
    try:
        snapshot = None
        deadline = time.time() + 10
        while time.time() < deadline:
            snapshot = docker_runtime_snapshot(
                name,
                container_port=8080,
                warm_samples=1,
                http_probe=lambda host, port: {
                    "ok": False,
                    "status_code": None,
                    "duration_ms": 5,
                },
                health_probe=lambda host, port: {"ok": False},
                blocked_probe=lambda: (),
            )
            if "fixture-ready" in snapshot.logs:
                break
            time.sleep(0.2)
        assert snapshot is not None
        result = collect_runtime(
            _request(container=name, artifact_dir=tmp_path),
            snapshot=snapshot,
        )
        _ids(result)
        log = next(item for item in result["observations"] if item["kind"] == "log")
        assert "fixture-ready" in log["text"]
        process = next(
            item for item in result["observations"] if item["kind"] == "process"
        )
        assert process["event"] in {"started", "exited", "restarted"}
        assert result["elapsed_s"] <= INTERVAL_S
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)
