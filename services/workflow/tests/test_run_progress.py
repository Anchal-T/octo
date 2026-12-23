"""Read-only run progress for the public feed: GET /v2/issues/{id}/progress.

Example data only: issue keys, invocation ids, proposal payloads and model ids
below are test values, not real runs.
"""

import json
from dataclasses import replace

import httpx
import pytest
from agentteam_common import stable_id

from services.workflow.app import main

ISSUE = "gh-1-8"
ATTEMPT = 2
KEY = "gh-1-8-r2"
INVOCATION = "inv_exampleProgress"
CREATED = "2026-11-24T12:00:00"
TRIAGE_PROPOSAL = stable_id("prop", f"{ISSUE}:v2:r2:triage-proposal:1")
EXAMPLE_TRIAGE = {
    "kind": "bug",
    "priority": "medium",
    "summary": "Example summary written by a model",
    "area": "parser-tree",
}


def _proposal(triage):
    return {
        "id": TRIAGE_PROPOSAL,
        "round_id": "round-example",
        "agent_id": "triager",
        "run_id": "run-example",
        "op": "route_issue",
        "status": "accepted",
        "reason": None,
        "evidence_event_ids": ["ev-example"],
        "payload": {
            "issue_id": ISSUE,
            "attempt": ATTEMPT,
            "triage": triage,
            "triage_error": None if triage else "unparseable",
            "model": "example/model-id",
            "request_id": "req-example",
        },
    }


def _serve(
    monkeypatch,
    *,
    invocation=None,
    journal_names=(),
    waiting=None,
    output=None,
    memory=None,
):
    """Route Restate admin, Restate ingress and memory reads to fixtures."""
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            main.settings,
            restate_ingress="http://ingress",
            memory_url="http://memory",
        ),
    )
    monkeypatch.setenv("RESTATE_ADMIN_URL", "http://admin")
    seen = []

    def sources(request):
        seen.append((request.method, request.url.host, request.url.path))
        if request.url.host == "admin":
            assert request.method == "POST" and request.url.path == "/query"
            sql = json.loads(request.content)["query"]
            assert sql.startswith("SELECT")
            if "FROM sys_invocation" in sql:
                assert f"target_service_key = '{KEY}'" in sql
                rows = [] if invocation is None else [invocation]
            elif "entry_lite_json" in sql:
                entry = {"GetPromise": {"completion_id": 2, "key": waiting}}
                rows = [
                    {
                        "name": "pr_approval",
                        "entry_lite_json": json.dumps({"Command": entry}),
                    }
                ]
            else:
                assert "FROM sys_journal" in sql
                assert f"id = '{INVOCATION}'" in sql
                rows = [{"name": name} for name in journal_names]
            return httpx.Response(200, json={"rows": rows})
        if request.url.host == "ingress":
            assert request.url.path == "/restate/output"
            return httpx.Response(200, json=output)
        if request.url.host == "memory":
            assert request.method == "GET"
            assert request.url.path == f"/v1/proposals/{TRIAGE_PROPOSAL}"
            if memory == "down":
                raise httpx.ConnectError("memory is down")
            if memory is None:
                return httpx.Response(404, json={"detail": "proposal not found"})
            return httpx.Response(200, json=memory)
        pytest.fail(f"unexpected progress source {request.url}")

    client = httpx.Client
    monkeypatch.setattr(
        main.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(sources), **kwargs),
    )
    return seen


def _invocation(status, *, completion=None, waiting_for=None):
    return {
        "id": INVOCATION,
        "status": status,
        "completion_result": completion,
        "created_at": CREATED,
        "next_retry_at": None,
        "suspended_waiting_for_completions": waiting_for,
    }


async def _get(issue=ISSUE, attempt=ATTEMPT):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as api:
        return await api.get(
            f"/v2/issues/{issue}/progress", params={"attempt": attempt}
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("names", "step"),
    [
        ((), None),
        (("open-round:1",), "triage"),
        (("open-round:1", "open-round:2"), "reproduce"),
        (("open-round:1", "open-round:2", "open-round:3"), "fix"),
        (("open-round:2", "open-round:4", "open-round:3"), "test"),
        (("open-round:4", "open-round:5"), "fix"),
        (("open-round:6",), "test"),
        (("open-round:4", "open-pr:1"), "pull_request"),
    ],
)
async def test_running_run_reports_its_step_from_the_restate_journal(
    monkeypatch, names, step
):
    _serve(
        monkeypatch,
        invocation=_invocation("running"),
        journal_names=names,
        memory=_proposal(EXAMPLE_TRIAGE),
    )

    response = await _get()

    assert response.status_code == 200, response.text
    assert response.json() == {
        "issue_id": ISSUE,
        "attempt": ATTEMPT,
        "state": "running",
        "outcome": None,
        "step": step,
        "triage": {"kind": "bug", "priority": "medium", "area": "parser-tree"},
    }


@pytest.mark.anyio
async def test_progress_omits_operator_fields_model_ids_and_model_text(monkeypatch):
    _serve(
        monkeypatch,
        invocation=_invocation("suspended", waiting_for=[2]),
        journal_names=("open-round:4", "open-pr:1"),
        waiting="pr_approval",
        memory=_proposal(EXAMPLE_TRIAGE),
    )

    response = await _get()

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["state"], body["step"]) == ("awaiting_approval", "pull_request")
    assert set(body) == {"issue_id", "attempt", "state", "outcome", "step", "triage"}
    for private in (INVOCATION, "example/model-id", "Example summary", "req-example"):
        assert private not in response.text


@pytest.mark.anyio
async def test_completed_run_reports_outcome_without_a_journal_step(monkeypatch):
    seen = _serve(
        monkeypatch,
        invocation=_invocation("completed", completion="success"),
        output={
            "issue_id": ISSUE,
            "attempt": ATTEMPT,
            "status": "approved",
            "stage": "merged",
        },
        memory=_proposal(EXAMPLE_TRIAGE),
    )

    response = await _get()

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["state"], body["outcome"], body["step"]) == (
        "completed",
        "approved",
        None,
    )
    journal_reads = [entry for entry in seen if entry[1] == "admin"]
    assert len(journal_reads) == 1  # sys_invocation only


@pytest.mark.anyio
async def test_purged_run_still_reports_triage_recorded_in_memory(monkeypatch):
    _serve(monkeypatch, invocation=None, memory=_proposal(EXAMPLE_TRIAGE))

    response = await _get()

    assert response.status_code == 200, response.text
    assert response.json() == {
        "issue_id": ISSUE,
        "attempt": ATTEMPT,
        "state": None,
        "outcome": None,
        "step": None,
        "triage": {"kind": "bug", "priority": "medium", "area": "parser-tree"},
    }


@pytest.mark.anyio
async def test_unparseable_triage_is_null_not_guessed(monkeypatch):
    _serve(
        monkeypatch,
        invocation=_invocation("running"),
        journal_names=("open-round:2",),
        memory=_proposal(None),
    )

    response = await _get()

    assert response.status_code == 200, response.text
    assert response.json()["triage"] is None


@pytest.mark.anyio
async def test_unknown_run_is_not_found(monkeypatch):
    _serve(monkeypatch, invocation=None, memory=None)

    response = await _get()

    assert response.status_code == 404
    assert response.json() == {"detail": "Workflow run not found"}


@pytest.mark.anyio
async def test_memory_outage_is_unavailable_not_an_empty_triage(monkeypatch):
    _serve(
        monkeypatch,
        invocation=_invocation("running"),
        journal_names=("open-round:2",),
        memory="down",
    )

    response = await _get()

    assert response.status_code == 503
    assert "Traceback" not in response.text


@pytest.mark.anyio
async def test_progress_route_is_read_only(monkeypatch):
    _serve(monkeypatch, invocation=None, memory=None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as api:
        response = await api.post(f"/v2/issues/{ISSUE}/progress", json={})
    assert response.status_code == 405
