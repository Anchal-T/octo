"""The quota ledger honours provider reset times and real pool usage.

AGENTS.md section 2, "Quota ledger": `models` returns `quota_exhausted`
before sending a request the ledger says will fail, and uses the reset time in
the provider response when one is present. Every model id, body, usage figure
and timestamp here is example test data.
"""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from services.workflow.tests.neon_pool import DEEPSEEK, neon_pool_toml, use_neon_pool
from services.workflow.tests.test_models_client import (
    FIXED_NOW,
    MODEL,
    make_client,
    model_request,
)

# Example body in the documented flat Neon error format.
NEON_DAILY_SPEND_BODY = {
    "error_code": "REQUEST_LIMIT_EXCEEDED",
    "message": (
        "You've reached your AI Gateway daily spend limit. You can retry after "
        "it resets, or raise the limit in the console."
    ),
}
# Example usage of a reasoning model: completion_tokens includes the
# reasoning tokens (OpenAI convention), far above the local reservation.
LARGE_USAGE = {
    "prompt_tokens": 1200,
    "completion_tokens": 4000,
    "total_tokens": 5200,
    "completion_tokens_details": {"reasoning_tokens": 3800},
}
NEXT_UTC_MIDNIGHT = datetime(2026, 10, 31, tzinfo=UTC)


def _completion(model, usage=None):
    body = {"model": model, "choices": [{"message": {"content": "Example reply"}}]}
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body)


def _groq_quota_stop(retry_at, scope="day_requests"):
    return httpx.Response(
        429,
        json={
            "error": "quota_exhausted",
            "model": MODEL,
            "retry_at": retry_at.isoformat().replace("+00:00", "Z"),
            "scope": scope,
        },
    )


def _neon_quota_stop(retry_after_s=3600):
    return httpx.Response(
        429, headers={"Retry-After": str(retry_after_s)}, json=NEON_DAILY_SPEND_BODY
    )


def _log_rows(client, request_id):
    with client.store.connection() as connection:
        return [
            dict(row)
            for row in connection.execute(
                "SELECT outcome, decision, retry_at, retry_at_source, scope, "
                "model_pinned, decided_at FROM call_log WHERE request_id = ? "
                "ORDER BY seq",
                (request_id,),
            )
        ]


def _attempt_count(client, request_id):
    with client.store.connection() as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM call_attempt WHERE request_id = ?", (request_id,)
        ).fetchone()[0]


def _completion_count(client, request_id):
    with client.store.connection() as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM completion WHERE request_id = ?", (request_id,)
        ).fetchone()[0]


def test_neon_quota_stop_blocks_other_requests_until_provider_retry_at(
    monkeypatch, tmp_path
):
    use_neon_pool(monkeypatch, tmp_path)
    clock = [FIXED_NOW]
    sends = []

    def provider(request):
        sends.append(json.loads(request.content)["messages"][0]["content"])
        if len(sends) == 1:
            return _neon_quota_stop()
        return _completion(DEEPSEEK)

    client, _ = make_client(tmp_path, provider, now=lambda: clock[0])

    stopped = client.call(model_request(run_id="run-stopped", content="Example A"))
    assert stopped.outcome == "quota_exhausted"
    assert stopped.retry_at == FIXED_NOW + timedelta(hours=1)
    assert len(sends) == 1

    clock[0] = FIXED_NOW + timedelta(minutes=10)
    blocked = client.call(model_request(run_id="run-other", content="Example B"))

    assert blocked.outcome == "quota_exhausted"
    assert blocked.scope == stopped.scope
    assert blocked.retry_at == stopped.retry_at
    assert blocked.provider == "neon"
    assert len(sends) == 1
    assert _attempt_count(client, blocked.request_id) == 0
    assert _completion_count(client, blocked.request_id) == 0
    assert _log_rows(client, blocked.request_id) == [
        {
            "outcome": "quota_exhausted",
            "decision": "provider_block",
            "retry_at": "2026-10-30T13:00:00Z",
            "retry_at_source": "ledger",
            "scope": stopped.scope,
            "model_pinned": DEEPSEEK,
            "decided_at": "2026-10-30T12:10:00Z",
        }
    ]
    clock[0] = stopped.retry_at
    resumed = client.call(model_request(run_id="run-other", content="Example B"))
    assert resumed.outcome == "completed"
    assert len(sends) == 2
    retried = client.call(model_request(run_id="run-stopped", content="Example A"))
    assert retried.outcome == "completed"
    assert len(sends) == 3


def test_stopped_request_is_blocked_too_and_never_stored_as_completion(
    monkeypatch, tmp_path
):
    use_neon_pool(monkeypatch, tmp_path)
    clock = [FIXED_NOW]
    sends = []

    def provider(request):
        sends.append(request)
        return _neon_quota_stop() if len(sends) == 1 else _completion(DEEPSEEK)

    client, _ = make_client(tmp_path, provider, now=lambda: clock[0])
    request = model_request(run_id="run-stopped")

    stopped = client.call(request)
    again = client.call(request)

    assert again.outcome == "quota_exhausted"
    assert again.retry_at == stopped.retry_at
    assert len(sends) == 1
    assert _completion_count(client, stopped.request_id) == 0

    clock[0] = stopped.retry_at + timedelta(seconds=1)
    assert client.call(request).outcome == "completed"
    assert len(sends) == 2


@pytest.mark.parametrize("stopped_pool", ["neon", "groq"])
def test_quota_stop_in_one_pool_does_not_block_another_pool(
    monkeypatch, tmp_path, stopped_pool
):
    use_neon_pool(monkeypatch, tmp_path)
    sends = []

    def provider(request):
        body = json.loads(request.content)
        pool = "neon" if body["model"] == DEEPSEEK else "groq"
        sends.append(pool)
        if pool == stopped_pool and sends.count(pool) == 1:
            if pool == "neon":
                return _neon_quota_stop()
            return _groq_quota_stop(FIXED_NOW + timedelta(hours=1))
        return _completion(body["model"])

    client, _ = make_client(tmp_path, provider)
    groq_model = client.authority.pin_for("reproducer").model
    assert client.authority.pin_for("reproducer").pool == "groq"

    def pool_request(pool, run_id):
        request = model_request(run_id=run_id)
        if pool == "neon":
            return request
        return request.model_copy(update={"role": "reproducer", "step": "repro"})

    other_pool = "groq" if stopped_pool == "neon" else "neon"
    assert client.call(pool_request(stopped_pool, "run-stop")).outcome == (
        "quota_exhausted"
    )

    other = client.call(pool_request(other_pool, "run-other-pool"))
    assert other.outcome == "completed"
    assert other.provider == other_pool
    assert other.model_reported == (DEEPSEEK if other_pool == "neon" else groq_model)

    same = client.call(pool_request(stopped_pool, "run-same-pool"))
    assert same.outcome == "quota_exhausted"
    assert sends == [stopped_pool, other_pool]


def test_groq_quota_stop_blocks_later_groq_calls_until_retry_at(tmp_path):
    clock = [FIXED_NOW]
    sends = []
    retry_at = FIXED_NOW + timedelta(hours=1)

    def provider(request):
        sends.append(request)
        if len(sends) == 1:
            return _groq_quota_stop(retry_at, scope="day_requests")
        return _completion(MODEL)

    client, _ = make_client(tmp_path, provider, now=lambda: clock[0])

    stopped = client.call(model_request(run_id="run-stopped"))
    assert stopped.outcome == "quota_exhausted"
    assert stopped.scope == "day_requests"

    clock[0] = retry_at - timedelta(microseconds=1)
    blocked = client.call(model_request(run_id="run-other"))
    assert blocked.outcome == "quota_exhausted"
    assert blocked.scope == "day_requests"
    assert blocked.retry_at == retry_at
    assert blocked.provider == "groq"
    assert len(sends) == 1
    [log] = _log_rows(client, blocked.request_id)
    assert (log["decision"], log["retry_at_source"], log["model_pinned"]) == (
        "provider_block",
        "ledger",
        MODEL,
    )

    clock[0] = retry_at
    assert client.call(model_request(run_id="run-other")).outcome == "completed"
    assert len(sends) == 2


def test_ledger_and_throttle_stops_do_not_create_a_provider_block(tmp_path):
    clock = [FIXED_NOW]
    sends = []

    def provider(request):
        sends.append(request)
        if len(sends) == 1:
            # A short throttle that does not fit the role timeout is not a quota stop.
            return httpx.Response(429, headers={"Retry-After": "600"})
        return _completion(MODEL)

    client, _ = make_client(tmp_path, provider, now=lambda: clock[0], groq_rpd=2)

    assert client.call(model_request(run_id="run-throttled")).outcome == "throttled"
    assert client.call(model_request(run_id="run-next")).outcome == "completed"
    refused = client.call(model_request(run_id="run-over-rpd"))
    assert refused.outcome == "quota_exhausted"
    assert refused.scope == "day_requests"
    [log] = _log_rows(client, refused.request_id)
    assert (log["decision"], log["retry_at_source"]) == ("quota_exhausted", "config")
    assert len(sends) == 2


def _attempt_accounting(client, request_id):
    with client.store.connection() as connection:
        attempt = connection.execute(
            "SELECT tokens_est, tokens_accounted, budget_mode FROM call_attempt "
            "WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        decision = connection.execute(
            "SELECT decision FROM call_log WHERE request_id = ? ORDER BY seq DESC",
            (request_id,),
        ).fetchone()[0]
    return dict(attempt), decision


def test_neon_tpd_counts_reported_usage_in_p1_estimate_mode(monkeypatch, tmp_path):
    use_neon_pool(monkeypatch, tmp_path, toml=neon_pool_toml(extra="tpd = 5000\n"))
    sends = []

    def provider(request):
        sends.append(request)
        return _completion(DEEPSEEK, LARGE_USAGE)

    client, settings = make_client(tmp_path, provider)
    assert settings.models_budget_mode == "p1_estimate"

    first = client.call(model_request(run_id="run-large"))
    assert first.outcome == "completed"
    attempt, decision = _attempt_accounting(client, first.request_id)
    assert attempt["budget_mode"] == "p1_estimate"
    assert attempt["tokens_est"] < 5000
    assert attempt["tokens_accounted"] == 5200
    assert decision == "usage_over_reservation"

    refused = client.call(model_request(run_id="run-next"))
    assert refused.outcome == "quota_exhausted"
    assert refused.scope == "day_tokens"
    assert refused.retry_at == NEXT_UTC_MIDNIGHT
    assert len(sends) == 1


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {"prompt_tokens": 1200},
        {"prompt_tokens": 1200, "completion_tokens": 4000, "total_tokens": 9999},
        {"prompt_tokens": 1200, "completion_tokens": None},
    ],
    ids=["missing", "no-completion-tokens", "inconsistent-total", "null-completion"],
)
def test_neon_incomplete_usage_keeps_the_estimate(monkeypatch, tmp_path, usage):
    use_neon_pool(monkeypatch, tmp_path, toml=neon_pool_toml(extra="tpd = 5000\n"))
    sends = []

    def provider(request):
        sends.append(request)
        return _completion(DEEPSEEK, usage)

    client, _ = make_client(tmp_path, provider)

    first = client.call(model_request(run_id="run-unknown-usage"))
    assert first.outcome == "completed"
    attempt, decision = _attempt_accounting(client, first.request_id)
    assert attempt["tokens_accounted"] is None
    assert decision == "completed"
    assert client.call(model_request(run_id="run-next")).outcome == "completed"
    assert len(sends) == 2


def test_groq_p1_estimate_keeps_estimate_accounting_for_large_usage(tmp_path):
    sends = []

    def provider(request):
        sends.append(request)
        return _completion(MODEL, LARGE_USAGE)

    client, _ = make_client(tmp_path, provider, groq_tpd=5000)

    first = client.call(model_request(run_id="run-large"))
    assert first.outcome == "completed"
    attempt, decision = _attempt_accounting(client, first.request_id)
    assert attempt["budget_mode"] == "p1_estimate"
    assert attempt["tokens_accounted"] is None
    assert decision == "completed"

    assert client.call(model_request(run_id="run-next")).outcome == "completed"
    assert len(sends) == 2
