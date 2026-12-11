"""V4 observations: Workflow collect route -> Memory over real HTTP.

The Memory app is served by uvicorn on an ephemeral localhost port and the
Workflow route reaches it through the production ``post_memory`` transport
(``settings.memory_url``), so the lifespan-free production path, its error
mappings, and Memory's storage all run exactly as deployed. Log text in
fixtures is synthetic.
"""

import asyncio
import copy
import json
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response

from services.memory.app import main as memory_main
from services.memory.app.namespace import UNREADABLE_MESSAGE, NamespaceStore
from services.workflow.app import main as workflow_main

WORKFLOW_APP = workflow_main.app
MEMORY_APP = memory_main.app
COLLECT_PATH = workflow_main.COLLECT_PATH
MEMORY_OBSERVATIONS_PATH = memory_main.OBSERVATIONS_PATH
SECRET_MARKER = "SYNTHETIC-SECRET-9f27"
AUTH_MARKER = "SYNTHETIC-AUTH-71bc"
FORBIDDEN_MARKERS = (SECRET_MARKER, AUTH_MARKER, "Authorization")
ALPHA_SCOPE = {"app_id": "demo-app", "repo_id": 11}
BETA_SCOPE = {"app_id": "other-app", "repo_id": 22}
ENVIRONMENT_DESCRIPTOR = {"app_id": "demo-app", "profile": "synthetic-fixture-v1"}
ENVIRONMENT_DIGEST = sha256(
    json.dumps(ENVIRONMENT_DESCRIPTOR, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


def anyio_backend():
    return "asyncio"


def observation(kind, **fields):
    return {"kind": kind, **fields}


def raw_observations():
    return [
        observation("health", probe_id="readiness", healthy=False),
        observation("process", component_id="web", event="exited", exit_code=137),
        observation(
            "http", probe_id="home", status_code=503, duration_ms=1250, phase="warm"
        ),
        observation("external_blocked", probe_id="payments-outbound"),
        observation(
            "log",
            text=f"boot\nAuthorization: Bearer {AUTH_MARKER}\ntoken={SECRET_MARKER}",
        ),
    ]


def safe_observations():
    return [
        *raw_observations()[:-1],
        observation("log", line_count=3, taint=2),
    ]


def base_payload(**overrides):
    payload = {
        "scope": dict(ALPHA_SCOPE),
        "source_sha": "a" * 40,
        "manifest_digest": "b" * 64,
        "environment_digest": ENVIRONMENT_DIGEST,
        "run_id": "run-1",
        "producer": "supervisor",
        "collection_id": "collection-1",
        "collected_at": "2026-12-11T10:00:00+00:00",
        "observations": raw_observations(),
    }
    payload.update(overrides)
    return payload


async def call_app(app, method, path, **kwargs):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.request(method, path, **kwargs)


async def collect(payload):
    return await call_app(WORKFLOW_APP, "POST", COLLECT_PATH, json=payload)


async def get_stored(observation_id, scope=ALPHA_SCOPE):
    return await call_app(
        MEMORY_APP,
        "GET",
        f"{MEMORY_OBSERVATIONS_PATH}/{observation_id}",
        params=scope,
    )


def stored_files(root):
    return {path.name: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def assert_no_markers(*values):
    for value in values:
        for marker in FORBIDDEN_MARKERS:
            assert marker not in str(value)


@asynccontextmanager
async def serve(app) -> AsyncIterator[str]:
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
async def memory_server(monkeypatch, app=MEMORY_APP) -> AsyncIterator[str]:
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


@pytest.mark.anyio
async def test_collect_round_trip_stores_sanitized_batch_in_order(
    pipeline, monkeypatch
):
    async with memory_server(monkeypatch):
        created = await collect(base_payload())

    assert created.status_code == 201
    observation_id = created.json()["id"]
    assert observation_id.startswith("obs-")

    stored_response = await get_stored(observation_id)
    assert stored_response.status_code == 200
    stored = stored_response.json()
    assert stored["id"] == observation_id
    assert stored["scope"] == ALPHA_SCOPE
    assert stored["schema_version"] == 1
    assert stored["source_sha"] == "a" * 40
    assert stored["observations"] == safe_observations()

    files = stored_files(pipeline.root)
    assert list(files) == [f"{observation_id}.json"]
    assert_no_markers(created.text, stored_response.text, files)


@pytest.mark.anyio
async def test_collect_replay_same_sanitized_payload_returns_same_id(
    pipeline, monkeypatch
):
    async with memory_server(monkeypatch):
        created = await collect(base_payload())
        snapshot = stored_files(pipeline.root)

        changed_log_same_count = copy.deepcopy(base_payload())
        changed_log_same_count["observations"][-1] = observation(
            "log", text="restarted\nprevious request finished\ncredential=rotated-51d0"
        )
        equivalent_timestamp = base_payload(collected_at="2026-12-11T15:30:00+05:30")
        for replay_payload in (
            base_payload(),
            changed_log_same_count,
            equivalent_timestamp,
        ):
            replay = await collect(replay_payload)
            assert replay.status_code == 201
            assert replay.json()["id"] == created.json()["id"]

    assert stored_files(pipeline.root) == snapshot
    assert_no_markers(replay.text, snapshot)


@pytest.mark.anyio
async def test_collect_conflict_when_sanitized_payload_changes(pipeline, monkeypatch):
    async with memory_server(monkeypatch):
        created = await collect(base_payload())
        assert created.status_code == 201

        reordered = raw_observations()
        reordered[0], reordered[1] = reordered[1], reordered[0]
        changed_status = [
            {**item, "status_code": 200} if item["kind"] == "http" else item
            for item in raw_observations()
        ]
        variants = {
            "changed status_code": base_payload(observations=changed_status),
            "changed collected_at": base_payload(
                collected_at="2026-12-11T11:00:00+00:00"
            ),
            "changed source_sha": base_payload(source_sha="c" * 40),
            "changed manifest_digest": base_payload(manifest_digest="d" * 64),
            "changed environment_digest": base_payload(environment_digest="e" * 64),
            "reordered observations": base_payload(observations=reordered),
        }
        for variant_name, variant_payload in variants.items():
            conflict = await collect(variant_payload)
            assert conflict.status_code == 409, variant_name
            assert conflict.json() == {"detail": "observation collection conflict"}

        stored_response = await get_stored(created.json()["id"])
        assert stored_response.json()["observations"] == safe_observations()


@pytest.mark.anyio
async def test_collect_scope_isolation(pipeline, monkeypatch):
    async with memory_server(monkeypatch):
        alpha_created = await collect(base_payload())
        beta_created = await collect(base_payload(scope=dict(BETA_SCOPE)))

    assert alpha_created.status_code == beta_created.status_code == 201
    assert alpha_created.json()["id"] != beta_created.json()["id"]
    assert (await get_stored(alpha_created.json()["id"], BETA_SCOPE)).status_code == 404
    assert (await get_stored(beta_created.json()["id"], BETA_SCOPE)).status_code == 200


@pytest.mark.anyio
async def test_collect_concurrent_race_exactly_one_payload_wins(pipeline, monkeypatch):
    async with memory_server(monkeypatch):
        base = base_payload(collection_id="race-1")
        changed_status = [
            {**item, "status_code": 200} if item["kind"] == "http" else item
            for item in base["observations"]
        ]
        responses = await asyncio.gather(
            collect(base),
            collect({**base, "observations": changed_status}),
        )

    assert sorted(response.status_code for response in responses) == [201, 409]
    winner = next(response for response in responses if response.status_code == 201)
    winner_id = winner.json()["id"]
    expected = safe_observations()
    if responses[1].status_code == 201:
        expected = [
            {**item, "status_code": 200} if item["kind"] == "http" else item
            for item in expected
        ]
    stored_response = await get_stored(winner_id)
    assert stored_response.json()["observations"] == expected
    assert sum(winner_id in name for name in stored_files(pipeline.root)) == 1


@pytest.mark.anyio
async def test_collect_accepts_null_codes_cold_phase_and_started_event(
    pipeline, monkeypatch
):
    payload = base_payload(
        collection_id="nulls-1",
        observations=[
            observation(
                "http", probe_id="home", status_code=None, duration_ms=0, phase="cold"
            ),
            observation("process", component_id="web", event="started", exit_code=None),
            observation(
                "process", component_id="web", event="restarted", exit_code=None
            ),
        ],
    )
    async with memory_server(monkeypatch):
        created = await collect(payload)

    assert created.status_code == 201
    stored = (await get_stored(created.json()["id"])).json()
    assert stored["observations"] == payload["observations"]


@pytest.mark.anyio
async def test_collect_accepts_64_items_and_4096_char_log_boundary(
    pipeline, monkeypatch
):
    observations = [
        observation("health", probe_id=f"probe-{index}", healthy=True)
        for index in range(63)
    ] + [observation("log", text="x" * 4096)]
    async with memory_server(monkeypatch):
        created = await collect(
            base_payload(collection_id="boundary-1", observations=observations)
        )

    assert created.status_code == 201
    stored = (await get_stored(created.json()["id"])).json()
    assert len(stored["observations"]) == 64
    assert stored["observations"][-1] == observation("log", line_count=1, taint=2)


@pytest.mark.anyio
async def test_collect_rejects_65_items_and_4097_char_log(pipeline, monkeypatch):
    async with memory_server(monkeypatch):
        too_many = base_payload(
            observations=[
                observation("health", probe_id=f"probe-{index}", healthy=True)
                for index in range(65)
            ]
        )
        too_many_response = await collect(too_many)
        oversized_log = base_payload(
            observations=[observation("log", text=SECRET_MARKER + "x" * 5000)]
        )
        oversized_response = await collect(oversized_log)

    for response in (too_many_response, oversized_response):
        assert response.status_code == 422
        assert response.json() == {"detail": "invalid observation collection request"}
    assert_no_markers(too_many_response.text, oversized_response.text)
    assert stored_files(pipeline.root) == {}


@pytest.mark.anyio
async def test_collect_rejects_unknown_fields_and_kinds_without_echoing(
    pipeline, monkeypatch
):
    async with memory_server(monkeypatch):
        bad_payloads = [
            base_payload(unexpected_field=SECRET_MARKER),
            base_payload(
                observations=[
                    observation(
                        "health",
                        probe_id="readiness",
                        healthy=True,
                        extra=SECRET_MARKER,
                    )
                ]
            ),
            base_payload(
                observations=[observation(f"bogus-{SECRET_MARKER}", probe_id="x")]
            ),
        ]
        for bad_payload in bad_payloads:
            response = await collect(bad_payload)
            assert response.status_code == 422
            assert response.json() == {
                "detail": "invalid observation collection request"
            }
            assert_no_markers(response.text)

        for bad_payload in bad_payloads:
            # Memory revalidates the safe batch shape directly.
            safe_bad = {
                **bad_payload,
                "observations": [
                    item
                    for item in bad_payload["observations"]
                    if not (item.get("kind") == "log" and "text" in item)
                ],
            }
            direct = await call_app(
                MEMORY_APP, "POST", MEMORY_OBSERVATIONS_PATH, json=safe_bad
            )
            assert direct.status_code == 422
            assert direct.json() == {"detail": "invalid observation request"}
            assert_no_markers(direct.text)

    assert stored_files(pipeline.root) == {}


@pytest.mark.anyio
async def test_collect_rejects_extreme_collected_at_as_422_not_500(
    pipeline, monkeypatch
):
    extreme_timestamps = [
        "0001-01-01T00:00:00+05:30",
        "9999-12-31T23:59:59-05:00",
        "2026-12-11T10:00:00",  # naive: no timezone
    ]
    async with memory_server(monkeypatch):
        for timestamp in extreme_timestamps:
            response = await collect(base_payload(collected_at=timestamp))
            assert response.status_code == 422, timestamp
            assert response.json() == {
                "detail": "invalid observation collection request"
            }

            direct = await call_app(
                MEMORY_APP,
                "POST",
                MEMORY_OBSERVATIONS_PATH,
                json=base_payload(collected_at=timestamp),
            )
            assert direct.status_code == 422, timestamp
            assert direct.json() == {"detail": "invalid observation request"}

    assert stored_files(pipeline.root) == {}


@pytest.mark.anyio
async def test_collect_memory_down_returns_503(pipeline, monkeypatch):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        closed_port = listener.getsockname()[1]
    monkeypatch.setattr(
        workflow_main,
        "settings",
        replace(workflow_main.settings, memory_url=f"http://127.0.0.1:{closed_port}"),
    )

    response = await collect(base_payload())

    assert response.status_code == 503
    assert response.json() == {"detail": "Memory is unavailable"}


def stub_memory_app(status_code, body=None, raw_body=None):
    stub = FastAPI()

    @stub.post(MEMORY_OBSERVATIONS_PATH)
    async def handler():
        if raw_body is not None:
            return Response(content=raw_body, status_code=status_code)
        return JSONResponse(status_code=status_code, content=body)

    return stub


@pytest.mark.anyio
async def test_collect_maps_memory_status_and_bad_receipts(pipeline, monkeypatch):
    cases = [
        (
            "memory 503",
            stub_memory_app(503, {"detail": "down"}),
            503,
            "Memory is unavailable",
        ),
        (
            "memory 500",
            stub_memory_app(500, {"detail": "broken"}),
            502,
            "Invalid Memory response",
        ),
        (
            "memory 422",
            stub_memory_app(422, {"detail": "invalid"}),
            502,
            "Invalid Memory response",
        ),
        (
            "bad receipt id",
            stub_memory_app(201, {"id": "bogus"}),
            502,
            "Invalid Memory response",
        ),
        (
            "receipt with extra field",
            stub_memory_app(201, {"id": "obs-" + "a" * 64, "extra": 1}),
            502,
            "Invalid Memory response",
        ),
        (
            "non-json receipt",
            stub_memory_app(201, raw_body=b"not json"),
            502,
            "Invalid Memory response",
        ),
    ]
    for case_name, stub_app, expected_status, expected_detail in cases:
        async with memory_server(monkeypatch, app=stub_app):
            response = await collect(base_payload())
        assert response.status_code == expected_status, case_name
        assert response.json() == {"detail": expected_detail}, case_name

    assert stored_files(pipeline.root) == {}


@pytest.mark.anyio
async def test_observation_redaction_holds_behind_root_path_prefix(pipeline):
    cases = [
        (WORKFLOW_APP, COLLECT_PATH, "invalid observation collection request"),
        (MEMORY_APP, MEMORY_OBSERVATIONS_PATH, "invalid observation request"),
    ]
    for app, path, expected_detail in cases:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, root_path="/api"),
            base_url="http://test",
        ) as client:
            response = await client.post(
                f"/api{path}",
                json=base_payload(
                    observations=[observation(f"bogus-{SECRET_MARKER}", probe_id="x")]
                ),
            )
        assert response.status_code == 422
        assert response.json() == {"detail": expected_detail}
        assert_no_markers(response.text)


@pytest.mark.anyio
async def test_memory_unreadable_stored_record_returns_generic_500(
    pipeline, monkeypatch
):
    async with memory_server(monkeypatch):
        created = await collect(base_payload())
        assert created.status_code == 201
        observation_id = created.json()["id"]

    stored_path = next(pipeline.root.rglob(f"{observation_id}.json"))
    stored_path.write_bytes(f"corrupt {SECRET_MARKER}".encode())

    read_response = await get_stored(observation_id)
    assert read_response.status_code == 500
    assert read_response.json() == {"detail": UNREADABLE_MESSAGE}
    assert_no_markers(read_response.text)

    write_response = await call_app(
        MEMORY_APP,
        "POST",
        MEMORY_OBSERVATIONS_PATH,
        json={**base_payload(), "observations": safe_observations()},
    )
    assert write_response.status_code == 500
    assert write_response.json() == {"detail": UNREADABLE_MESSAGE}
    assert_no_markers(write_response.text)
