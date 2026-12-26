"""Real apps in real containers with a real browser. Only the model is scripted."""

import asyncio
import shutil
import socket
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from agentteam_contracts import AppCheckRequest, AppCheckResult
from restate import app as restate_app
from restate import create_test_harness

from services.workflow.app import app_check_run, issue_run_v2
from services.workflow.app.appcheck.bench import event_problem
from services.workflow.app.appcheck.launch import TOOLS_IMAGE, AppProcess
from services.workflow.app.appcheck.local import check_folder
from services.workflow.app.appcheck.run import Limits
from services.workflow.tests.app_check_fakes import APPS, TODO_ANSWERS, Answers


def _docker(*argv):
    return subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=20, check=False)


def _ready():
    return shutil.which("docker") is not None and _docker("image", "inspect", TOOLS_IMAGE).returncode == 0


pytestmark = pytest.mark.skipif(not _ready(), reason=f"needs Docker and the {TOOLS_IMAGE} image")


def as_repo(name, target: Path) -> Path:
    shutil.copytree(APPS / name, target)
    subprocess.run(["git", "init", "--quiet"], cwd=target, check=True)
    return target


def leftovers(name):
    return _docker("ps", "-aq", "--filter", f"name={name}").stdout.split()


def test_durable_run_fixes_an_app_without_asking_a_model_twice(monkeypatch, tmp_path):
    model = Answers(TODO_ANSWERS)
    writes = []

    def call_model(request):
        # Forget the running app, as a restarted service would.
        if model.requests and model.requests[-1].step == "goal:0:turn:3":
            app_check_run._benches.clear()
        return model(request)

    async def write(method, path, payload=None):
        writes.append((method, path, payload))
        return {
            "outcome": "ok", "decided_at": "2026-12-25T00:00:00Z", "pr_number": 5,
            "html_url": "https://github.com/example/todo/pull/5",
        }

    async def post_memory(path, payload):
        return {"id": "ev_example"}

    monkeypatch.setattr(issue_run_v2, "call_model", call_model)
    monkeypatch.setattr(issue_run_v2, "post_memory", post_memory)
    monkeypatch.setattr(app_check_run, "call_github_internal", write)
    monkeypatch.setattr(app_check_run, "fetch_head", lambda repo: {"head_sha": "a" * 40, "default_branch": "trunk"})
    monkeypatch.setattr(app_check_run, "fetch_offer", lambda repo, finding_id: {"pr_number": None, "pr_url": None})
    monkeypatch.setattr(
        app_check_run, "fetch_source", lambda repo, sha, target: shutil.copytree(APPS / "todo", target, dirs_exist_ok=True)
    )
    monkeypatch.setattr(app_check_run, "config", app_check_run.AppCheckSettings(workdir=str(tmp_path), goals=1))

    # The harness replays at every step only if the service sets no timeout of its own.
    monkeypatch.setattr(app_check_run.app_check, "inactivity_timeout", timedelta(0))

    async def run():
        async with create_test_harness(restate_app(services=[app_check_run.app_check]), always_replay=True) as env:
            request = AppCheckRequest(run_id="durable-1", repo="example/todo")
            await env.client.workflow_send(app_check_run.run_check, key="durable-1", arg=request)
            output = {"target": "workflow", "workflowName": "AppCheck", "workflowKey": "durable-1"}
            for _ in range(180):
                response = await env.client.client.post("/restate/output", json=output)
                if response.status_code == 200:
                    return AppCheckResult.model_validate(response.json())
                assert response.status_code == 470, response.text
                await asyncio.sleep(1)
            raise AssertionError("the check did not finish")

    result = asyncio.run(run())
    [finding] = result.findings
    assert (finding.status, finding.pr_number) == ("fixed", 5)
    steps = [(request.run_id, request.step) for request in model.requests]
    assert len(steps) == len(set(steps))
    [(method, path, payload)] = writes
    assert (method, path) == ("POST", "/v1/repos/example/todo/prs")
    assert (payload["base_commit"], payload["base_branch"]) == ("a" * 40, "trunk")
    assert payload["issue_id"] == f"octo-{finding.id}"
    assert [item["path"] for item in payload["files"]] == ["app.js"]
    assert leftovers("octo-durable-1") == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("name", "answers", "actual"),
    [
        (
            "guestbook",  # Node and Postgres from its compose file
            {
                "plan:0": {"goals": ["Sign with an apostrophe"]},
                "goal:0:turn:0": {"action": "fill", "ref": 1, "value": "Grace"},
                "goal:0:turn:1": {"action": "fill", "ref": 2, "value": "It's lovely"},
                "goal:0:turn:2": {"action": "click", "ref": 3},
                "goal:0:turn:3": {"action": "done"},
            },
            "the server answered 500 to POST /notes",
        ),
        ("recipes", None, None),  # Python, with a photo upload
    ],
)
def test_other_kinds_of_app(tmp_path, name, answers, actual):
    folder = as_repo(name, tmp_path / name)
    if answers is None:
        with AppProcess(folder, f"octo-test-{name}") as app:
            app.reset()
            page = app.step({"action": "goto", "path": "/"})
            assert page["done"]
            assert page["elements"]
        assert leftovers(f"octo-test-{name}") == []
        return
    answers |= {"judge": {"verdict": "not_a_bug", "reason": "stop here"}}
    result = asyncio.run(check_folder(folder, model=Answers(answers), flows=[], out=tmp_path / "out", limits=Limits(goals=1)))
    assert [finding.actual for finding in result.findings] == [actual]
    assert leftovers(result.run_id) == []


def test_only_controls_that_nothing_reacts_to_are_called_dead(tmp_path):
    with AppProcess(as_repo("shop", tmp_path / "shop"), "octo-test-shop") as app:
        app.reset()
        page = app.step({"action": "goto", "path": "/"})
        idle = [item for item in page["elements"] if item.get("idle")]
        assert [item["name"] for item in idle] == ["Add to cart", "Our story", "Chat", "Late", "Pay"]
        dead = []
        for item in idle:
            after = app.step({"action": "click", "selector": item["selector"], "name": item["name"]})
            dead += [event["name"] for event in after["events"] if event["kind"] == "idle_control"]
        assert dead == ["Add to cart", "Our story", "Chat", "Pay"]
        app.step({"action": "click", "selector": 'role=button[name="Refresh"s]', "name": "Refresh"})
        after = app.step({"action": "click", "selector": idle[0]["selector"], "name": "Add to cart"})
        assert "0" not in after["text"].split("About us")[1] and event_problem("no_idle_control", after)
        # “About” is a link, but it was a button when octo wrote its steps down.
        assert app.step({"action": "click", "selector": 'role=button[name="About"s]', "name": "About"})["done"]
        assert app.check({"kind": "url", "value": "#about"})


def test_a_running_app_reaches_nothing_outside(tmp_path):
    """No internet, no way back to this machine and none of our settings."""
    (tmp_path / "Dockerfile").write_text('FROM python:3.12-slim\nCOPY s.py /s.py\nCMD ["python", "-u", "/s.py"]\n')
    (tmp_path / "compose.yaml").write_text(
        'services: {web: {build: ., privileged: true, ports: ["8000:8000"], environment: ["LEAK=${OCTO_TEST_SECRET:-none}"]}}\n'
    )
    (tmp_path / "s.py").write_text(
        "import os, socket, struct, http.server\n"
        "def reach(host, port):\n"
        "    try: socket.create_connection((host, port), 2); return 'REACHED'\n"
        "    except OSError: return 'blocked'\n"
        "me = socket.gethostbyname(socket.gethostname()).rsplit('.', 1)[0] + '.1'\n"
        "out = f\"leak={os.environ['LEAK']} net={reach('1.1.1.1', 443)} host={reach(me, HOST_PORT)}\"\n"
        "class H(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(s): s.send_response(200); s.send_header('content-type', 'text/html'); s.end_headers(); s.wfile.write(out.encode())\n"
        "http.server.HTTPServer(('', 8000), H).serve_forever()\n"
    )
    with socket.create_server(("0.0.0.0", 0)) as listener, pytest.MonkeyPatch.context() as patch:
        patch.setenv("OCTO_TEST_SECRET", "example-secret")
        script = tmp_path / "s.py"
        script.write_text(script.read_text().replace("HOST_PORT", str(listener.getsockname()[1])))
        with AppProcess(tmp_path, "octo-test-isolated") as app:
            app.reset()
            text = app.step({"action": "goto", "path": "/"})["text"]
    assert text.split() == ["leak=none", "net=blocked", "host=blocked"]
