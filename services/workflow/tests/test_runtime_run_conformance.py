"""Trace conformance of run-runtime against the RuntimeRun protocol model.

These checks use the real Python runner and FakeDocker. They do not prove
Docker, Git, or the TLA+/Lean models. They only check that observed Python
traces stay inside the modeled control-flow invariants.
"""

import json

from agentteam_common.cli import run_cli

from services.workflow.tests.test_runtime_run import (
    FakeDocker,
    _approved_repo,
    _run_args,
)


def _docker_kinds(docker: FakeDocker) -> list[str]:
    kinds = []
    for command in docker.commands:
        if command[:3] == ["docker", "image", "inspect"]:
            kinds.append("inspect-image")
        elif command[:2] == ["docker", "build"]:
            kinds.append("build")
        elif command[:3] == ["docker", "network", "create"]:
            kinds.append("network")
        elif command[:2] == ["docker", "run"]:
            kinds.append("start")
        elif command[:2] == ["docker", "inspect"]:
            kinds.append("isolate")
        elif command[:2] == ["docker", "port"]:
            kinds.append("port")
        elif command[:3] == ["docker", "ps", "-aq"] or command[:3] == [
            "docker",
            "network",
            "ls",
        ]:
            kinds.append("cleanup-list")
        elif command[:3] == ["docker", "rm", "-f"] or command[:3] == [
            "docker",
            "network",
            "rm",
        ]:
            kinds.append("cleanup-rm")
    return kinds


def test_unapproved_trace_issues_no_docker_commands(tmp_path):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    approvals.root.joinpath("demo", "approved.json").unlink()
    docker = FakeDocker()

    assert run_cli(_run_args(repo, approvals, digest), docker_runner=docker) == 1
    assert docker.commands == []


def test_success_trace_matches_modeled_order_and_cleans_owned_only(tmp_path, capsys):
    repo, approvals, digest, _manifest = _approved_repo(tmp_path)
    docker = FakeDocker()
    probe_after_isolate = {"seen_isolate": False}

    def probe(host: str, port: int) -> dict[str, object]:
        probe_after_isolate["seen_isolate"] = any(
            command[:2] == ["docker", "inspect"] for command in docker.commands
        )
        assert host == "127.0.0.1"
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
    kinds = _docker_kinds(docker)
    assert kinds[:4] == ["build", "network", "start", "isolate"]
    assert "port" in kinds
    assert kinds.index("isolate") < kinds.index("port")
    assert probe_after_isolate["seen_isolate"] is True
    assert result["stopped"] is True
    assert "ready" not in result
    assert docker.foreign_removed is False
    assert ["docker", "rm", "-f", "ctr-demo"] in docker.commands
    assert ["docker", "network", "rm", "net-demo"] in docker.commands


def test_probe_failure_trace_still_cleans_owned_resources(tmp_path):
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
    kinds = _docker_kinds(docker)
    assert "isolate" in kinds
    assert "cleanup-rm" in kinds
    assert docker.foreign_removed is False
