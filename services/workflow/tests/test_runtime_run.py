import json
import subprocess
from pathlib import Path

import pytest
from agentteam_common.cli import run_cli
from agentteam_common.detect_repo import detect_repository
from agentteam_common.manifest import compile_manifest
from agentteam_common.manifest_approval import ApprovalStore
from agentteam_common.runtime_state import write_receipt

from services.workflow.tests.test_onboard import _commit


def _approved_repo(tmp_path: Path, dockerfile: str = "FROM scratch\nEXPOSE 8080\n"):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text(dockerfile)
    _commit(repo)
    manifest = compile_manifest(detect_repository(repo), app_id="demo", repo_id=5)
    approvals = ApprovalStore(tmp_path / "approvals")
    digest = approvals.stage(manifest)
    approvals.approve("demo", digest)
    return repo, approvals, digest, manifest


def _run_args(repo: Path, approvals: ApprovalStore, digest: str) -> list[str]:
    return [
        "run-runtime",
        str(repo),
        "--store",
        str(approvals.root),
        "--app-id",
        "demo",
        "--repo-id",
        "5",
        "--digest",
        digest,
    ]


class FakeDocker:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.foreign_removed = False
        self.build_context: Path | None = None
        self.dockerfile_text: str | None = None

    def __call__(self, args, timeout_s=60.0):
        command = list(args)
        self.commands.append(command)
        stdout = self._stdout_for(command)
        return subprocess.CompletedProcess(command, 0, stdout, "")

    def _stdout_for(self, command: list[str]) -> str:
        if command[:2] == ["docker", "build"]:
            return self._build(command)
        if command[:3] == ["docker", "network", "create"]:
            return "net-demo\n"
        if command[:2] == ["docker", "run"]:
            return "ctr-demo\n"
        if command[:2] == ["docker", "port"]:
            return "127.0.0.1:18080\n"
        if command[:2] == ["docker", "inspect"]:
            return self._inspect()
        if command[:3] == ["docker", "ps", "-aq"]:
            return self._listed(command, owned="ctr-demo\n", foreign="ctr-demo\nforeign-ctr\n")
        if command[:3] == ["docker", "network", "ls"]:
            return self._listed(command, owned="net-demo\n", foreign="net-demo\nforeign-net\n")
        if (
            command[:3] == ["docker", "rm", "-f"] and "foreign-ctr" in command
        ) or (
            command[:3] == ["docker", "network", "rm"] and "foreign-net" in command
        ):
            self.foreign_removed = True
        return ""

    def _build(self, command: list[str]) -> str:
        context = Path(command[-1])
        dockerfile = Path(command[command.index("-f") + 1])
        self.build_context = context
        self.dockerfile_text = dockerfile.read_text()
        return "sha256:fixture-image\n"

    def _inspect(self) -> str:
        run = next(item for item in self.commands if item[:2] == ["docker", "run"])
        network = run[run.index("--network") + 1]
        return json.dumps(
            [
                {
                    "Id": "ctr-demo",
                    "HostConfig": {
                        "Privileged": False,
                        "NetworkMode": network,
                        "Binds": None,
                    },
                    "NetworkSettings": {"Networks": {network: {}}},
                    "Mounts": [],
                }
            ]
        )

    @staticmethod
    def _listed(command: list[str], *, owned: str, foreign: str) -> str:
        if any(item.startswith("label=agentteam.run_id=") for item in command):
            return owned
        return foreign


def test_run_runtime_refuses_unapproved_digest_before_docker(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    approvals.root.joinpath("demo", "approved.json").unlink()
    docker = FakeDocker()

    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert docker.commands == []
    assert "not approved" in capsys.readouterr().err


def test_run_runtime_builds_pinned_tree_probes_and_cleans_owned_resources(
    tmp_path, capsys
):
    repo, approvals, digest, manifest = _approved_repo(tmp_path)
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 9999\nWORKDIR /dirty\n")
    docker = FakeDocker()
    probes: list[tuple[str, int]] = []

    def probe(host: str, port: int) -> dict[str, object]:
        probes.append((host, port))
        return {"ok": True, "status_code": 200}

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=probe,
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["source_sha"] == manifest.source_sha
    assert result["manifest_digest"] == digest
    assert result["image_id"] == "sha256:fixture-image"
    assert result["container_id"] == "ctr-demo"
    assert result["host"] == "127.0.0.1"
    assert result["host_port"] == 18080
    assert result["container_port"] == 8080
    assert result["probe"] == {"ok": True, "status_code": 200}
    assert result["stopped"] is True
    assert "ready" not in result
    assert probes == [("127.0.0.1", 18080)]
    assert docker.dockerfile_text == "FROM scratch\nEXPOSE 8080\n"
    assert docker.build_context is not None
    assert docker.build_context != repo
    build = next(command for command in docker.commands if command[:2] == ["docker", "build"])
    assert "--network=none" in build
    assert "--pull=false" in build
    network = next(
        command for command in docker.commands if command[:3] == ["docker", "network", "create"]
    )
    run = next(command for command in docker.commands if command[:2] == ["docker", "run"])
    assert "--privileged" not in run
    assert run[run.index("--network") + 1] != "host"
    assert "--pull=never" in run
    assert "127.0.0.1::8080" in run
    assert "--memory" in run and "1g" in run
    assert "--pids-limit" in run and "256" in run
    assert any(item.startswith("agentteam.run_id=") for item in run)
    assert any(item.startswith("agentteam.run_id=") for item in network)
    assert ["docker", "rm", "-f", "ctr-demo"] in docker.commands
    assert ["docker", "network", "rm", "net-demo"] in docker.commands
    assert docker.foreign_removed is False
    rendered = json.dumps(result)
    assert "GROQ_API_KEY" not in rendered
    assert ".env" not in rendered


def test_run_runtime_fails_closed_when_inspect_reports_privileged(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = FakeDocker()
    original = docker.__call__

    def privileged(args, timeout_s=60.0):
        result = original(args, timeout_s=timeout_s)
        if list(args)[:2] == ["docker", "inspect"]:
            payload = json.loads(result.stdout)
            payload[0]["HostConfig"]["Privileged"] = True
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        return result

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=privileged,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 1
    )
    assert "isolation check failed" in capsys.readouterr().err
    assert ["docker", "rm", "-f", "ctr-demo"] in docker.commands


def test_run_runtime_cleans_owned_resources_after_probe_failure(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = FakeDocker()

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": False},
        )
        == 1
    )
    assert "runtime probe failed" in capsys.readouterr().err
    assert ["docker", "rm", "-f", "ctr-demo"] in docker.commands
    assert ["docker", "network", "rm", "net-demo"] in docker.commands


def test_run_runtime_requires_exactly_one_exposed_port(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path, dockerfile="FROM scratch\n"
    )
    docker = FakeDocker()

    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert docker.commands == []
    assert "exactly one exposed port" in capsys.readouterr().err


def test_run_runtime_ignores_symlinks_detection_already_skipped(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    (repo / "Dockerfile.link").symlink_to("Dockerfile")
    _commit(repo)
    manifest = compile_manifest(detect_repository(repo), app_id="demo", repo_id=5)
    digest = approvals.stage(manifest)
    approvals.approve("demo", digest)
    docker = FakeDocker()

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    assert docker.dockerfile_text == "FROM scratch\nEXPOSE 8080\n"
    assert json.loads(capsys.readouterr().out)["stopped"] is True


def test_run_runtime_refuses_unresolved_from_before_build(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path,
        dockerfile="ARG BASE=scratch\nFROM $BASE\nEXPOSE 8080\n",
    )
    docker = FakeDocker()

    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert not any(command[:2] == ["docker", "build"] for command in docker.commands)
    assert "literal cached image" in capsys.readouterr().err


def test_run_runtime_rejects_compose_before_docker(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8080\n")
    (repo / "compose.yaml").write_text("services: {}\n")
    _commit(repo)
    approvals = ApprovalStore(tmp_path / "approvals")
    digest = approvals.stage(
        compile_manifest(detect_repository(repo), app_id="demo", repo_id=5)
    )
    approvals.approve("demo", digest)
    docker = FakeDocker()

    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert docker.commands == []
    assert "compose" in capsys.readouterr().err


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


@pytest.mark.skipif(
    not _docker_daemon_available(),
    reason="Docker daemon is required for live runtime verification",
)
def test_live_run_runtime_serves_fixture_body(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "server.py").write_text(
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        body = b'fixture-ok'\n"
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
    approvals = ApprovalStore(tmp_path / "approvals")
    digest = approvals.stage(
        compile_manifest(detect_repository(repo), app_id="demo", repo_id=5)
    )
    approvals.approve("demo", digest)

    assert run_cli(_run_args(repo, approvals, digest)) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["probe"]["ok"] is True
    assert "fixture-ok" in str(result["probe"].get("body", ""))
    assert result["stopped"] is True


def test_run_runtime_refuses_start_after_approval_revoked_during_build(
    tmp_path, capsys
):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path, dockerfile="FROM python:3.12\nEXPOSE 8080\n"
    )

    class RevokeOnFirstDocker(FakeDocker):
        def __call__(self, args, timeout_s=60.0):
            if not self.commands:
                approvals.root.joinpath("demo", "approved.json").unlink()
            return super().__call__(args, timeout_s=timeout_s)

    docker = RevokeOnFirstDocker()
    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 1
    )
    assert not any(command[:2] == ["docker", "run"] for command in docker.commands)
    assert "not approved" in capsys.readouterr().err


def test_run_runtime_removes_owned_network_after_container_rm_fails(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)

    class FailContainerRm(FakeDocker):
        def __call__(self, args, timeout_s=60.0):
            result = super().__call__(args, timeout_s=timeout_s)
            if list(args)[:3] == ["docker", "rm", "-f"]:
                return subprocess.CompletedProcess(args, 1, "", "rm failed")
            return result

    docker = FailContainerRm()
    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 1
    )
    assert ["docker", "network", "rm", "net-demo"] in docker.commands
    assert "cleanup failed" in capsys.readouterr().err


def test_run_runtime_inspects_bom_prefixed_from_image(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path, dockerfile="\ufeffFROM python:3.12\nEXPOSE 8080\n"
    )
    docker = FakeDocker()

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    assert ["docker", "image", "inspect", "python:3.12"] in docker.commands
    assert json.loads(capsys.readouterr().out)["stopped"] is True


def test_run_runtime_refuses_platform_substitution_before_build(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path,
        dockerfile="FROM --platform=$TARGETPLATFORM python:3.12\nEXPOSE 8080\n",
    )
    docker = FakeDocker()

    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert not any(command[:2] == ["docker", "build"] for command in docker.commands)
    assert "literal cached image" in capsys.readouterr().err


def test_run_runtime_inspects_continued_from_image(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path, dockerfile="FROM \\\npython:3.12\nEXPOSE 8080\n"
    )
    docker = FakeDocker()

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    assert ["docker", "image", "inspect", "python:3.12"] in docker.commands
    assert json.loads(capsys.readouterr().out)["stopped"] is True


def _inspect_override(docker: FakeDocker, mutate):
    original = docker.__call__

    def wrapped(args, timeout_s=60.0):
        result = original(args, timeout_s=timeout_s)
        if list(args)[:2] == ["docker", "inspect"]:
            payload = json.loads(result.stdout)
            mutate(payload[0])
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        return result

    return wrapped


def test_run_runtime_fails_closed_when_privileged_is_missing(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = FakeDocker()

    def drop_privileged(payload):
        payload["HostConfig"].pop("Privileged", None)

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=_inspect_override(docker, drop_privileged),
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 1
    )
    assert "isolation check failed" in capsys.readouterr().err


def test_run_runtime_fails_closed_when_pid_mode_is_host(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = FakeDocker()

    def host_pid(payload):
        payload["HostConfig"]["PidMode"] = "host"

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=_inspect_override(docker, host_pid),
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 1
    )
    assert "isolation check failed" in capsys.readouterr().err


def test_run_runtime_fails_closed_when_devices_include_docker_socket(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = FakeDocker()

    def socket_device(payload):
        payload["HostConfig"]["Devices"] = [
            {
                "PathOnHost": "/var/run/docker.sock",
                "PathInContainer": "/var/run/docker.sock",
            }
        ]

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=_inspect_override(docker, socket_device),
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 1
    )
    assert "isolation check failed" in capsys.readouterr().err


def test_tab_separated_expose_is_detected_as_a_second_port(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path, dockerfile="FROM scratch\nEXPOSE 8080\nEXPOSE\t9090\n"
    )
    docker = FakeDocker()

    assert {port for port, _evidence in detect_repository(repo).ports} == {8080, 9090}
    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert docker.commands == []
    assert "exactly one exposed port" in capsys.readouterr().err


def test_comment_continuation_does_not_hide_from_image(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path, dockerfile="# hide \\\nFROM python:3.12\nEXPOSE 8080\n"
    )
    docker = FakeDocker()

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    assert ["docker", "image", "inspect", "python:3.12"] in docker.commands
    assert json.loads(capsys.readouterr().out)["stopped"] is True


def test_continued_and_ranged_expose_count_as_extra_ports(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path, dockerfile="FROM scratch\nEXPOSE 8080 \\\n9090\n"
    )
    docker = FakeDocker()
    assert {port for port, _evidence in detect_repository(repo).ports} == {8080, 9090}
    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert "exactly one exposed port" in capsys.readouterr().err

    ranged = tmp_path / "ranged"
    ranged.mkdir()
    repo, approvals, digest, _manifest = _approved_repo(
        ranged, dockerfile="FROM scratch\nEXPOSE 8080\nEXPOSE 9000-9001\n"
    )
    docker = FakeDocker()
    assert {port for port, _evidence in detect_repository(repo).ports} == {
        8080,
        9000,
        9001,
    }
    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert docker.commands == []


def test_bom_prefixed_expose_is_detected(tmp_path):
    repo, _approvals, _digest, _manifest = _approved_repo(
        tmp_path, dockerfile="\ufeffEXPOSE 8080\nFROM scratch\nEXPOSE 9090\n"
    )
    assert {port for port, _evidence in detect_repository(repo).ports} == {8080, 9090}


def test_run_runtime_rejects_non_localhost_secondary_port_bind(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)

    class DualPort(FakeDocker):
        def _stdout_for(self, command: list[str]) -> str:
            if command[:2] == ["docker", "port"]:
                return "127.0.0.1:18080\n0.0.0.0:18080\n"
            return super()._stdout_for(command)

    docker = DualPort()
    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 1
    )
    assert "localhost" in capsys.readouterr().err


def test_run_runtime_fails_closed_when_hostconfig_mounts_include_docker_socket(
    tmp_path, capsys
):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = FakeDocker()

    def socket_mount(payload):
        payload["HostConfig"]["Mounts"] = [
            {
                "Type": "bind",
                "Source": "/var/run/docker.sock",
                "Target": "/var/run/docker.sock",
            }
        ]

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=_inspect_override(docker, socket_mount),
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 1
    )
    assert "isolation check failed" in capsys.readouterr().err


def test_run_runtime_fails_closed_when_uts_mode_is_host(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = FakeDocker()

    def host_uts(payload):
        payload["HostConfig"]["UTSMode"] = "host"

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=_inspect_override(docker, host_uts),
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 1
    )
    assert "isolation check failed" in capsys.readouterr().err


def test_run_runtime_refuses_success_after_approval_revoked_during_probe(
    tmp_path, capsys
):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = FakeDocker()

    def probe(host: str, port: int) -> dict[str, object]:
        approvals.root.joinpath("demo", "approved.json").unlink()
        return {"ok": True, "status_code": 200}

    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=probe,
        )
        == 1
    )
    assert "not approved" in capsys.readouterr().err
    assert ["docker", "rm", "-f", "ctr-demo"] in docker.commands


def test_unresolved_expose_substitution_is_not_treated_as_one_port(tmp_path, capsys):
    repo, approvals, digest, manifest = _approved_repo(
        tmp_path,
        dockerfile="FROM scratch\nARG PORT=9090\nEXPOSE 8080\nEXPOSE $PORT\n",
    )
    docker = FakeDocker()

    assert "unresolved_expose" in manifest.conflicts
    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert docker.commands == []
    assert "conflict" in capsys.readouterr().err


def test_escape_directive_expose_continuation_counts_both_ports(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path,
        dockerfile="# escape=`\nFROM scratch\nEXPOSE 8080 `\n9090\n",
    )
    docker = FakeDocker()

    assert {port for port, _evidence in detect_repository(repo).ports} == {8080, 9090}
    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert docker.commands == []
    assert "exactly one exposed port" in capsys.readouterr().err


def test_cleanup_removes_known_names_when_label_listing_is_empty(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)

    class EmptyOwnedListing(FakeDocker):
        def _stdout_for(self, command: list[str]) -> str:
            if command[:3] == ["docker", "ps", "-aq"] or command[:3] == [
                "docker",
                "network",
                "ls",
            ]:
                return ""
            return super()._stdout_for(command)

    docker = EmptyOwnedListing()
    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    run = next(command for command in docker.commands if command[:2] == ["docker", "run"])
    network = next(
        command
        for command in docker.commands
        if command[:3] == ["docker", "network", "create"]
    )
    assert ["docker", "rm", "-f", run[run.index("--name") + 1]] in docker.commands
    assert ["docker", "network", "rm", network[-1]] in docker.commands
    assert json.loads(capsys.readouterr().out)["stopped"] is True


def test_cleanup_treats_docker_network_not_found_as_already_gone(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)

    class DesktopNetworkGone(FakeDocker):
        def __call__(self, args, timeout_s=60.0):
            command = list(args)
            result = super().__call__(args, timeout_s=timeout_s)
            if command[:3] == ["docker", "network", "rm"] and command[-1].startswith(
                "agentteam-"
            ):
                return subprocess.CompletedProcess(
                    command,
                    1,
                    "",
                    f"Error response from daemon: network {command[-1]} not found\n",
                )
            return result

    docker = DesktopNetworkGone()
    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["stopped"] is True


def test_cleanup_still_fails_when_network_rm_reports_active_endpoints(
    tmp_path, capsys
):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)

    class NetworkBusy(FakeDocker):
        def __call__(self, args, timeout_s=60.0):
            command = list(args)
            result = super().__call__(args, timeout_s=timeout_s)
            if command[:3] == ["docker", "network", "rm"]:
                return subprocess.CompletedProcess(
                    command,
                    1,
                    "",
                    "Error response from daemon: error while removing network: "
                    "network net-demo has active endpoints\n",
                )
            return result

    docker = NetworkBusy()
    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 1
    )
    assert "cleanup failed" in capsys.readouterr().err


def test_blank_continuation_and_split_image_token_are_parsed(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path, dockerfile="FROM \\\n\npython:3.12\nEXPOSE 8080\n"
    )
    docker = FakeDocker()
    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    assert ["docker", "image", "inspect", "python:3.12"] in docker.commands

    split = tmp_path / "split"
    split.mkdir()
    repo, approvals, digest, _manifest = _approved_repo(
        split, dockerfile="FROM python:3.12\\\n-slim\nEXPOSE 8080\n"
    )
    docker = FakeDocker()
    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    assert ["docker", "image", "inspect", "python:3.12-slim"] in docker.commands

    ports = tmp_path / "ports"
    ports.mkdir()
    repo, approvals, digest, _manifest = _approved_repo(
        ports, dockerfile="FROM scratch\nEXPOSE 8080 \\\n\n9090\n"
    )
    docker = FakeDocker()
    assert {port for port, _evidence in detect_repository(repo).ports} == {8080, 9090}
    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert "exactly one exposed port" in capsys.readouterr().err


def test_cleanup_treats_docker_not_found_as_already_gone(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)

    class GoneAfterLabeledRemoval(FakeDocker):
        def __init__(self) -> None:
            super().__init__()
            self.removed_containers: set[str] = set()
            self.removed_networks: set[str] = set()

        def __call__(self, args, timeout_s=60.0):
            command = list(args)
            if command[:3] == ["docker", "rm", "-f"]:
                target = command[3]
                self.commands.append(command)
                if target in self.removed_containers or target.startswith("agentteam-"):
                    return subprocess.CompletedProcess(
                        command,
                        1,
                        "",
                        f"Error response from daemon: No such container: {target}",
                    )
                self.removed_containers.add(target)
                self.removed_containers.add("agentteam-known")
                return subprocess.CompletedProcess(command, 0, "", "")
            if command[:3] == ["docker", "network", "rm"]:
                target = command[3]
                self.commands.append(command)
                if target in self.removed_networks or target.startswith("agentteam-"):
                    name = target if target.startswith("agentteam-") else "agentteam-gone"
                    return subprocess.CompletedProcess(
                        command,
                        1,
                        "",
                        f"Error response from daemon: network {name} not found",
                    )
                self.removed_networks.add(target)
                return subprocess.CompletedProcess(command, 0, "", "")
            return super().__call__(args, timeout_s=timeout_s)

    docker = GoneAfterLabeledRemoval()
    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["stopped"] is True


def test_heredoc_body_is_not_treated_as_from_or_expose(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(
        tmp_path,
        dockerfile=(
            "FROM python:3.12\n"
            "RUN <<EOF\n"
            "FROM scratch\n"
            "EXPOSE 9999\n"
            "EOF\n"
            "EXPOSE 8080\n"
        ),
    )
    docker = FakeDocker()
    assert {port for port, _evidence in detect_repository(repo).ports} == {8080}
    assert (
        run_cli(
            _run_args(repo, approvals, digest),
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    assert ["docker", "image", "inspect", "python:3.12"] in docker.commands
    assert ["docker", "image", "inspect", "scratch"] not in docker.commands


def test_reconcile_removes_leftover_owned_stack_and_leaves_foreign_app(
    tmp_path, capsys
):
    _repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    state_dir = approvals.root / ".runtime"
    write_receipt(
        state_dir,
        {
            "schema_version": 1,
            "app_id": "demo",
            "repo_id": 5,
            "manifest_digest": digest,
            "run_id": "leftover1",
            "container": "agentteam-leftover1",
            "network": "agentteam-leftover1",
            "status": "running",
        },
    )

    class LeftoverDocker(FakeDocker):
        def _stdout_for(self, command: list[str]) -> str:
            if command[:3] == ["docker", "ps", "-aq"]:
                if "label=agentteam.run_id=leftover1" in command:
                    return "ctr-leftover\n"
                return ""
            if command[:3] == ["docker", "network", "ls"]:
                if "label=agentteam.run_id=leftover1" in command:
                    return "net-leftover\n"
                return ""
            return super()._stdout_for(command)

        def __call__(self, args, timeout_s=60.0):
            command = list(args)
            if (
                command[:3] == ["docker", "rm", "-f"] and "foreign-ctr" in command
            ) or (
                command[:3] == ["docker", "network", "rm"] and "foreign-net" in command
            ):
                self.foreign_removed = True
            return super().__call__(args, timeout_s=timeout_s)

    docker = LeftoverDocker()
    assert (
        run_cli(
            [
                "reconcile-runtime",
                "--store",
                str(approvals.root),
                "--app-id",
                "demo",
            ],
            docker_runner=docker,
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result == {"app_id": "demo", "reconciled": ["leftover1"]}
    assert ["docker", "rm", "-f", "ctr-leftover"] in docker.commands
    assert ["docker", "network", "rm", "net-leftover"] in docker.commands
    assert docker.foreign_removed is False
    receipt = json.loads((state_dir / "demo" / "leftover1.json").read_text())
    assert receipt["status"] == "reconciled"
