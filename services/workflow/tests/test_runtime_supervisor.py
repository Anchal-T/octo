import hashlib
import json
import subprocess
import tarfile
from io import BytesIO
from pathlib import Path

import pytest
from agentteam_common.cli import run_cli
from agentteam_common.runtime_run import RuntimeRunError
from agentteam_common.runtime_supervisor import restore_snapshot

from services.workflow.tests.test_runtime_run import (
    FakeDocker,
    _approved_repo,
    _run_args,
)


def _supervise_args(repo, approvals, digest, *extra: str) -> list[str]:
    return [
        "supervise-runtime",
        *_run_args(repo, approvals, digest)[1:],
        *extra,
    ]


class SuperviseDocker(FakeDocker):
    def _stdout_for(self, command: list[str]) -> str:
        rendered = " ".join(command)
        if (
            command[:2] == ["docker", "run"]
            and "--network" in command
            and "python" in command
        ):
            if "1.1.1.1" in rendered or "example.com" in rendered or "2606:4700" in rendered:
                return ""
            return json.dumps(
                {"ok": True, "status_code": 200, "body": "fixture-ok"}
            )
        if command[:2] == ["docker", "export"]:
            archive = Path(command[command.index("-o") + 1])
            buffer = BytesIO()
            with tarfile.open(fileobj=buffer, mode="w") as tar:
                info = tarfile.TarInfo("fixture.txt")
                payload = b"seed-ok"
                info.size = len(payload)
                tar.addfile(info, BytesIO(payload))
            archive.write_bytes(buffer.getvalue())
            return ""
        return super()._stdout_for(command)

    def __call__(self, args, timeout_s=60.0):
        command = list(args)
        rendered = " ".join(command)
        if command[:2] == ["docker", "run"] and (
            "1.1.1.1" in rendered
            or "example.com" in rendered
            or "2606:4700" in rendered
        ):
            self.commands.append(command)
            return subprocess.CompletedProcess(command, 1, "", "Network is unreachable")
        return super().__call__(args, timeout_s=timeout_s)


def test_supervise_runtime_labels_ready_and_records_snapshot(tmp_path, capsys):
    repo, approvals, digest, manifest = _approved_repo(tmp_path)
    docker = SuperviseDocker()
    probes: list[tuple[str, int]] = []

    def probe(host: str, port: int) -> dict[str, object]:
        probes.append((host, port))
        return {"ok": True, "status_code": 200, "body": "fixture-ok"}

    assert (
        run_cli(
            _supervise_args(repo, approvals, digest, "--seed-argv", "true"),
            docker_runner=docker,
            http_probe=probe,
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["capability"]["label"] == "ready"
    assert result["source_sha"] == manifest.source_sha
    assert result["seeded"] is True
    assert result["snapshot"]["digest"]
    assert result["isolation"]["blocked"] is True
    assert result["stopped"] is True
    network = next(
        command
        for command in docker.commands
        if command[:3] == ["docker", "network", "create"]
    )
    assert "--internal" in network
    run = next(
        command
        for command in docker.commands
        if command[:2] == ["docker", "run"] and "-d" in command
    )
    assert "-p" not in run
    assert any(command[:2] == ["docker", "exec"] for command in docker.commands)
    assert probes == [(run[run.index("--name") + 1], 8080)]


def test_supervise_http_200_with_missing_secret_is_not_ready(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = SuperviseDocker()
    assert (
        run_cli(
            _supervise_args(
                repo, approvals, digest, "--require-secret", "API_TOKEN"
            ),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["capability"]["label"] == "needs-secret"
    assert result["probe"]["status_code"] == 200


def test_supervise_controlled_fixtures_cover_remaining_labels(tmp_path, capsys):
    cases = [
        (["--auth-wall"], "auth-wall", {"ok": True, "status_code": 200}),
        (
            ["--degraded-external", "bookmark-fetch"],
            "degraded-externals",
            {"ok": True, "status_code": 200},
        ),
        ([], "auth-wall", {"ok": False, "status_code": 401}),
    ]
    for index, (flags, expected, probe) in enumerate(cases):
        case_dir = tmp_path / f"case-{index}"
        case_dir.mkdir()
        repo, approvals, digest, _manifest = _approved_repo(case_dir)
        docker = SuperviseDocker()
        assert (
            run_cli(
                _supervise_args(repo, approvals, digest, *flags),
                docker_runner=docker,
                http_probe=lambda host, port, probe=probe: probe,
            )
            == 0
        )
        result = json.loads(capsys.readouterr().out)
        assert result["capability"]["label"] == expected

    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    repo = compose_dir / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8080\n")
    (repo / "compose.yaml").write_text("services: {}\n")
    from agentteam_common.detect_repo import detect_repository
    from agentteam_common.manifest import compile_manifest
    from agentteam_common.manifest_approval import ApprovalStore

    from services.workflow.tests.test_onboard import _commit

    _commit(repo)
    approvals = ApprovalStore(compose_dir / "approvals")
    digest = approvals.stage(
        compile_manifest(detect_repository(repo), app_id="demo", repo_id=5)
    )
    approvals.approve("demo", digest)
    docker = SuperviseDocker()
    assert (
        run_cli(
            _supervise_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["capability"]["label"] == "unsupported"
    assert docker.commands == []


def test_supervise_restarts_until_probe_succeeds(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = SuperviseDocker()
    attempts = {"count": 0}

    def probe(host: str, port: int) -> dict[str, object]:
        attempts["count"] += 1
        if attempts["count"] < 3:
            return {"ok": False, "status_code": 503}
        return {"ok": True, "status_code": 200}

    assert (
        run_cli(
            _supervise_args(repo, approvals, digest, "--restart-limit", "3"),
            docker_runner=docker,
            http_probe=probe,
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["restarts"] == 2
    assert result["capability"]["label"] == "ready"
    assert sum(1 for command in docker.commands if command[:2] == ["docker", "restart"]) == 2


def test_restore_snapshot_rejects_corrupt_or_missing_archive(tmp_path):
    missing = tmp_path / "missing.tar"
    with pytest.raises(RuntimeRunError, match="missing"):
        restore_snapshot({"archive": str(missing), "digest": "abc"})

    archive = tmp_path / "snap.tar"
    archive.write_bytes(b"not-a-tar")
    digest = hashlib.sha256(b"not-a-tar").hexdigest()
    with pytest.raises(RuntimeRunError, match="corrupt"):
        restore_snapshot({"archive": str(archive), "digest": digest})


def test_supervise_is_not_ready_when_isolation_is_not_blocked(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)

    class LeakyDocker(SuperviseDocker):
        def __call__(self, args, timeout_s=60.0):
            command = list(args)
            rendered = " ".join(command)
            if command[:2] == ["docker", "run"] and (
                "1.1.1.1" in rendered
                or "example.com" in rendered
                or "2606:4700" in rendered
            ):
                self.commands.append(command)
                return subprocess.CompletedProcess(command, 0, "", "")
            return super().__call__(args, timeout_s=timeout_s)

    assert (
        run_cli(
            _supervise_args(repo, approvals, digest),
            docker_runner=LeakyDocker(),
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["capability"]["label"] != "ready"
    assert result["isolation"]["blocked"] is False


@pytest.mark.parametrize(("exit_code", "answers"), [(125, True), (1, False)])
def test_isolation_is_not_proven_when_the_app_or_the_probe_did_not_run(
    exit_code, answers, monkeypatch
):
    from agentteam_common import runtime_supervisor

    monkeypatch.setattr(runtime_supervisor.time, "sleep", lambda _seconds: None)

    def runner(command, timeout_s=60.0):
        if "127.0.0.1" in " ".join(command):
            payload = {"ok": answers, "status_code": 200 if answers else 0}
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        return subprocess.CompletedProcess(command, exit_code, "", "")

    result = runtime_supervisor._probe_isolation(runner, "app", 8080)
    assert result["blocked"] is False


def test_cleanup_failed_receipts_are_reconciled(tmp_path):
    from agentteam_common.runtime_run import reconcile_owned_runtime
    from agentteam_common.runtime_state import write_receipt

    state_dir = tmp_path / "runtime"
    write_receipt(
        state_dir,
        {
            "schema_version": 1,
            "app_id": "demo",
            "run_id": "abc123",
            "container": "agentteam-abc123",
            "network": "agentteam-abc123",
            "status": "cleanup_failed",
        },
    )
    docker = FakeDocker()
    result = reconcile_owned_runtime(
        app_id="demo", state_dir=state_dir, docker_runner=docker
    )
    assert result["reconciled"] == ["abc123"]


def test_sidecar_probe_records_401_without_following_redirects():
    from agentteam_common.runtime_supervisor import _sidecar_probe

    def runner(command, timeout_s=60.0):
        script = command[-1]
        assert "HTTPError" in script
        assert "redirect" in script.lower() or "HTTPRedirectHandler" in script
        return subprocess.CompletedProcess(
            command,
            0,
            json.dumps({"ok": False, "status_code": 401, "body": ""}),
            "",
        )

    result = _sidecar_probe(runner, "ctr-demo", 8080)
    assert result["status_code"] == 401
    assert result["ok"] is False


def test_restore_snapshot_fails_closed_when_docker_import_fails(tmp_path):
    archive = tmp_path / "snap.tar"
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo("ok.txt")
        payload = b"ok"
        info.size = len(payload)
        tar.addfile(info, BytesIO(payload))
    archive.write_bytes(buffer.getvalue())
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()

    def fail_import(command, timeout_s=60.0):
        return subprocess.CompletedProcess(command, 1, "", "import failed")

    with pytest.raises(RuntimeRunError, match="restore failed"):
        restore_snapshot(
            {"archive": str(archive), "digest": digest},
            docker_runner=fail_import,
        )


def test_restore_snapshot_accepts_matching_digest(tmp_path, capsys):
    archive = tmp_path / "snap.tar"
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo("ok.txt")
        payload = b"ok"
        info.size = len(payload)
        tar.addfile(info, BytesIO(payload))
    archive.write_bytes(buffer.getvalue())
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert (
        run_cli(
            ["restore-snapshot", "--archive", str(archive), "--digest", digest]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["restored"] is True
    assert result["digest"] == digest


def _docker_daemon_available() -> bool:
    try:
        result = subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except FileNotFoundError:
        return False
    return result.returncode == 0


def test_live_supervise_blocks_egress_and_changes_image_with_source(tmp_path, capsys):
    if not _docker_daemon_available():
        import pytest

        pytest.skip("Docker daemon is required for live runtime verification")
    from agentteam_common.detect_repo import detect_repository
    from agentteam_common.manifest import compile_manifest
    from agentteam_common.manifest_approval import ApprovalStore

    from services.workflow.tests.test_onboard import _commit

    def build_repo(body: bytes) -> tuple[Path, ApprovalStore, str]:
        repo = tmp_path / body.decode()
        repo.mkdir()
        (repo / "server.py").write_text(
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            f"        body = {body!r}\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Length', str(len(body)))\n"
            "        self.end_headers()\n"
            "        self.wfile.write(body)\n"
            "    def log_message(self, *_args):\n"
            "        return\n"
            "HTTPServer(('0.0.0.0', 8080), Handler).serve_forever()\n"
        )
        (repo / "Dockerfile").write_text(
            "FROM python:3.12-slim\n"
            "WORKDIR /app\n"
            "COPY server.py .\n"
            "EXPOSE 8080\n"
            'CMD ["python", "server.py"]\n'
        )
        _commit(repo)
        approvals = ApprovalStore(tmp_path / f"approvals-{body.decode()}")
        digest = approvals.stage(
            compile_manifest(detect_repository(repo), app_id="demo", repo_id=5)
        )
        approvals.approve("demo", digest)
        return repo, approvals, digest

    repo, approvals, digest = build_repo(b"alpha")
    assert run_cli(_supervise_args(repo, approvals, digest)) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["capability"]["label"] == "ready"
    assert first["probe"]["ok"] is True
    assert "alpha" in str(first["probe"].get("body", ""))
    assert first["isolation"]["blocked"] is True
    assert first["isolation"]["local_ok"] is True
    assert first["snapshot"]["digest"]

    repo2, approvals2, digest2 = build_repo(b"bravo")
    assert run_cli(_supervise_args(repo2, approvals2, digest2)) == 0
    second = json.loads(capsys.readouterr().out)
    assert "bravo" in str(second["probe"].get("body", ""))
    assert second["image_id"] != first["image_id"]
