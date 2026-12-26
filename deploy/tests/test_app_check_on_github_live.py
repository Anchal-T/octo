"""The command GitHub's machine runs, as its own process, with real Docker and a real browser.

Only GitHub and the model are stand-ins.
"""

import asyncio
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from hypercorn.asyncio import serve
from hypercorn.config import Config

from deploy.tests.test_app_check_on_github import CHECK, RUN, GithubWorld, identity
from services.workflow.app.appcheck.bench import make_repo
from services.workflow.app.appcheck.launch import TOOLS_IMAGE
from services.workflow.tests.app_check_fakes import APPS, TODO_ANSWERS


def _ready():
    return shutil.which("docker") is not None and subprocess.run(
        ["docker", "image", "inspect", TOOLS_IMAGE], capture_output=True, timeout=20, check=False
    ).returncode == 0


pytestmark = pytest.mark.skipif(not _ready(), reason=f"needs Docker and the {TOOLS_IMAGE} image")


@contextlib.contextmanager
def served(world, claims):
    """The backend and GitHub's token service on a real port."""
    outer = FastAPI()

    @outer.get("/identity")
    def token(audience: str):
        return {"value": identity(aud=audience, **claims)}

    outer.mount("/", world.app)
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    config = Config()
    config.bind = [f"127.0.0.1:{port}"]
    loop, stop = asyncio.new_event_loop(), asyncio.Event()
    server = threading.Thread(
        target=lambda: loop.run_until_complete(serve(outer, config, shutdown_trigger=stop.wait)), daemon=True
    )
    server.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        loop.call_soon_threadsafe(stop.set)
        server.join(20)


def run_the_command(world, folder, env, **claims):
    with served(world, claims) as address:
        return subprocess.run(
            [sys.executable, "-m", "services.workflow.app.appcheck.on_github", str(folder)],
            cwd=Path(__file__).parents[2], capture_output=True, text=True, timeout=400, check=False,
            env={
                **{name: os.environ[name] for name in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT") if name in os.environ},
                "OCTO_BACKEND": address, "ACTIONS_ID_TOKEN_REQUEST_URL": f"{address}/identity?v=1",
                "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "example-request-secret", **env,
            },
        )


def test_the_real_command_fixes_a_real_app(tmp_path):
    folder = tmp_path / "checkout"
    shutil.copytree(APPS / "todo", folder)
    head = make_repo(folder)
    world = GithubWorld(tmp_path, answers=TODO_ANSWERS)
    world.shop.refs["heads/main"] = head
    assert asyncio.run(world.website("POST")).status_code == 202

    done = run_the_command(world, folder, {"OCTO_RUN_ID": RUN})
    assert done.returncode == 0, done.stdout + done.stderr
    [pull] = world.shop.pulls.values()
    assert pull["draft"] is True
    state = asyncio.run(world.website("GET")).json()
    result = state["result"]
    # Real pictures of the real app, and the fixed one looks different.
    story = {item["kind"]: item for item in state["activity"]}
    assert all(item["has_picture"] for item in state["activity"] if item["kind"] == "step")
    before, after = (
        asyncio.run(world.website("GET", f"{CHECK}/pictures/{story[kind]['seq']}?run_id={RUN}")).content
        for kind in ("repeated", "fixed")
    )
    assert before.startswith(b"\xff\xd8\xff")
    assert after.startswith(b"\xff\xd8\xff")
    assert before != after
    if keep := os.environ.get("OCTO_KEEP_STORY"):  # example data for looking at the page
        folder = Path(keep)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "state.json").write_text(json.dumps(state))
        for item in state["activity"]:
            if item["has_picture"]:
                picture = asyncio.run(world.website("GET", f"{CHECK}/pictures/{item['seq']}?run_id={RUN}"))
                (folder / f"{item['seq']}.jpg").write_bytes(picture.content)
    assert [finding["status"] for finding in result["findings"]] == ["fixed"]
    assert "Finished to-dos" not in done.stdout + done.stderr
