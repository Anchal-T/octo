"""V7 findings: Workflow ingest -> Memory over real HTTP.

Exit checks:
1. Deduped occurrences and distinct defects.
2. External/auth/flaky exclusions vs local assertions under degraded-externals.
3. Regression, app isolation, crash-safe admission.
4. Maintenance queue without GitHub issues; mirroring off; daily caps.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from services.memory.app import main as memory_main
from services.memory.app.namespace import NamespaceStore
from services.workflow.app import main as workflow_main

WORKFLOW_APP = workflow_main.app
MEMORY_APP = memory_main.app
INGEST_PATH = "/v1/apps/findings/ingest"
QUEUE_PATH = "/v1/apps/tasks/queue"
RESOLVE_PATH = "/v1/apps/tasks/resolve"
LAUNCH_PATH = "/v1/apps/tasks/launch"
ALPHA_SCOPE = {"app_id": "demo-app", "repo_id": 11}
BETA_SCOPE = {"app_id": "other-app", "repo_id": 22}
ENV = "c" * 64
MANIFEST = "b" * 64


def anyio_backend():
    return "asyncio"


def defect_signal(occurrence_key, **overrides):
    payload = {
        "kind": "assertion",
        "occurrence_key": occurrence_key,
        "route": "/items/42/edit",
        "flow_id": "edit-item",
        "assertion": "saved title is visible",
        "error_code": "AssertionError",
        "status_code": 500,
        "top_frame": "app/views.py:save_item:42",
        "stack_signature": "app/views.py:save_item:42|app/main.py:handle:10",
        "reproduced": True,
        "fixture_id": "seed-v1",
    }
    payload.update(overrides)
    return payload


def ingest_payload(**overrides):
    payload = {
        "scope": dict(ALPHA_SCOPE),
        "source_sha": "a" * 40,
        "manifest_digest": MANIFEST,
        "environment_digest": ENV,
        "run_id": "run-1",
        "cycle_id": "cycle-1",
        "producer": "collector",
        "collection_id": "collection-1",
        "seen_at": "2026-12-23T10:00:00+00:00",
        "profile": "ready",
        "signals": [defect_signal("occ-1")],
    }
    payload.update(overrides)
    return payload


async def call_app(app, method, path, **kwargs):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.request(method, path, **kwargs)


async def ingest(payload):
    return await call_app(WORKFLOW_APP, "POST", INGEST_PATH, json=payload)


async def queue(scope=ALPHA_SCOPE):
    return await call_app(WORKFLOW_APP, "GET", QUEUE_PATH, params=scope)


async def resolve_task(task_id, scope=ALPHA_SCOPE):
    return await call_app(
        WORKFLOW_APP, "POST", RESOLVE_PATH, json={"scope": scope, "task_id": task_id}
    )


async def launch_task(task_id, scope=ALPHA_SCOPE):
    return await call_app(
        WORKFLOW_APP, "POST", LAUNCH_PATH, json={"scope": scope, "task_id": task_id}
    )


@asynccontextmanager
async def serve(app):
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=0, log_level="warning", access_log=False
        )
    )
    serve_task = asyncio.create_task(server.serve())
    try:
        for _ in range(500):
            if server.started:
                break
            await asyncio.sleep(0.01)
        else:
            raise RuntimeError("test server did not start")
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10)


@asynccontextmanager
async def memory_server(monkeypatch, app=MEMORY_APP):
    async with serve(app) as memory_url:
        monkeypatch.setattr(
            workflow_main,
            "settings",
            replace(workflow_main.settings, memory_url=memory_url),
        )
        yield memory_url


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    root = tmp_path / "namespace"
    monkeypatch.setattr(memory_main, "namespace_store", NamespaceStore(root))
    return SimpleNamespace(root=root)


def _forbid_models(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("V7 fingerprinting must not call a model")

    monkeypatch.setattr(workflow_main, "call_model", boom)


@pytest.mark.anyio
async def test_twenty_repetitions_create_one_task_and_twenty_receipts(
    pipeline, monkeypatch
):
    _forbid_models(monkeypatch)
    receipts = []
    async with memory_server(monkeypatch):
        for index in range(20):
            cycle = "cycle-1" if index < 10 else "cycle-2"
            response = await ingest(
                ingest_payload(
                    cycle_id=cycle,
                    run_id=f"run-{index}",
                    collection_id=f"collection-{index}",
                    source_sha=("a" if index < 10 else "b") * 40,
                    signals=[
                        defect_signal(
                            f"occ-{index}",
                            route=f"/items/{index + 1}/edit",
                        )
                    ],
                )
            )
            assert response.status_code == 201, response.text
            receipts.append(response.json()["items"][0])

        retried = await ingest(
            ingest_payload(
                cycle_id="cycle-2",
                run_id="run-19",
                collection_id="collection-19",
                source_sha="b" * 40,
                signals=[defect_signal("occ-19", route="/items/20/edit")],
            )
        )
        concurrent = await asyncio.gather(
            ingest(
                ingest_payload(
                    run_id="run-concurrent-a",
                    collection_id="collection-concurrent-a",
                    signals=[defect_signal("occ-concurrent-a")],
                )
            ),
            ingest(
                ingest_payload(
                    run_id="run-concurrent-b",
                    collection_id="collection-concurrent-b",
                    signals=[defect_signal("occ-concurrent-b")],
                )
            ),
        )
        queued = await queue()

    occurrence_ids = [item["occurrence_id"] for item in receipts]
    task_ids = {item["task_id"] for item in receipts}
    finding_ids = {item["finding_id"] for item in receipts}
    assert len(set(occurrence_ids)) == 20
    assert len(task_ids) == 1
    assert len(finding_ids) == 1
    assert retried.status_code == 201
    assert retried.json()["items"][0]["occurrence_id"] == occurrence_ids[-1]
    assert retried.json()["items"][0]["task_id"] == next(iter(task_ids))
    assert all(response.status_code == 201 for response in concurrent)
    concurrent_tasks = {response.json()["items"][0]["task_id"] for response in concurrent}
    assert concurrent_tasks == task_ids
    body = queued.json()
    active = [item for item in body["tasks"] if item["status"] == "queued"]
    assert len(active) == 1
    assert active[0]["occurrence_count"] == 22
    assert body["issue_writes"] == 0
    assert all(item["model_calls"] == 0 for item in receipts)


@pytest.mark.anyio
async def test_three_distinct_defects_create_three_tasks(pipeline, monkeypatch):
    _forbid_models(monkeypatch)
    signals = [
        defect_signal("occ-a", assertion="saved title is visible"),
        defect_signal(
            "occ-b",
            assertion="saved title is visible",
            top_frame="app/views.py:delete_item:9",
            stack_signature="app/views.py:delete_item:9",
        ),
        defect_signal("occ-c", status_code=503, error_code="HTTPError"),
    ]
    async with memory_server(monkeypatch):
        response = await ingest(ingest_payload(signals=signals))
        queued = await queue()

    assert response.status_code == 201
    items = response.json()["items"]
    assert len({item["task_id"] for item in items}) == 3
    assert len({item["fingerprint"] for item in items}) == 3
    assert len(queued.json()["tasks"]) == 3


@pytest.mark.anyio
async def test_excluded_signals_create_zero_auto_fix_tasks(pipeline, monkeypatch):
    _forbid_models(monkeypatch)
    excluded = [
        defect_signal("ext-1", kind="external_blocked", assertion="", reproduced=False),
        defect_signal("auth-1", kind="auth_wall", status_code=401, reproduced=False),
        defect_signal("flaky-1", kind="flaky", reproduced=False),
    ]
    async with memory_server(monkeypatch):
        blocked = await ingest(ingest_payload(signals=excluded))
        local = await ingest(
            ingest_payload(
                collection_id="collection-local",
                profile="degraded-externals",
                signals=[defect_signal("local-1")],
            )
        )
        queued = await queue()

    assert blocked.status_code == 201
    assert all(item["task_id"] is None for item in blocked.json()["items"])
    assert {item["admission"] for item in blocked.json()["items"]} == {"excluded"}
    assert local.status_code == 201
    assert local.json()["items"][0]["admission"] == "queued"
    assert local.json()["items"][0]["task_id"]
    tasks = queued.json()["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["task_id"] == local.json()["items"][0]["task_id"]


@pytest.mark.anyio
async def test_regression_isolation_and_crash_safe_launch(pipeline, monkeypatch):
    _forbid_models(monkeypatch)
    async with memory_server(monkeypatch):
        first = await ingest(ingest_payload())
        task_id = first.json()["items"][0]["task_id"]
        launched = await launch_task(task_id)
        relaunched = await launch_task(task_id)
        resolved = await resolve_task(task_id)
        recurrence = await ingest(
            ingest_payload(
                collection_id="collection-regress",
                run_id="run-regress",
                source_sha="d" * 40,
                signals=[defect_signal("occ-regress")],
            )
        )
        other_app = await ingest(
            ingest_payload(
                scope=dict(BETA_SCOPE),
                collection_id="collection-beta",
                signals=[defect_signal("occ-beta")],
            )
        )
        alpha_queue = await queue()
        beta_queue = await queue(BETA_SCOPE)

    assert launched.status_code == 201
    assert relaunched.status_code == 201
    assert launched.json()["launch_id"] == relaunched.json()["launch_id"]
    assert launched.json()["launch_count"] == 1
    assert relaunched.json()["launch_count"] == 1
    assert resolved.status_code == 200
    regression = recurrence.json()["items"][0]
    assert regression["admission"] == "regression"
    assert regression["task_id"] != task_id
    assert regression["regression_of"] == task_id
    assert other_app.json()["items"][0]["task_id"] != regression["task_id"]
    assert other_app.json()["items"][0]["finding_id"] != regression["finding_id"]
    assert len(alpha_queue.json()["tasks"]) == 1
    assert alpha_queue.json()["tasks"][0]["task_id"] == regression["task_id"]
    assert len(beta_queue.json()["tasks"]) == 1


@pytest.mark.anyio
async def test_internal_task_reaches_queue_without_issue_and_caps_defer(
    pipeline, monkeypatch
):
    _forbid_models(monkeypatch)
    github_calls = []

    original_client = httpx.AsyncClient

    class GuardedClient(original_client):
        async def request(self, method, url, *args, **kwargs):
            target = str(url)
            if "github" in target or "/issues" in target:
                github_calls.append((method, target))
                raise AssertionError("issue mirroring must stay disabled")
            return await super().request(method, url, *args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", GuardedClient)
    monkeypatch.setattr(workflow_main, "ISSUE_MIRRORING", False, raising=False)

    async with memory_server(monkeypatch):
        created = []
        for index in range(4):
            response = await ingest(
                ingest_payload(
                    collection_id=f"cap-{index}",
                    run_id=f"run-cap-{index}",
                    signals=[
                        defect_signal(
                            f"cap-{index}",
                            assertion=f"distinct assertion {index}",
                        )
                    ],
                )
            )
            assert response.status_code == 201, response.text
            created.append(response.json())
        queued = await queue()

    assert github_calls == []
    admissions = [item["items"][0]["admission"] for item in created]
    assert admissions.count("queued") == 3
    assert admissions.count("deferred") == 1
    deferred = next(
        item["items"][0] for item in created if item["items"][0]["admission"] == "deferred"
    )
    assert deferred["reason"] == "daily_task_cap"
    assert deferred["task_id"]
    body = queued.json()
    assert body["issue_writes"] == 0
    statuses = {item["status"] for item in body["tasks"]}
    assert statuses == {"queued", "deferred"}
    assert len(body["tasks"]) == 4
    visible_deferred = [item for item in body["tasks"] if item["status"] == "deferred"]
    assert visible_deferred[0]["deferred_reason"] == "daily_task_cap"
    assert all("issue_id" not in item or item.get("issue_id") in (None, "") for item in body["tasks"])
    assert created[0]["issue_writes"] == 0
    assert created[0]["model_calls"] == 0
