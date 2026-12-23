import subprocess
from pathlib import Path

import pytest
from agentteam_common.runtime_stack import (
    kill_database,
    restore_database,
    snapshot_database,
)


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


def test_live_sqlite_backup_survives_database_kill(tmp_path):
    name = "agentteam-sqlite-live"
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
            "import sqlite3,time; from pathlib import Path; Path('/data').mkdir(exist_ok=True); c=sqlite3.connect('/data/app.db'); c.execute('create table t(v text)'); c.execute('insert into t values (\"seed-v1\")'); c.commit(); time.sleep(60)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        pytest.skip("python:3.12-slim is required")
    subprocess.run(["sleep", "1"], check=False)
    try:
        snapshot = snapshot_database(
            lambda command, timeout_s=60.0: subprocess.run(
                command, capture_output=True, text=True, timeout=timeout_s, check=False
            ),
            engine="sqlite",
            container=name,
            snapshot_dir=tmp_path,
            run_id="live1",
        )
        assert snapshot["kind"] == "sqlite-backup"
        kill_database(
            lambda command, timeout_s=60.0: subprocess.run(
                command, capture_output=True, text=True, timeout=timeout_s, check=False
            ),
            name,
        )
        gone = subprocess.run(
            ["docker", "inspect", name], capture_output=True, check=False
        )
        assert gone.returncode != 0
        restarted = subprocess.run(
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
                "import time; time.sleep(30)",
            ],
            capture_output=True,
            check=False,
        )
        assert restarted.returncode == 0
        restored = restore_database(
            lambda command, timeout_s=60.0: subprocess.run(
                command, capture_output=True, text=True, timeout=timeout_s, check=False
            ),
            engine="sqlite",
            container=name,
            snapshot=snapshot,
        )
        assert restored["restored"] is True
        assert restored["digest"] == snapshot["digest"]
        copied = subprocess.run(
            [
                "docker",
                "exec",
                name,
                "python",
                "-c",
                "import sqlite3; print(sqlite3.connect('/data/app.db').execute('select v from t').fetchone()[0])",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert copied.returncode == 0
        assert "seed-v1" in copied.stdout
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)


def test_live_postgres_dump_if_image_cached(tmp_path):
    inspect = subprocess.run(
        ["docker", "image", "inspect", "postgres:16"],
        capture_output=True,
        check=False,
    )
    if inspect.returncode != 0:
        pulled = subprocess.run(
            ["docker", "pull", "postgres:16"], capture_output=True, check=False
        )
        if pulled.returncode != 0:
            pytest.skip("postgres:16 image is not available")
    name = "agentteam-pg-live"
    subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)
    started = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "-e",
            "POSTGRES_USER=octo",
            "-e",
            "POSTGRES_PASSWORD=octo",
            "-e",
            "POSTGRES_DB=octo",
            "postgres:16",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert started.returncode == 0
    try:
        ready = False
        for _ in range(30):
            ping = subprocess.run(
                ["docker", "exec", name, "pg_isready", "-U", "octo"],
                capture_output=True,
                check=False,
            )
            if ping.returncode == 0:
                ready = True
                break
            subprocess.run(["sleep", "1"], check=False)
        assert ready
        subprocess.run(
            [
                "docker",
                "exec",
                name,
                "psql",
                "-U",
                "octo",
                "-d",
                "octo",
                "-c",
                "create table t(v text); insert into t values ('seed-v1');",
            ],
            check=True,
            capture_output=True,
        )
        snapshot = snapshot_database(
            lambda command, timeout_s=60.0: subprocess.run(
                command, capture_output=True, text=True, timeout=timeout_s, check=False
            ),
            engine="postgres",
            container=name,
            snapshot_dir=tmp_path,
            run_id="livepg",
        )
        assert snapshot["kind"] == "pg_dump"
        dump = Path(snapshot["archive"]).read_text(encoding="utf-8", errors="replace")
        assert "seed-v1" in dump
        kill_database(
            lambda command, timeout_s=60.0: subprocess.run(
                command, capture_output=True, text=True, timeout=timeout_s, check=False
            ),
            name,
        )
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True)
