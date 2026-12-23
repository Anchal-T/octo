"""Neon AI Gateway adapter: account limit blocks.

All hosts, keys, model ids and provider messages below are example test data
shaped after https://neon.com/docs/ai-gateway/troubleshooting; none of them
were captured from a live gateway.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from agentteam_common import Settings
from agentteam_contracts import ModelCallRequest, Sampling

from services.workflow.app.models.adapters import NeonAdapter, adapter_for
from services.workflow.app.models.client import ModelClient
from services.workflow.app.models.ledger import Ledger
from services.workflow.app.models.store import Store

FIXED_NOW = datetime(2026, 10, 30, 12, tzinfo=UTC)
# Example values, not a real Neon branch host, model pin or key.
NEON_ORIGIN = "https://br-example-api.ai.c-2.us-east-2.aws.neon.tech"
NEON_BASE_URL = f"{NEON_ORIGIN}/v1"
NEON_MODEL = "deepseek-v4-1-flash-1017"
NEON_KEY = "neon-example-test-key"

# Example bodies in the documented flat Neon error format.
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
        f'You\'ve exceeded your AI Gateway input token limit for model "{NEON_MODEL}" '
        "(10000 input tokens per minute). You can retry once the current minute "
        "resets, or raise the limit in the console."
    ),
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
COMPLETION_BODY = {
    "model": NEON_MODEL,
    "choices": [{"message": {"content": "Example triage completion"}}],
}


def model_request(run_id="neon-run-1"):
    return ModelCallRequest(
        run_id=run_id,
        step="triage",
        role="triager",
        messages=[{"role": "user", "content": "Example issue"}],
        sampling=Sampling(),
        taint=2,
        source="github_issue",
    )


def make_client(tmp_path, provider, *, sleep=lambda _: None):
    settings = replace(
        Settings.from_env(), models_sqlite_path=str(tmp_path / "models.sqlite")
    )
    store = Store(settings)
    return ModelClient(
        settings=settings,
        ledger=Ledger(settings, store),
        store=store,
        http=httpx.Client(transport=httpx.MockTransport(provider)),
        now=lambda: FIXED_NOW,
        monotonic=lambda: 0,
        sleep=sleep,
    )


@pytest.fixture
def neon_pool(monkeypatch, tmp_path):
    config = tmp_path / "model-pools.toml"
    config.write_text(
        "[pools.neon]\n"
        f'base_url = "{NEON_BASE_URL}"\n'
        'key_env = "NEON_AI_GATEWAY_TOKEN"\n'
        f'allowed_models = ["{NEON_MODEL}"]\n'
        'adapter = "neon"\n'
    )
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv("MODELS_FREE_HOSTS", f"https://api.groq.com,{NEON_ORIGIN}")
    monkeypatch.setenv("TRIAGER_POOL", "neon")
    monkeypatch.setenv("TRIAGER_MODEL", NEON_MODEL)
    monkeypatch.setenv("NEON_AI_GATEWAY_TOKEN", NEON_KEY)
    return config


def test_neon_pool_opts_in_by_adapter_name(neon_pool):
    authority = Settings.from_env().validate_model_config()

    assert authority.pools["neon"].adapter == "neon"
    assert isinstance(adapter_for("neon"), NeonAdapter)


def test_neon_host_without_adapter_key_is_not_auto_detected(neon_pool):
    neon_pool.write_text(neon_pool.read_text().replace('adapter = "neon"\n', ""))

    authority = Settings.from_env().validate_model_config()

    assert authority.pools["neon"].adapter == "openai"


def test_daily_spend_limit_with_retry_after_is_quota_exhausted(neon_pool, tmp_path):
    calls = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            429, headers={"Retry-After": "3600"}, json=DAILY_SPEND_BODY
        )

    outcome = make_client(tmp_path, provider).call(model_request())

    assert outcome.outcome == "quota_exhausted"
    assert outcome.scope == "day_tokens"
    assert outcome.retry_at == FIXED_NOW + timedelta(hours=1)
    assert outcome.provider == "neon"
    assert outcome.http_status == 429
    assert len(calls) == 1
    assert str(calls[0].url).startswith(NEON_BASE_URL)


def test_credits_required_fails_without_in_call_retry(neon_pool, tmp_path):
    calls = []
    sleeps = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, json=CREDITS_BODY)

    outcome = make_client(tmp_path, provider, sleep=sleeps.append).call(model_request())

    assert outcome.outcome == "failed"
    assert outcome.error_code == "provider_credits_required"
    assert outcome.provider == "neon"
    assert outcome.http_status == 429
    assert "console.example.invalid" not in (outcome.reason or "")
    assert outcome.provider_error_body is None
    assert len(calls) == 1
    assert sleeps == []


def test_limit_block_without_retry_after_fails_as_blocked(neon_pool, tmp_path):
    calls = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, json=DAILY_SPEND_BODY)

    outcome = make_client(tmp_path, provider).call(model_request())

    assert outcome.outcome == "failed"
    assert outcome.error_code == "provider_limit_blocked"
    assert outcome.reason == (
        "Neon AI Gateway request limit has no Retry-After; it will not clear on its own"
    )
    assert len(calls) == 1


def test_minute_token_limit_keeps_short_throttle(neon_pool, tmp_path):
    calls = []
    sleeps = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            429, headers={"Retry-After": "20"}, json=MINUTE_TOKENS_BODY
        )

    outcome = make_client(tmp_path, provider, sleep=sleeps.append).call(model_request())

    # 20 s wait + 15 s expected generation fits the 60 s triager timeout, so
    # the client retries once in-call and then hands back `throttled`.
    assert outcome.outcome == "throttled"
    assert outcome.retry_in == 20
    assert outcome.error_code is None
    assert sleeps == [20]
    assert len(calls) == 2


def test_call_after_credits_failure_reaches_provider_again(neon_pool, tmp_path):
    calls = []
    responses = [
        httpx.Response(429, json=CREDITS_BODY),
        httpx.Response(200, json=COMPLETION_BODY),
    ]

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return responses[len(calls) - 1]

    blocked = make_client(tmp_path, provider).call(model_request())
    # A restarted client (same ledger) after the account was topped up.
    resumed = make_client(tmp_path, provider).call(model_request())

    assert blocked.outcome == "failed"
    assert blocked.error_code == "provider_credits_required"
    assert resumed.outcome == "completed"
    assert resumed.request_id == blocked.request_id
    assert resumed.text == "Example triage completion"
    assert len(calls) == 2

    replay = make_client(tmp_path, provider).call(model_request())

    assert replay == resumed
    assert len(calls) == 2


def test_non_neon_adapters_have_no_terminal_failure():
    response = httpx.Response(429, json=CREDITS_BODY)

    for name in ("groq", "openai", "openrouter"):
        assert adapter_for(name).terminal_failure(429, CREDITS_BODY, response) is None
