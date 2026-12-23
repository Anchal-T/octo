"""Live V3 kill/restore checks. Skipped when Docker is unavailable."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest
from agentteam_common.cli import run_cli
from agentteam_common.detect_repo import detect_repository
from agentteam_common.manifest import compile_manifest
from agentteam_common.manifest_approval import ApprovalStore
from agentteam_common.runtime_supervisor import restore_snapshot

from services.workflow.tests.test_onboard import _commit
from services.workflow.tests.test_runtime_supervisor import _supervise_args


def _docker_ok() -> bool:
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


pytestmark = pytest.mark.skipif(not _docker_ok(), reason="Docker daemon required")


def _fixture_repo(tmp_path: Path) -> tuple[Path, ApprovalStore, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "server.py").write_text(
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "from pathlib import Path\n"
        "DATA = Path('/tmp/fixture.db')\n"
        "if not DATA.exists():\n"
        "    DATA.write_text('seed-v1')\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        body = DATA.read_text().encode()\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Length', str(len(body)))\n"
        "        self.end_headers()\n"
        "        self.wfile.write(body)\n"
        "    def log_message(self, *_args):\n"
        "        return\n"
        "HTTPServer(('0.0.0.0', 8080), Handler).serve_forever()\n"
    )
    (repo / "Dockerfile").write_text(
        "FROM python:3.12-slim\nWORKDIR /app\nCOPY server.py .\n"
        "EXPOSE 8080\nCMD [\"python\", \"server.py\"]\n"
    )
    _commit(repo)
    approvals = ApprovalStore(tmp_path / "approvals")
    digest = approvals.stage(
        compile_manifest(detect_repository(repo), app_id="demo", repo_id=5)
    )
    approvals.approve("demo", digest)
    return repo, approvals, digest


def test_live_snapshot_restore_recovers_fixture_data(tmp_path, capsys):
    repo, approvals, digest = _fixture_repo(tmp_path)
    snapshot_dir = tmp_path / "snaps"
    assert (
        run_cli(
            _supervise_args(
                repo, approvals, digest, "--snapshot-dir", str(snapshot_dir)
            )
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    snapshot = result["snapshot"]
    restored = restore_snapshot(snapshot)
    assert restored["restored"] is True
    assert restored["digest"] == snapshot["digest"]
    imported = restored.get("imported_image")
    assert imported
    name = "agentteam-restore-check"
    subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)
    started = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            imported,
            "python",
            "-c",
            "from pathlib import Path; print(Path('/tmp/fixture.db').read_text())",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        assert started.returncode == 0
        time.sleep(0.5)
        logs = subprocess.run(
            ["docker", "logs", name], capture_output=True, text=True, check=False
        )
        assert "seed-v1" in logs.stdout
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)


def test_live_controller_sigkill_leaves_stack_that_reconcile_removes(tmp_path):
    repo, approvals, digest = _fixture_repo(tmp_path)
    env = os.environ.copy()
    proc = subprocess.Popen(
        [
            "uv",
            "run",
            "agentteam",
            "supervise-runtime",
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
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd="/agent/repos/octo",
    )
    deadline = time.time() + 40
    leftover = ""
    while time.time() < deadline:
        listed = subprocess.run(
            ["docker", "ps", "-q", "--filter", "label=agentteam.app_id=demo"],
            capture_output=True,
            text=True,
            check=False,
        )
        leftover = listed.stdout.strip()
        if leftover:
            break
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    if not leftover:
        proc.kill()
        pytest.skip("controller finished before a live stack could be killed")
    proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=10)
    still = subprocess.run(
        ["docker", "ps", "-aq", "--filter", "label=agentteam.app_id=demo"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert still.stdout.strip()
    assert (
        run_cli(
            [
                "reconcile-runtime",
                "--store",
                str(approvals.root),
                "--app-id",
                "demo",
            ]
        )
        == 0
    )
    after = subprocess.run(
        ["docker", "ps", "-aq", "--filter", "label=agentteam.app_id=demo"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert after.stdout.strip() == ""
