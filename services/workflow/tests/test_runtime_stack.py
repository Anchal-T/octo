import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from agentteam_common.cli import run_cli
from agentteam_common.detect_repo import detect_repository
from agentteam_common.manifest import compile_manifest
from agentteam_common.manifest_approval import ApprovalStore
from agentteam_common.runtime_run import RuntimeRunError
from agentteam_common.runtime_stack import (
    StackPlanError,
    compile_stack_plan,
    refuse_release_image_as_source_build,
    restore_database,
    snapshot_database,
    supervise_stack,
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


class StackDocker(FakeDocker):
    def _stdout_for(self, command: list[str]) -> str:
        if command[:2] == ["docker", "exec"] and "pg_dump" in command:
            return "-- seed dump\n"
        if command[:2] == ["docker", "exec"] and "pg_isready" in command:
            return "accepting connections\n"
        return super()._stdout_for(command)


def test_supervise_stack_builds_compose_source_and_snapshots_sqlite(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8080\n")
    (repo / "compose.yaml").write_text(
        "services:\n  web:\n    build: .\n  db:\n    image: postgres:16\n"
    )
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    docker = StackDocker()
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
    assert any(
        command[:3] == ["docker", "network", "create"] and "--internal" in command
        for command in docker.commands
    )
    assert all("-p" not in command for command in docker.commands if command[:2] == ["docker", "run"])


def test_supervise_stack_fails_closed_when_default_probe_fails(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8080\n")
    (repo / "compose.yaml").write_text(
        "services:\n  web:\n    build: .\n  db:\n    image: postgres:16\n"
    )
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    with pytest.raises(RuntimeRunError, match="probe"):
        supervise_stack(
            repo,
            app_id="demo",
            repo_id=5,
            digest=digest,
            approvals=approvals,
            docker_runner=StackDocker(),
        )


def test_snapshot_database_fails_closed_when_copy_fails(tmp_path):
    def runner(command, timeout_s=60.0):
        if command[:2] == ["docker", "cp"]:
            return subprocess.CompletedProcess(command, 1, "", "copy failed")
        return subprocess.CompletedProcess(command, 0, "", "")

    with pytest.raises(RuntimeRunError, match="snapshot"):
        snapshot_database(
            runner,
            engine="sqlite",
            container="db",
            snapshot_dir=tmp_path,
            run_id="run1",
        )


def test_restore_database_copies_snapshot_back_into_the_container(tmp_path):
    archive = tmp_path / "snap.db"
    archive.write_bytes(b"seed-v1")
    digest = hashlib.sha256(b"seed-v1").hexdigest()
    commands: list[list[str]] = []

    def runner(command, timeout_s=60.0):
        commands.append(list(command))
        return subprocess.CompletedProcess(command, 0, "", "")

    restored = restore_database(
        runner,
        engine="sqlite",
        container="db",
        snapshot={"archive": str(archive), "digest": digest},
    )
    assert restored["restored"] is True
    assert any(command[:2] == ["docker", "cp"] for command in commands)
    assert any("sqlite3" in " ".join(command) for command in commands)


def test_compose_plan_uses_container_port_not_published_host_port(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8000\n")
    (repo / "compose.yaml").write_text(
        "services:\n  web:\n    build: .\n    ports:\n      - '8081:8000'\n"
        "  db:\n    image: postgres:16\n    ports:\n      - '5433:5432'\n"
    )
    _commit(repo)
    approvals, digest, manifest = _approve(repo, tmp_path / "approvals")
    assert 8000 in manifest.ports
    assert 8081 not in manifest.ports
    plan = compile_stack_plan(
        repo, app_id="demo", repo_id=5, digest=digest, approvals=approvals
    )
    assert plan["container_port"] == 8000


def test_mysql_and_mariadb_are_rejected_at_plan_time(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8080\n")
    (repo / "compose.yaml").write_text(
        "services:\n  web:\n    build: .\n  db:\n    image: mysql:8\n"
    )
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    with pytest.raises(StackPlanError, match="mysql"):
        compile_stack_plan(
            repo, app_id="demo", repo_id=5, digest=digest, approvals=approvals
        )
    (repo / "compose.yaml").write_text(
        "services:\n  web:\n    build: .\n  db:\n    image: mariadb:11\n"
    )
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    with pytest.raises(StackPlanError, match="mysql"):
        compile_stack_plan(
            repo, app_id="demo", repo_id=5, digest=digest, approvals=approvals
        )


def test_python_package_without_entry_point_is_unsupported(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname = 'fixture'\n")
    _commit(repo)
    approvals, digest, manifest = _approve(repo, tmp_path / "approvals")
    assert manifest.recipe == "python"
    with pytest.raises(StackPlanError, match="entry point"):
        compile_stack_plan(
            repo, app_id="demo", repo_id=5, digest=digest, approvals=approvals
        )


def test_python_package_uses_real_entry_point_not_http_server(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname = 'fixture'\n")
    (repo / "app.py").write_text("print('ready')\n")
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    plan = compile_stack_plan(
        repo, app_id="demo", repo_id=5, digest=digest, approvals=approvals
    )
    assert plan["package_runtime"]["start_argv"] == ["python", "app.py"]
    assert "http.server" not in json.dumps(plan)


def test_node_package_with_dependencies_records_install_command(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text(
        json.dumps(
            {
                "name": "fixture",
                "scripts": {"start": "node server.js"},
                "dependencies": {"left-pad": "1.3.0"},
            }
        )
    )
    (repo / "server.js").write_text("require('http').createServer().listen(3000)\n")
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    plan = compile_stack_plan(
        repo, app_id="demo", repo_id=5, digest=digest, approvals=approvals
    )
    assert plan["package_runtime"]["install_argv"] == ["npm", "install", "--omit=dev"]


def test_supervise_stack_applies_compose_runtime_settings(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8000\n")
    (repo / "app.env").write_text("FROM_FILE=1\n")
    (repo / "compose.yaml").write_text(
        "services:\n"
        "  web:\n"
        "    build: .\n"
        "    command: ['python', 'app.py']\n"
        "    environment:\n"
        "      APP_ENV: test\n"
        "    env_file:\n"
        "      - app.env\n"
        "    ports:\n"
        "      - '8081:8000'\n"
        "  db:\n"
        "    image: postgres:16\n"
        "    environment:\n"
        "      POSTGRES_USER: octo\n"
        "      POSTGRES_PASSWORD: octo\n"
        "      POSTGRES_DB: octo\n"
    )
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    docker = StackDocker()
    probed: list[int] = []

    def probe(host, port):
        probed.append(port)
        return {"ok": True, "status_code": 200}

    result = supervise_stack(
        repo,
        app_id="demo",
        repo_id=5,
        digest=digest,
        approvals=approvals,
        docker_runner=docker,
        http_probe=probe,
    )
    assert result["container_port"] == 8000
    assert probed == [8000]
    app_run = next(
        command
        for command in docker.commands
        if command[:2] == ["docker", "run"] and "--memory" in command
    )
    db_run = next(
        command
        for command in docker.commands
        if command[:2] == ["docker", "run"] and "postgres:16" in command
    )
    assert "--network-alias" in app_run and "web" in app_run
    assert "APP_ENV=test" in app_run
    assert any(item.endswith("app.env") for item in app_run)
    assert app_run[-2:] == ["python", "app.py"]
    assert "--network-alias" in db_run and "db" in db_run
    assert "POSTGRES_USER=octo" in db_run


def test_directory_listing_probe_is_not_success(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8080\n")
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    with pytest.raises(RuntimeRunError, match="probe"):
        supervise_stack(
            repo,
            app_id="demo",
            repo_id=5,
            digest=digest,
            approvals=approvals,
            docker_runner=StackDocker(),
            http_probe=lambda host, port: {
                "ok": True,
                "status_code": 200,
                "body": "Directory listing for /",
            },
        )


def test_killed_stack_receipt_is_reconciled_before_the_next_start(tmp_path):
    from agentteam_common.runtime_state import write_receipt

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8080\n")
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    write_receipt(
        approvals.root / ".runtime",
        {
            "schema_version": 1,
            "app_id": "demo",
            "run_id": "leftover1",
            "container": "agentteam-leftover1",
            "network": "agentteam-leftover1",
            "database": "agentteam-db-leftover1",
            "status": "starting",
        },
    )
    docker = StackDocker()
    supervise_stack(
        repo,
        app_id="demo",
        repo_id=5,
        digest=digest,
        approvals=approvals,
        docker_runner=docker,
        http_probe=lambda host, port: {"ok": True, "status_code": 200},
    )
    assert ["docker", "rm", "-f", "agentteam-db-leftover1"] in docker.commands
    receipt = json.loads(
        (approvals.root / ".runtime" / "demo" / "leftover1.json").read_text()
    )
    assert receipt["status"] == "reconciled"


class InstallingDocker(StackDocker):
    """Does what npm does in the mounted folder, and keeps the order of commands."""

    def __call__(self, args, timeout_s=60.0):
        command = list(args)
        if "npm" in command:
            self.commands.append(command)
            tree = command[command.index("-v") + 1].removesuffix(":/app")
            Path(tree, "node_modules").mkdir()
            return subprocess.CompletedProcess(command, 0, "", "")
        return super().__call__(args, timeout_s=timeout_s)


def test_node_dependencies_are_installed_in_a_container_before_the_build(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GROQ_API_KEY", "example-key")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text(
        json.dumps(
            {
                "name": "fixture",
                "scripts": {"start": "node server.js"},
                "dependencies": {"left-pad": "1.3.0"},
            }
        )
    )
    (repo / "server.js").write_text("require('http').createServer().listen(8080)\n")
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    docker = InstallingDocker()
    supervise_stack(
        repo,
        app_id="demo",
        repo_id=5,
        digest=digest,
        approvals=approvals,
        docker_runner=docker,
        http_probe=lambda host, port: {"ok": True, "status_code": 200},
    )
    install = next(command for command in docker.commands if "npm" in command)
    build = next(c for c in docker.commands if c[:2] == ["docker", "build"])
    assert docker.commands.index(install) < docker.commands.index(build)
    assert install[-4:] == ["node:22-alpine", "npm", "install", "--omit=dev"]
    # An install script gets the app's folder and nothing of octo's.
    assert install.count("-v") == 1
    assert [install[i + 1] for i, item in enumerate(install) if item == "-e"] == [
        "HOME=/tmp"
    ]
    assert install[install.index("--cap-drop") + 1] == "ALL"
    assert docker.dockerfile_text is not None
    assert "http.server" not in docker.dockerfile_text


def test_compose_env_file_cannot_ask_for_a_variable_of_the_host(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\nEXPOSE 8000\n")
    (repo / "app.env").write_text("# settings\nMODE=demo\nGROQ_API_KEY\n")
    (repo / "compose.yaml").write_text(
        "services:\n  web:\n    build: .\n    env_file: app.env\n"
    )
    _commit(repo)
    approvals, digest, _manifest = _approve(repo, tmp_path / "approvals")
    docker = StackDocker()
    with pytest.raises(RuntimeRunError, match="variable of the host"):
        supervise_stack(
            repo,
            app_id="demo",
            repo_id=5,
            digest=digest,
            approvals=approvals,
            docker_runner=docker,
            http_probe=lambda host, port: {"ok": True, "status_code": 200},
        )
    assert not any("--env-file" in command for command in docker.commands)
