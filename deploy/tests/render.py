"""Render Compose files to JSON for the deploy tests.

`docker compose config` needs the Compose CLI but not a running daemon.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1]

needs_compose = pytest.mark.skipif(
    shutil.which("docker") is None
    or subprocess.run(
        ["docker", "compose", "version"], capture_output=True, check=False
    ).returncode
    != 0,
    reason="needs the docker compose CLI",
)


def render(*files, profiles=(), env=None, raw=False):
    argv = ["docker", "compose", "--project-directory", str(DEPLOY), "-p", "lean-test"]
    for name in files:
        argv += ["-f", str(DEPLOY / name)]
    for profile in profiles:
        argv += ["--profile", profile]
    argv += ["config", "--format", "json"] + (["--no-interpolate"] if raw else [])
    result = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        check=False,
        # Nothing from the developer's shell or .env may leak into the comparison.
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": "/tmp", **(env or {})},
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]
