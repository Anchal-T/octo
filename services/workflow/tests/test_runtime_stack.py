import json
from pathlib import Path

import pytest
from agentteam_common.cli import run_cli
from agentteam_common.detect_repo import detect_repository
from agentteam_common.manifest import compile_manifest
from agentteam_common.manifest_approval import ApprovalStore
from agentteam_common.runtime_stack import (
    StackPlanError,
    compile_stack_plan,
    refuse_release_image_as_source_build,
)

from services.workflow.tests.test_onboard import _commit
from services.workflow.tests.test_runtime_run import FakeDocker


def _approve(repo: Path, store: Path, app_id: str = "demo"):
    approvals = ApprovalStore(store)
    manifest = compile_manifest(detect_repository(repo), app_id=app_id, repo_id=5)
    digest = approvals.stage(manifest)
    approvals.approve(app_id, digest)
    return approvals, digest, manifest


def test_image_only_compose_is_not_accepted_as_a_source_build(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM python:3.12\nEXPOSE 8080\n")
    (repo / "compose.yaml").write_text(
        "services:\n  web:\n    image: example/app:latest\n"
    )
    _commit(repo)
    with pytest.raises(StackPlanError, match="published release image"):
        refuse_release_image_as_source_build(detect_repository(repo))


def test_compose_source_build_plan_records_dockerfile_not_release_image(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8080\n")
    (repo / "compose.yaml").write_text(
        "services:\n  web:\n    build: .\n    ports:\n      - '8080:8080'\n"
        "  db:\n    image: postgres:16\n"
    )
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    plan = compile_stack_plan(
        repo, app_id="demo", repo_id=5, digest=digest, approvals=approvals
    )
    assert plan["recipe"] == "compose"
    assert plan["source_build"] is True
    assert plan["dockerfile"] == "Dockerfile"
    assert plan["database"]["engine"] == "postgres"
    assert plan["release_image"] is None


def test_node_package_without_dockerfile_gets_generic_package_plan(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text(
        json.dumps({"name": "fixture", "scripts": {"start": "node server.js"}})
    )
    (repo / "server.js").write_text("require('http').createServer().listen(3000)\n")
    _commit(repo)
    approvals, digest, manifest = _approve(repo, tmp_path / "approvals")
    assert manifest.recipe == "node"
    plan = compile_stack_plan(
        repo, app_id="demo", repo_id=5, digest=digest, approvals=approvals
    )
    assert plan["recipe"] == "node"
    assert plan["package_runtime"]["start_argv"] == ["npm", "start"]
    assert "linkding" not in json.dumps(plan)


def test_supervise_stack_builds_compose_source_and_snapshots_sqlite(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8080\n")
    (repo / "compose.yaml").write_text(
        "services:\n  web:\n    build: .\n  db:\n    image: postgres:16\n"
    )
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    docker = FakeDocker()
    assert (
        run_cli(
            [
                "supervise-stack",
                str(repo),
                "--store",
                str(approvals.root),
                "--app-id",
                "demo",
                "--repo-id",
                "5",
                "--digest",
                digest,
            ],
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["source_build"] is True
    assert result["database"]["engine"] == "postgres"
    assert result["database"]["snapshot_kind"] in {"pg_dump", "sqlite-backup"}
    assert any(command[:2] == ["docker", "build"] for command in docker.commands)
