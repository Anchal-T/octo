import json
from dataclasses import replace
from datetime import datetime

import httpx
import pytest
from agentteam_common import stable_id
from agentteam_common.cli import run_cli

from services.workflow.app import main
from services.workflow.app.checkpoints import SandboxCheckpoints
from services.workflow.tests.test_models_client import MODEL, make_client, model_request

ISSUE = "gh-1-8"
KEY = "gh-1-8-r2"
INVOCATION = "inv_exampleStatus"
CREATED = "2026-11-24T12:00:00"
WAKE_UP = "2026-11-24T13:00:00Z"


def test_status_cli_reads_workflow_attempt_without_applying_recovery(capsys):
    def get_status(request):
        assert request.method == "GET"
        assert request.url.path == "/v2/issues/gh-1-8/status"
        assert request.url.params["attempt"] == "2"
        return httpx.Response(
            200,
            json={
                "issue_id": "gh-1-8",
                "attempt": 2,
                "workflow_id": "gh-1-8-r2",
                "state": "history_only",
            },
        )

    result = run_cli(
        ["status", "gh-1-8", "--attempt", "2", "--workflow-url", "http://workflow"],
        transport=httpx.MockTransport(get_status),
    )
    assert result == 0
    assert json.loads(capsys.readouterr().out)["state"] == "history_only"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "completion", "waiting", "expected"),
    [
        ("running", None, None, "running"),
        ("suspended", None, "timer", "timed_wait"),
        ("suspended", None, "pr_approval", "awaiting_approval"),
        ("completed", "success", None, "quota_stop"),
        ("completed", "failure", None, "dead_letter"),
        ("paused", None, None, "paused"),
        (None, None, None, "history_only"),
    ],
)
async def test_operator_view_uses_restate_and_retained_attempt_evidence(
    tmp_path, monkeypatch, status, completion, waiting, expected
):
    provider_sends = 0

    def provider(request):
        nonlocal provider_sends
        provider_sends += 1
        if provider_sends == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "Synthetic completion"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    model_client, settings = make_client(
        tmp_path, provider, models_budget_mode="strict"
    )
    run_id = stable_id("run", f"{ISSUE}:v2:r2:triage:1")
    assert model_client.call(model_request(run_id=run_id)).outcome == "completed"
    old_attempt = stable_id("run", f"{ISSUE}:v2:triage:1")
    assert model_client.call(model_request(run_id=old_attempt)).outcome == "completed"

    checkpoint_root = tmp_path / "checkpoints"
    receipt = SandboxCheckpoints(checkpoint_root, KEY).run_action(
        f"{KEY}:repro/repro-tool:0",
        base_commit="a" * 40,
        inputs={"action": "Synthetic write"},
        run=lambda: ({"observation": "private fixture text"}, ""),
    )
    monkeypatch.setattr(
        main,
        "settings",
        replace(
            settings,
            sandbox_checkpoint_dir=str(checkpoint_root),
            restate_ingress="http://ingress",
            memory_url="http://memory",
        ),
    )
    monkeypatch.setenv("RESTATE_ADMIN_URL", "http://admin")
    failure_id = stable_id("ev", f"workflow-failure:{INVOCATION}:{CREATED}:{status}")

    def sources(request):
        match request.url.host:
            case "admin":
                sql = json.loads(request.content)["query"]
                assert sql.startswith("SELECT")
                if "FROM sys_invocation" in sql:
                    assert f"target_service_key = '{KEY}'" in sql
                    rows = (
                        []
                        if status is None
                        else [
                            {
                                "id": INVOCATION,
                                "status": status,
                                "completion_result": completion,
                                "created_at": CREATED,
                                "next_retry_at": None,
                                "suspended_waiting_for_completions": [2]
                                if waiting
                                else None,
                            }
                        ]
                    )
                else:
                    assert "FROM sys_journal" in sql and "entry_lite_json" in sql
                    expired_sleep = {
                        "Sleep": {"completion_id": 1, "wake_up_time": 0},
                    }
                    if waiting == "timer":
                        entry = {
                            "Sleep": {
                                "completion_id": 2,
                                "wake_up_time": int(
                                    datetime.fromisoformat(WAKE_UP).timestamp() * 1000
                                ),
                            },
                        }
                    else:
                        entry = {"GetPromise": {"completion_id": 2, "key": waiting}}
                    rows = [
                        {
                            "name": "old:quota:1",
                            "entry_lite_json": json.dumps({"Command": expired_sleep}),
                        },
                        {
                            "name": "triage:quota:1",
                            "entry_lite_json": json.dumps({"Command": entry}),
                        },
                    ]
                return httpx.Response(
                    200,
                    json={
                        "rows": [
                            {
                                key: value
                                for key, value in row.items()
                                if value is not None
                            }
                            for row in rows
                        ]
                    },
                )
            case "ingress":
                assert request.url.path == "/restate/output"
                return httpx.Response(
                    200,
                    json={
                        "issue_id": ISSUE,
                        "attempt": 2,
                        "status": "quota_exhausted",
                        "stage": "failed",
                        "retry_at": WAKE_UP,
                        "scope": "day_tokens",
                    },
                )
            case "memory":
                assert (
                    request.method == "GET"
                    and request.url.path == f"/v1/events/{failure_id}"
                )
                return httpx.Response(
                    200,
                    json={
                        "id": failure_id,
                        "kind": "failure_record",
                        "payload": {"invocation_id": INVOCATION},
                    },
                )
        pytest.fail(f"Unexpected status source {request.url.host}")

    client = httpx.Client
    monkeypatch.setattr(
        main.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(sources), **kwargs),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as api:
        response = await api.get(f"/v2/issues/{ISSUE}/status", params={"attempt": 2})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["state"] == expected
    assert result["invocation_id"] == (INVOCATION if status is not None else None)
    assert result["failure_record_id"] == (
        failure_id if expected in {"dead_letter", "paused"} else None
    )
    assert result["wait_until"] == (
        WAKE_UP if expected in {"timed_wait", "quota_stop"} else None
    )
    assert result["checkpoints"] == [
        {
            "step": f"{KEY}:repro/repro-tool:0",
            "checkpoint": receipt["checkpoint"],
        }
    ]
    assert "private fixture text" not in response.text
    spend = result["spend"]
    assert (spend["attempts"], spend["charged_requests"], spend["retries"]) == (2, 2, 1)
    assert (spend["reported_input_tokens"], spend["reported_output_tokens"]) == (12, 3)
    assert spend["accounted_tokens"] == spend["reserved_tokens"] // 2 + 15


def test_operator_spend_counts_blocked_provider_attempts(monkeypatch, tmp_path):
    """A Neon account block reached the provider, so operator spend charges it.

    Example data: the Neon host, key and credits body are test values.
    """
    from services.workflow.app.operator_status import _spend
    from services.workflow.tests.neon_pool import use_neon_pool

    use_neon_pool(monkeypatch, tmp_path)
    credits_block = {
        "error_code": "REQUEST_LIMIT_EXCEEDED",
        "message": "AI Gateway credit balance is below the required minimum.",
        "unavailable_reason": "credits_required",
    }
    model_client, settings = make_client(
        tmp_path, lambda _: httpx.Response(429, json=credits_block)
    )
    run_id = stable_id("run", f"{ISSUE}:v2:r2:triage:1")
    outcome = model_client.call(model_request(run_id=run_id))
    assert outcome.error_code == "provider_credits_required"

    spend = _spend(settings, ISSUE, 2)

    assert spend is not None
    assert spend.attempts == 1
    assert spend.charged_requests == 1
