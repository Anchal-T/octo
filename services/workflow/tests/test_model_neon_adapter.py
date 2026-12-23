"""Neon AI Gateway adapter: account blocks, throttles and the `blocked` state.

All hosts, keys, model ids, headers and provider messages below are example
test data shaped after https://neon.com/docs/ai-gateway/troubleshooting and
https://neon.com/docs/ai-gateway/chat-completions#error-handling; none of them
were captured from a live gateway.
"""

import sqlite3
from dataclasses import replace
from datetime import timedelta
from email.utils import format_datetime
from typing import get_args

import httpx
import pytest
from agentteam_common import Settings
from agentteam_common.model_authority import POOL_ADAPTERS
from agentteam_contracts import IssueRunResult, IssueRunResultV2, ModelOutcome

from services.workflow.app.models.adapters import (
    _ADAPTERS,
    _QUOTA_SCOPES,
    NeonAdapter,
    TerminalFailure,
    adapter_for,
)
from services.workflow.app.models.store import Store
from services.workflow.tests.neon_pool import (
    DEEPSEEK,
    NEON_BASE_URL,
    neon_pool_toml,
    use_neon_pool,
)
from services.workflow.tests.test_models_client import (
    FIXED_NOW,
    make_client,
    model_request,
)

# Example bodies in the documented Neon error formats (flat `error_code` /
# `message` for quota blocks and upstream errors, OpenAI `error` envelope for
# errors the gateway generates itself).
DAILY_SPEND_BODY = {
    "error_code": "REQUEST_LIMIT_EXCEEDED",
    "message": (
        "You've reached your AI Gateway daily spend limit. You can retry after "
        "it resets, or raise the limit in the console."
    ),
}
MINUTE_TOKENS_BODY = {
    "error_code": "REQUEST_LIMIT_EXCEEDED",
    "message": (
        f'You\'ve exceeded your AI Gateway input token limit for model "{DEEPSEEK}" '
        "(10000 input tokens per minute). You can retry once the current minute "
        "resets, or raise the limit in the console."
    ),
}
OTHER_LIMIT_BODY = {
    "error_code": "REQUEST_LIMIT_EXCEEDED",
    "message": "Example AI Gateway limit that names no window.",
}
CREDITS_BODY = {
    "error_code": "REQUEST_LIMIT_EXCEEDED",
    "message": (
        "AI Gateway credit balance is below the required minimum. Add credits to "
        "continue. https://console.example.invalid/billing"
    ),
    "unavailable_reason": "credits_required",
    "recovery_url": "https://console.example.invalid/billing",
}
CREDITS_ENVELOPE_BODY = {
    "error": {
        "message": "AI Gateway credits are required. https://console.example.invalid",
        "unavailable_reason": "credits_required",
    }
}
PAID_PLAN_BODY = {
    "error": {
        "message": (
            "AI Gateway is not enabled on this account's current plan. "
            "https://console.example.invalid/billing"
        ),
        "unavailable_reason": "paid_plan_required",
        "recovery_url": "https://console.example.invalid/billing",
    }
}
PAID_PLAN_FLAT_BODY = {
    "message": "AI Gateway is not enabled on this account's current plan.",
    "unavailable_reason": "paid_plan_required",
}
TIMEOUT_BODY = {
    "message": (
        "The model took too long to respond. Reduce max_tokens or your input "
        "size, or use streaming."
    )
}
UPSTREAM_RATE_LIMIT_BODY = {"message": "Example upstream provider rate limit."}
AUTH_UNAVAILABLE_BODY = {"error": {"message": "authorization temporarily unavailable"}}
COMPLETION_BODY = {
    "model": DEEPSEEK,
    "choices": [{"message": {"content": "Example triage completion"}}],
}
NO_RETRY = {"X-Should-Retry": "false"}

CREDITS_REASON = (
    "Neon AI Gateway credit balance is below the required minimum; add credits"
)
PLAN_REASON = (
    "Neon AI Gateway is not enabled for this account; add a payment card and "
    "buy credits"
)
LIMIT_REASON = (
    "Neon AI Gateway request limit has no usable Retry-After; it will not clear "
    "on its own"
)
NO_RETRY_REASON = (
    "provider asked not to retry this request (X-Should-Retry: false); for an "
    "upstream timeout reduce max_tokens or input size"
)
CREDITS = TerminalFailure("provider_credits_required", CREDITS_REASON)
PLAN = TerminalFailure("provider_plan_required", PLAN_REASON)
LIMIT = TerminalFailure("provider_limit_blocked", LIMIT_REASON)
NO_RETRY_STOP = TerminalFailure("provider_no_retry", NO_RETRY_REASON)


@pytest.fixture
def neon_pool(monkeypatch, tmp_path):
    return use_neon_pool(monkeypatch, tmp_path)


def _sequence(*responses):
    """A provider that answers each (status, headers, body) in turn and then
    repeats the last one; returns it with the list of requests it received."""
    calls = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        status, headers, body = responses[min(len(calls), len(responses)) - 1]
        return httpx.Response(status, headers=headers, json=body)

    return provider, calls


def _attempts(client):
    with client.store.connection() as connection:
        attempts = connection.execute(
            "SELECT retry_ordinal, state FROM call_attempt ORDER BY retry_ordinal"
        ).fetchall()
        receipts = connection.execute(
            "SELECT idempotency_key, outcome FROM side_effect_receipt "
            "ORDER BY idempotency_key"
        ).fetchall()
        logs = connection.execute(
            "SELECT retry_ordinal, outcome, decision, error_code, http_status "
            "FROM call_log ORDER BY seq"
        ).fetchall()
    return (
        [tuple(row) for row in attempts],
        [tuple(row) for row in receipts],
        [tuple(row) for row in logs],
    )


# --- pool wiring -----------------------------------------------------------


def test_neon_pool_opts_in_by_adapter_name(neon_pool):
    authority = Settings.from_env().validate_model_config()

    assert authority.pools["neon"].adapter == "neon"
    assert isinstance(adapter_for("neon"), NeonAdapter)


def test_neon_host_without_adapter_key_is_not_auto_detected(neon_pool):
    neon_pool.write_text(neon_pool.read_text().replace('adapter = "neon"\n', ""))

    authority = Settings.from_env().validate_model_config()

    assert authority.pools["neon"].adapter == "openai"


def test_pool_adapter_allowlist_matches_the_adapter_registry():
    assert set(_ADAPTERS) == POOL_ADAPTERS


def test_non_neon_adapters_have_no_terminal_failure():
    for status, headers, body in (
        (429, {}, CREDITS_BODY),
        (403, {}, PAID_PLAN_BODY),
        (504, NO_RETRY, TIMEOUT_BODY),
    ):
        response = httpx.Response(status, headers=headers, json=body)
        for name in POOL_ADAPTERS - {"neon"}:
            assert adapter_for(name).terminal_failure(body, response) is None


# --- one classification ----------------------------------------------------


@pytest.mark.parametrize(
    ("status", "headers", "body", "quota", "retry_in", "terminal"),
    [
        (429, {"Retry-After": "20"}, MINUTE_TOKENS_BODY, None, 20, None),
        (429, {}, MINUTE_TOKENS_BODY, None, 60, None),
        (429, {"Retry-After": "soon"}, MINUTE_TOKENS_BODY, None, 60, None),
        (
            429,
            {"Retry-After": "3600"},
            DAILY_SPEND_BODY,
            (FIXED_NOW + timedelta(hours=1), "day_spend", "header"),
            3600,
            None,
        ),
        (
            429,
            {"Retry-After": format_datetime(FIXED_NOW + timedelta(hours=2), True)},
            DAILY_SPEND_BODY,
            (FIXED_NOW + timedelta(hours=2), "day_spend", "header"),
            7200,
            None,
        ),
        (429, {}, DAILY_SPEND_BODY, None, None, LIMIT),
        (429, {"Retry-After": ""}, DAILY_SPEND_BODY, None, None, LIMIT),
        (429, {"Retry-After": "soon"}, DAILY_SPEND_BODY, None, None, LIMIT),
        (429, {}, OTHER_LIMIT_BODY, None, None, LIMIT),
        (429, {"Retry-After": "30"}, OTHER_LIMIT_BODY, None, 30, None),
        (429, {}, CREDITS_BODY, None, None, CREDITS),
        (429, {"Retry-After": "30"}, CREDITS_BODY, None, 30, CREDITS),
        (403, {}, CREDITS_ENVELOPE_BODY, None, None, CREDITS),
        (403, {}, PAID_PLAN_BODY, None, None, PLAN),
        (403, {}, PAID_PLAN_FLAT_BODY, None, None, PLAN),
        (429, {"Retry-After": "20"}, UPSTREAM_RATE_LIMIT_BODY, None, 20, None),
        (503, {}, AUTH_UNAVAILABLE_BODY, None, None, None),
        (504, NO_RETRY, TIMEOUT_BODY, None, None, NO_RETRY_STOP),
        (408, {"X-Should-Retry": "FALSE"}, TIMEOUT_BODY, None, None, NO_RETRY_STOP),
        (503, NO_RETRY, AUTH_UNAVAILABLE_BODY, None, None, NO_RETRY_STOP),
        (500, {"X-Should-Retry": "true"}, TIMEOUT_BODY, None, None, None),
        (504, {}, TIMEOUT_BODY, None, None, None),
        (400, NO_RETRY, TIMEOUT_BODY, None, None, None),
    ],
    ids=[
        "minute-retry-after",
        "minute-no-retry-after",
        "minute-garbage-retry-after",
        "daily-spend-seconds",
        "daily-spend-http-date",
        "daily-spend-missing",
        "daily-spend-empty",
        "daily-spend-garbage",
        "other-limit-missing",
        "other-limit-retry-after",
        "credits-429",
        "credits-429-retry-after",
        "credits-403-envelope",
        "paid-plan-envelope",
        "paid-plan-flat",
        "upstream-429",
        "auth-503",
        "timeout-504-no-retry",
        "timeout-408-no-retry-uppercase",
        "auth-503-no-retry",
        "timeout-500-should-retry",
        "timeout-504-plain",
        "bad-request-400-no-retry",
    ],
)
def test_neon_hooks_share_one_classification(
    status, headers, body, quota, retry_in, terminal
):
    adapter = NeonAdapter()
    response = httpx.Response(status, headers=headers, json=body)

    # Each hook reads the same classification, so their order cannot matter.
    assert adapter.terminal_failure(body, response) == terminal
    assert adapter.retry_after(body, response, FIXED_NOW)[1] == retry_in
    assert adapter.quota(body, response, FIXED_NOW) == quota
    assert adapter.terminal_failure(body, response) == terminal
    assert quota is None or terminal is None


# --- client behavior per rule ----------------------------------------------


def test_daily_spend_limit_with_retry_after_is_quota_exhausted(neon_pool, tmp_path):
    provider, calls = _sequence((429, {"Retry-After": "3600"}, DAILY_SPEND_BODY))
    client, _ = make_client(tmp_path, provider)

    outcome = client.call(model_request())

    assert outcome.outcome == "quota_exhausted"
    assert outcome.scope == "day_spend"
    assert outcome.retry_at == FIXED_NOW + timedelta(hours=1)
    assert outcome.provider == "neon"
    assert outcome.http_status == 429
    assert len(calls) == 1
    assert str(calls[0].url).startswith(NEON_BASE_URL)
    attempts, _, logs = _attempts(client)
    assert attempts == [(1, "throttled")]
    assert logs == [(1, "quota_exhausted", "quota_exhausted", "quota_exhausted", 429)]


def test_credits_required_fails_without_in_call_retry(neon_pool, tmp_path):
    sleeps = []
    provider, calls = _sequence((429, {}, CREDITS_BODY))
    client, _ = make_client(tmp_path, provider, sleep=sleeps.append)

    outcome = client.call(model_request())

    assert outcome.outcome == "failed"
    assert outcome.error_code == "provider_credits_required"
    assert outcome.reason == CREDITS_REASON
    assert outcome.provider == "neon"
    assert outcome.http_status == 429
    assert "console.example.invalid" not in (outcome.reason or "")
    assert outcome.provider_error_body is None
    assert len(calls) == 1
    assert sleeps == []


@pytest.mark.parametrize(
    "headers",
    [{}, {"Retry-After": ""}, {"Retry-After": "soon"}],
    ids=["missing", "empty", "garbage"],
)
def test_daily_spend_without_usable_retry_after_fails_as_blocked(
    neon_pool, tmp_path, headers
):
    provider, calls = _sequence((429, headers, DAILY_SPEND_BODY))
    client, _ = make_client(tmp_path, provider)

    outcome = client.call(model_request())

    assert outcome.outcome == "failed"
    assert outcome.error_code == "provider_limit_blocked"
    assert outcome.reason == LIMIT_REASON
    assert len(calls) == 1
    assert _attempts(client)[0] == [(1, "blocked")]


def test_minute_token_limit_keeps_short_throttle(neon_pool, tmp_path):
    sleeps = []
    provider, calls = _sequence((429, {"Retry-After": "20"}, MINUTE_TOKENS_BODY))
    client, _ = make_client(tmp_path, provider, sleep=sleeps.append)

    outcome = client.call(model_request())

    # 20 s wait + 15 s expected generation fits the 60 s triager timeout, so
    # the client retries once in-call and then hands back `throttled`.
    assert outcome.outcome == "throttled"
    assert outcome.retry_in == 20
    assert outcome.error_code is None
    assert sleeps == [20]
    assert len(calls) == 2


def test_minute_limit_without_retry_after_throttles_for_a_minute(neon_pool, tmp_path):
    sleeps = []
    provider, calls = _sequence((429, {}, MINUTE_TOKENS_BODY))
    client, _ = make_client(tmp_path, provider, sleep=sleeps.append)

    outcome = client.call(model_request())

    # Neon says to retry once the current minute resets; 60 s + 15 s expected
    # generation does not fit the 60 s triager timeout, so the workflow sleeps.
    assert outcome.outcome == "throttled"
    assert outcome.retry_in == 60
    assert outcome.error_code is None
    assert sleeps == []
    assert len(calls) == 1
    attempts, _, logs = _attempts(client)
    assert attempts == [(1, "throttled")]
    assert logs == [(1, "throttled", "throttled", None, 429)]


def test_paid_plan_required_fails_as_blocked(neon_pool, tmp_path):
    provider, calls = _sequence((403, {}, PAID_PLAN_BODY))
    client, _ = make_client(tmp_path, provider)

    outcome = client.call(model_request())

    assert outcome.outcome == "failed"
    assert outcome.error_code == "provider_plan_required"
    assert outcome.reason == PLAN_REASON
    assert outcome.http_status == 403
    assert outcome.provider_error_body is None
    assert len(calls) == 1


@pytest.mark.parametrize("status", [408, 504])
def test_should_retry_false_fails_after_one_request(neon_pool, tmp_path, status):
    sleeps = []
    provider, calls = _sequence((status, NO_RETRY, TIMEOUT_BODY))
    client, _ = make_client(tmp_path, provider, sleep=sleeps.append)

    outcome = client.call(model_request())

    assert outcome.outcome == "failed"
    assert outcome.error_code == "provider_no_retry"
    assert outcome.reason == NO_RETRY_REASON
    assert outcome.http_status == status
    assert len(calls) == 1
    assert sleeps == []


def test_upstream_timeout_without_no_retry_header_keeps_provider_retry(
    neon_pool, tmp_path
):
    provider, calls = _sequence((504, {}, TIMEOUT_BODY))
    client, _ = make_client(tmp_path, provider)

    outcome = client.call(model_request())

    assert outcome.outcome == "throttled"
    assert outcome.error_code == "provider_http_504"
    assert outcome.retry_in == 5
    assert len(calls) == 1


# --- the `blocked` attempt state -------------------------------------------

BLOCKING_RESPONSES = [
    (429, {}, CREDITS_BODY, "provider_credits_required"),
    (403, {}, PAID_PLAN_BODY, "provider_plan_required"),
    (429, {"Retry-After": "soon"}, DAILY_SPEND_BODY, "provider_limit_blocked"),
    (504, NO_RETRY, TIMEOUT_BODY, "provider_no_retry"),
]
BLOCKING_IDS = ["credits", "paid-plan", "limit", "no-retry"]


@pytest.mark.parametrize(
    ("status", "headers", "body", "error_code"), BLOCKING_RESPONSES, ids=BLOCKING_IDS
)
def test_blocked_attempt_agrees_across_receipt_log_and_outcome(
    neon_pool, tmp_path, status, headers, body, error_code
):
    provider, _ = _sequence((status, headers, body))
    client, _ = make_client(tmp_path, provider)

    outcome = client.call(model_request())

    assert outcome.outcome == "failed"
    assert outcome.error_code == error_code
    assert outcome.reason
    assert "example.invalid" not in outcome.reason
    assert "took too long" not in outcome.reason
    attempts, receipts, logs = _attempts(client)
    assert attempts == [(1, "blocked")]
    assert receipts == [(f"{outcome.request_id}:1", "blocked")]
    assert logs == [(1, "failed", "blocked", error_code, status)]


@pytest.mark.parametrize(
    ("status", "headers", "body", "error_code"), BLOCKING_RESPONSES, ids=BLOCKING_IDS
)
def test_blocked_attempt_is_not_replayed(
    neon_pool, tmp_path, status, headers, body, error_code
):
    provider, calls = _sequence(
        (status, headers, body),
        (200, {}, COMPLETION_BODY),
    )

    blocked = make_client(tmp_path, provider)[0].call(model_request())
    # A restarted client (same ledger) after the account or request was fixed.
    resumed_client, _ = make_client(tmp_path, provider)
    resumed = resumed_client.call(model_request())

    assert blocked.error_code == error_code
    assert resumed.outcome == "completed"
    assert resumed.request_id == blocked.request_id
    assert resumed.retry_count == 1
    assert resumed.text == "Example triage completion"
    assert len(calls) == 2
    assert _attempts(resumed_client)[0] == [(1, "blocked"), (2, "completed")]

    replay = make_client(tmp_path, provider)[0].call(model_request())

    assert replay == resumed
    assert len(calls) == 2


def test_blocked_attempt_counts_against_pool_limits(monkeypatch, tmp_path):
    # Keys appended after `adapter` stay in the `[pools.neon]` table.
    use_neon_pool(monkeypatch, tmp_path, toml=neon_pool_toml(extra="rpd = 1\n"))
    provider, calls = _sequence(
        (429, {}, CREDITS_BODY),
        (200, {}, COMPLETION_BODY),
    )
    client, _ = make_client(tmp_path, provider)

    blocked = client.call(model_request())
    stopped = client.call(model_request())

    assert blocked.error_code == "provider_credits_required"
    assert stopped.outcome == "quota_exhausted"
    assert stopped.scope == "day_requests"
    assert len(calls) == 1


# --- `day_spend` scope -----------------------------------------------------


def _scopes(model):
    literal, _none = get_args(model.model_fields["scope"].annotation)
    return set(get_args(literal))


def test_day_spend_is_a_scope_everywhere_scopes_are_listed():
    scopes = _scopes(ModelOutcome)

    assert "day_spend" in scopes
    assert _scopes(IssueRunResult) == scopes
    assert _scopes(IssueRunResultV2) == scopes
    assert _QUOTA_SCOPES == scopes


def test_body_quota_stop_accepts_day_spend_scope():
    body = {
        "error": "quota_exhausted",
        "scope": "day_spend",
        "retry_at": "2026-10-31T00:00:00Z",
    }
    response = httpx.Response(429, json=body)

    for name in POOL_ADAPTERS:
        retry_at, scope, source = adapter_for(name).quota(body, response, FIXED_NOW)
        assert (scope, source) == ("day_spend", "body")
        assert retry_at == FIXED_NOW.replace(day=31, hour=0)


# --- schema migration ------------------------------------------------------

# The version-1 ledger: `call_attempt.state` has no `blocked` value. The view
# is a reduced stand-in for `side_effect_receipt`; it only has to reference
# `call_attempt` the way the real view does.
_V1_ATTEMPT_COLUMNS = """
    request_id TEXT NOT NULL,
    retry_ordinal INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    step TEXT NOT NULL,
    role TEXT NOT NULL,
    pool TEXT NOT NULL,
    model_pinned TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    sampling_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'completed', 'throttled', 'failed', 'refused')),
    tokens_est INTEGER NOT NULL,
    minute_window TEXT NOT NULL,
    day_window TEXT NOT NULL,
    started_at TEXT NOT NULL,
    decided_at TEXT,
"""
_V1_LATER_COLUMNS = """
    tokens_accounted INTEGER,
    budget_mode TEXT NOT NULL DEFAULT 'p1_estimate',
    target TEXT,
    send_phase TEXT,
    failure_json TEXT,
"""
_V1_TAIL = """
    PRIMARY KEY (request_id, retry_ordinal)
);
CREATE TABLE schema_version (version INTEGER NOT NULL);
INSERT INTO schema_version(version) VALUES (1);
CREATE INDEX call_attempt_request_state ON call_attempt(request_id, state);
CREATE INDEX call_attempt_active_pool ON call_attempt(pool) WHERE state = 'reserved';
CREATE INDEX call_attempt_minute_usage ON call_attempt(pool, minute_window, state);
CREATE INDEX call_attempt_day_usage ON call_attempt(pool, day_window, state);
CREATE VIEW side_effect_receipt AS
SELECT request_id || ':' || retry_ordinal AS idempotency_key, state AS outcome
FROM call_attempt;
INSERT INTO call_attempt (request_id, retry_ordinal, run_id, step, role, pool,
    model_pinned, payload_sha256, sampling_json, state, tokens_est,
    minute_window, day_window, started_at, decided_at)
VALUES ('mc-example-v1', 1, 'run-example', 'triage', 'triager', 'neon',
    'deepseek-v4-1-flash-1017', 'example-sha', '{}', 'throttled', 321,
    '2026-10-30T12:00:00Z', '2026-10-30T00:00:00Z', '2026-10-30T12:00:00Z',
    '2026-10-30T12:00:01Z');
"""


def _store(tmp_path):
    return Store(
        replace(Settings.from_env(), models_sqlite_path=str(tmp_path / "models.sqlite"))
    )


@pytest.mark.parametrize("later_columns", [True, False], ids=["v1", "v1-oldest"])
def test_version_1_ledger_is_rebuilt_to_accept_blocked(tmp_path, later_columns):
    path = tmp_path / "models.sqlite"
    with sqlite3.connect(path) as connection:
        connection.executescript(
            "CREATE TABLE call_attempt ("
            + _V1_ATTEMPT_COLUMNS
            + (_V1_LATER_COLUMNS if later_columns else "")
            + _V1_TAIL
        )
    connection.close()

    store = _store(tmp_path)
    store = _store(tmp_path)  # Opening twice must be a no-op the second time.

    with store.connection() as connection:
        assert [
            row[0] for row in connection.execute("SELECT version FROM schema_version")
        ] == [2]
        row = connection.execute(
            "SELECT request_id, retry_ordinal, state, tokens_est, budget_mode, "
            "decided_at FROM call_attempt"
        ).fetchall()
        assert [tuple(item) for item in row] == [
            (
                "mc-example-v1",
                1,
                "throttled",
                321,
                "p1_estimate",
                "2026-10-30T12:00:01Z",
            )
        ]
        connection.execute("UPDATE call_attempt SET state = 'blocked'")
        receipt = connection.execute(
            "SELECT idempotency_key, outcome FROM side_effect_receipt"
        ).fetchall()
        assert [tuple(item) for item in receipt] == [("mc-example-v1:1", "blocked")]
        indexes = {
            item[0]
            for item in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'call_attempt' AND sql IS NOT NULL"
            )
        }
        assert indexes == {
            "call_attempt_request_state",
            "call_attempt_active_pool",
            "call_attempt_minute_usage",
            "call_attempt_day_usage",
        }
        tables = {
            item[0]
            for item in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert not {name for name in tables if name.startswith("call_attempt_")}
    with store.connection() as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute("UPDATE call_attempt SET state = 'example-unknown'")


def test_new_ledger_starts_at_version_2_and_accepts_blocked(tmp_path):
    store = _store(tmp_path)

    with store.connection() as connection:
        assert [
            row[0] for row in connection.execute("SELECT version FROM schema_version")
        ] == [2]
        table = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'call_attempt'"
        ).fetchone()
    assert "'blocked'" in table[0]
