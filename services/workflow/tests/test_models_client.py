import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import httpx
import pytest
from agentteam_common import Settings
from agentteam_contracts import (
    IssueRunResult,
    ModelCallRequest,
    ModelOutcome,
    Sampling,
)
from pydantic import ValidationError

from services.workflow.app.models.adapters import adapter_for
from services.workflow.app.models.client import (
    OUTPUT_RESERVE_TOKENS,
    ModelClient,
    _payload_identity,
    retry_fits,
)
from services.workflow.app.models.ledger import Ledger
from services.workflow.app.models.pools import pin_for
from services.workflow.app.models.store import Store

MODEL = "openai/gpt-oss-20b"
FIXED_NOW = datetime(2026, 10, 30, 12, tzinfo=UTC)


def model_request(run_id="run-1", content="Example issue"):
    return ModelCallRequest(
        run_id=run_id,
        step="triage",
        role="triager",
        messages=[{"role": "user", "content": content}],
        sampling=Sampling(),
        taint=2,
        source="github_issue",
    )


def make_client(
    tmp_path,
    provider,
    *,
    now=lambda: FIXED_NOW,
    monotonic=lambda: 0,
    sleep=lambda _: None,
    **overrides,
):
    settings = replace(
        Settings.from_env(),
        models_sqlite_path=str(tmp_path / "models.sqlite"),
        **overrides,
    )
    store = Store(settings)
    return (
        ModelClient(
            settings=settings,
            ledger=Ledger(settings, store),
            store=store,
            http=httpx.Client(transport=httpx.MockTransport(provider)),
            now=now,
            monotonic=monotonic,
            sleep=sleep,
        ),
        settings,
    )


def test_groq_wire_ledger_identity_and_error_contract_are_stable(tmp_path, monkeypatch):
    groq_key = "groq-test-key"
    monkeypatch.setenv("GROQ_API_KEY", groq_key)
    requests = []

    def provider(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            400,
            json={"error": {"message": "invalid tool-call history"}},
        )

    client, _ = make_client(tmp_path, provider)
    outcome = client.call(model_request())

    assert requests[0].url == "https://api.groq.com/openai/v1/chat/completions"
    assert requests[0].headers["authorization"] == f"Bearer {groq_key}"
    assert requests[0].content == (
        b'{"model":"openai/gpt-oss-20b","messages":[{"role":"user",'
        b'"content":"Example issue"}],"temperature":0.2,"top_p":1.0,'
        b'"max_tokens":1024}'
    )
    assert outcome.request_id == (
        "mc-0db94ff5788843642b640d5cbbffa0c2532ff8e04b9f3d9af2053385d4b09b62"
    )
    assert outcome.error_code == "provider_http_400"
    assert outcome.reason == (
        "provider rejected the model call; response body: "
        '{"error":{"message":"invalid tool-call history"}}'
    )
    with client.store.connection() as connection:
        attempt = connection.execute(
            "SELECT pool, model_pinned, state FROM call_attempt WHERE request_id = ?",
            (outcome.request_id,),
        ).fetchone()
        receipt = connection.execute(
            "SELECT action FROM side_effect_receipt WHERE idempotency_key = ?",
            (f"{outcome.request_id}:1",),
        ).fetchone()

    assert tuple(attempt) == ("groq", MODEL, "refused")
    assert receipt["action"] == "groq.chat_completion"


def test_retry_fits_only_when_wait_and_generation_fit_remaining_timeout():
    assert retry_fits(remaining_s=60, retry_after_s=30, expected_generation_s=15)
    assert not retry_fits(remaining_s=40, retry_after_s=30, expected_generation_s=15)


def test_daily_reservation_uses_output_reserve_not_max_tokens(tmp_path):
    """The daily ledger must not reserve a full `max_tokens` for every call:
    P1 slice #5 reserved 128,598 tokens for only 42,214 reported tokens,
    mostly because each call reserved ~1,000-1,500 output tokens that were
    never generated. A small, realistic output reserve keeps the 190k daily
    budget usable."""

    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-oss-20b",
                "choices": [
                    {"message": {"content": "Example triage", "tool_calls": []}}
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    client, settings = make_client(tmp_path, provider)
    request = model_request()
    result = client.call(request)
    assert result.outcome == "completed"

    pin = pin_for("triager", settings)
    _, _, _, prompt_tokens = _payload_identity(request, pin)
    assert OUTPUT_RESERVE_TOKENS < pin.max_tokens
    with client.store.connection() as connection:
        row = connection.execute(
            "SELECT tokens_est FROM call_attempt WHERE request_id = ?",
            (result.request_id,),
        ).fetchone()
    assert row["tokens_est"] == prompt_tokens + OUTPUT_RESERVE_TOKENS
    assert row["tokens_est"] < prompt_tokens + pin.max_tokens


def test_model_request_is_triager_only_and_bounds_taint():
    request = ModelCallRequest(
        run_id="run-1",
        step="triage",
        role="triager",
        messages=[{"role": "user", "content": "Example issue"}],
        sampling=Sampling(),
        taint=2,
        source="github_issue",
    )

    assert request.role == "triager"
    with pytest.raises(ValidationError):
        ModelCallRequest.model_validate({**request.model_dump(), "taint": 4})


def test_model_settings_read_key_from_environment_without_repr_leak(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-only-value")

    settings = Settings.from_env()

    assert settings.groq_api_key == "test-only-value"
    assert "test-only-value" not in repr(settings)


def test_model_settings_reject_non_allowlisted_host(monkeypatch):
    monkeypatch.setenv("GROQ_BASE_URL", "https://api.groq.com.attacker.invalid/v1")

    with pytest.raises(ValueError, match="MODELS_FREE_HOSTS"):
        Settings.from_env()


def test_toml_pool_registry_selects_allowlisted_free_model(monkeypatch, tmp_path):
    config = tmp_path / "model-pools.toml"
    config.write_text(
        "[pools.openrouter]\n"
        'base_url = "https://openrouter.ai/api/v1"\n'
        'key_env = "OPENROUTER_API_KEY"\n'
        'allowed_models = ["meta/muse-ember-1.1:free"]\n'
        'adapter = "openrouter"\n'
        "extra_fields = { provider = { allow_fallbacks = false } }\n"
        "\n[pools.openrouter.limits]\n"
        "rpm = 20\n"
    )
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv(
        "MODELS_FREE_HOSTS", "https://api.groq.com,https://openrouter.ai"
    )
    monkeypatch.setenv("TRIAGER_POOL", "openrouter")
    monkeypatch.setenv("TRIAGER_MODEL", "meta/muse-ember-1.1:free")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")

    settings = Settings.from_env()
    authority = settings.validate_model_config()
    selected = authority.pin_for("triager")
    pool = authority.pool_for(selected)

    assert selected.pool == "openrouter"
    assert selected.model == "meta/muse-ember-1.1:free"
    assert pool.key_env == "OPENROUTER_API_KEY"
    assert pool.rpm == 20
    assert pool.extra_fields == {"provider": {"allow_fallbacks": False}}
    assert authority.key_for(pool) == "openrouter-test-key"
    assert "openrouter-test-key" not in repr(settings)


def test_model_client_routes_pool_key_body_and_ledger_without_failover(
    monkeypatch, tmp_path
):
    config = tmp_path / "model-pools.toml"
    config.write_text(
        "[pools.openrouter]\n"
        'base_url = "https://openrouter.ai/api/v1"\n'
        'key_env = "OPENROUTER_API_KEY"\n'
        'allowed_models = ["meta/muse-ember-1.1:free"]\n'
        'adapter = "openrouter"\n'
        "extra_fields = { provider = { allow_fallbacks = false } }\n"
    )
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv(
        "MODELS_FREE_HOSTS", "https://api.groq.com,https://openrouter.ai"
    )
    monkeypatch.setenv("TRIAGER_POOL", "openrouter")
    monkeypatch.setenv("TRIAGER_MODEL", "meta/muse-ember-1.1:free")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")
    sent = []

    def provider(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200,
            json={
                "model": "meta/muse-ember-1.1:free",
                "choices": [{"message": {"content": "Fixture completion"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    client, _ = make_client(tmp_path, provider)
    outcome = client.call(model_request())

    assert outcome.outcome == "completed"
    assert outcome.provider == "openrouter"
    assert sent[0].url == "https://openrouter.ai/api/v1/chat/completions"
    assert sent[0].headers["authorization"] == "Bearer openrouter-test-key"
    assert json.loads(sent[0].content)["provider"] == {"allow_fallbacks": False}
    assert outcome.request_id != (
        "mc-0db94ff5788843642b640d5cbbffa0c2532ff8e04b9f3d9af2053385d4b09b62"
    )
    with client.store.connection() as connection:
        row = connection.execute(
            "SELECT pool, state FROM call_attempt WHERE request_id = ?",
            (outcome.request_id,),
        ).fetchone()
        receipt = connection.execute(
            "SELECT action FROM side_effect_receipt WHERE idempotency_key = ?",
            (f"{outcome.request_id}:1",),
        ).fetchone()
    assert tuple(row) == ("openrouter", "completed")
    assert receipt["action"] == "openrouter.chat_completion"


def test_openrouter_provider_error_redacts_its_configured_key(monkeypatch, tmp_path):
    config = tmp_path / "model-pools.toml"
    config.write_text(
        "[pools.openrouter]\n"
        'base_url = "https://openrouter.ai/api/v1"\n'
        'key_env = "OPENROUTER_API_KEY"\n'
        'allowed_models = ["meta/muse-ember-1.1:free"]\n'
        'adapter = "openrouter"\n'
    )
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv(
        "MODELS_FREE_HOSTS", "https://api.groq.com,https://openrouter.ai"
    )
    monkeypatch.setenv("TRIAGER_POOL", "openrouter")
    monkeypatch.setenv("TRIAGER_MODEL", "meta/muse-ember-1.1:free")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-private-key")

    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "rejected openrouter-private-key"}},
        )

    client, _ = make_client(tmp_path, provider)
    outcome = client.call(model_request())

    assert outcome.error_code == "provider_http_400"
    assert outcome.reason is not None
    assert "openrouter-private-key" not in outcome.reason
    assert "[REDACTED]" in outcome.reason


def test_openrouter_adapter_placeholder_fixtures_are_not_groq_tool_errors():
    fixture = json.loads(
        (
            Path(__file__).with_name("fixtures") / "provider_adapters_placeholder.json"
        ).read_text()
    )
    assert fixture["notice"].startswith("PLACEHOLDER")
    adapter = adapter_for("openrouter")
    quota_response = httpx.Response(429, json=fixture["openrouter_quota_exhausted"])
    rate_response = httpx.Response(429, json=fixture["openrouter_rate_limited"])
    fixed_now = FIXED_NOW

    quota = adapter.quota(
        fixture["openrouter_quota_exhausted"], quota_response, fixed_now
    )
    retry_after = adapter.retry_after(
        fixture["openrouter_rate_limited"], rate_response, fixed_now
    )
    tool_error = adapter.tool_call_failure(fixture["openrouter_tool_error"], True)

    assert quota == (datetime(2026, 10, 31, tzinfo=UTC), "day_requests", "body")
    assert retry_after == (None, 5.0)
    assert tool_error is None


def test_named_pool_locks_do_not_block_each_other(tmp_path):
    settings = replace(
        Settings.from_env(), models_sqlite_path=str(tmp_path / "models.sqlite")
    )
    store = Store(settings)

    with (
        store.try_provider_slot("groq") as groq_slot,
        store.try_provider_slot("openrouter") as other_slot,
    ):
        assert groq_slot
        assert other_slot
    assert store._provider_lock_path.name == "models.sqlite.provider.lock"
    assert (tmp_path / "models.sqlite.openrouter.provider.lock").exists()


def test_openrouter_pool_rejects_non_free_model(monkeypatch, tmp_path):
    config = tmp_path / "model-pools.toml"
    config.write_text(
        "[pools.openrouter]\n"
        'base_url = "https://openrouter.ai/api/v1"\n'
        'key_env = "OPENROUTER_API_KEY"\n'
        'allowed_models = ["meta/muse-ember-1.1"]\n'
    )
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv(
        "MODELS_FREE_HOSTS", "https://api.groq.com,https://openrouter.ai"
    )
    monkeypatch.setenv("TRIAGER_POOL", "openrouter")
    monkeypatch.setenv("TRIAGER_MODEL", "meta/muse-ember-1.1")

    with pytest.raises(ValueError, match=":free suffix"):
        Settings.from_env()


def test_model_outcome_is_a_single_flat_pydantic_model():
    outcome = ModelOutcome(
        outcome="completed",
        request_id="mc-example",
        decided_at=datetime(2026, 10, 30, tzinfo=UTC),
        model_pinned="openai/gpt-oss-20b",
        run_id="run-1",
        step="triage",
        text="completed",
    )

    assert outcome.outcome == "completed"


def test_model_outcome_requires_status_specific_fields():
    base = {
        "request_id": "mc-example",
        "decided_at": FIXED_NOW,
        "model_pinned": MODEL,
        "run_id": "run-1",
        "step": "triage",
    }
    invalid_outcomes = (
        {"outcome": "completed"},
        {"outcome": "quota_exhausted", "scope": "day_requests"},
        {
            "outcome": "quota_exhausted",
            "retry_at": FIXED_NOW,
        },
        {"outcome": "throttled"},
        {"outcome": "failed", "error_code": "provider_error"},
        {"outcome": "ledger_unavailable", "reason": "store is down"},
    )

    for fields in invalid_outcomes:
        with pytest.raises(ValidationError):
            ModelOutcome(**base, **fields)


def test_model_outcome_allows_tool_call_only_completion():
    outcome = ModelOutcome(
        outcome="completed",
        request_id="mc-example",
        decided_at=FIXED_NOW,
        model_pinned=MODEL,
        run_id="run-1",
        step="triage",
        tool_calls=[{"id": "call-1"}],
    )

    assert outcome.text is None
    assert outcome.tool_calls == [{"id": "call-1"}]


def test_duplicate_model_call_returns_cached_completion_and_logs_fields(
    tmp_path, caplog, monkeypatch
):
    calls = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-oss-20b",
                "choices": [
                    {"message": {"content": "Example triage", "tool_calls": []}}
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    monkeypatch.setenv("GROQ_API_KEY", "test-only-value")
    client, _ = make_client(tmp_path, provider)
    request = model_request(content="Private issue body")

    with caplog.at_level(logging.INFO, logger="services.workflow.app.models.client"):
        first = client.call(request)
        replay = client.call(request)

    assert first.outcome == "completed"
    assert replay.model_dump() == first.model_dump()
    assert replay.text == "Example triage"
    assert calls == 1
    call_records = [
        record
        for record in caplog.records
        if record.getMessage().startswith("model_call ")
    ]
    assert any(
        record.model_pinned == MODEL
        and record.decided_at
        and record.started_at
        and record.finished_at
        and '"model_pinned":"openai/gpt-oss-20b"' in record.getMessage()
        and '"decided_at":"2026-10-30T12:00:00Z"' in record.getMessage()
        for record in call_records
    )
    assert all(
        "Private issue body" not in record.getMessage() for record in caplog.records
    )
    assert "test-only-value" not in caplog.text


def test_tool_schemas_are_sent_and_part_of_the_cached_request_identity(tmp_path):
    bodies = []

    def provider(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "completed"}}],
            },
        )

    client, _ = make_client(tmp_path, provider)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "bash",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                },
            },
        }
    ]
    required = model_request().model_copy(
        update={"tools": tools, "tool_choice": "required"}
    )
    auto = required.model_copy(update={"tool_choice": "auto"})

    first = client.call(required)
    replay = client.call(required)
    different_choice = client.call(auto)

    assert replay.request_id == first.request_id
    assert different_choice.request_id != first.request_id
    assert len(bodies) == 2
    assert bodies[0]["tools"] == tools
    assert bodies[0]["tool_choice"] == "required"
    assert bodies[1]["tool_choice"] == "auto"


def test_short_429_retries_once_on_the_same_pinned_model(tmp_path):
    requests = []
    sleeps = []

    def provider(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "5"},
                json={"error": {"code": "rate_limit_exceeded"}},
            )
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "completed"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            },
        )

    client, _ = make_client(tmp_path, provider, sleep=sleeps.append)
    result = client.call(model_request())

    assert result.outcome == "completed"
    assert result.retry_count == 1
    assert [request.url.path for request in requests] == [
        "/openai/v1/chat/completions",
        "/openai/v1/chat/completions",
    ]
    assert [json.loads(request.content)["model"] for request in requests] == [
        MODEL,
        MODEL,
    ]
    assert sleeps == [5.0]


def test_provider_500_returns_retryable_outcome_and_retries_same_model(tmp_path):
    calls = 0
    models = []

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        models.append(json.loads(request.content)["model"])
        if calls == 1:
            return httpx.Response(
                500,
                headers={"Retry-After": "7"},
                json={"error": "server_error"},
            )
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "recovered"}}],
            },
        )

    client, _ = make_client(tmp_path, provider)
    request = model_request()

    first = client.call(request)
    second = client.call(request)

    assert first.outcome == "throttled"
    assert first.retry_in == 7
    assert first.error_code == "provider_http_500"
    assert second.outcome == "completed"
    assert second.retry_count == 1
    assert models == [MODEL, MODEL]
    assert calls == 2


def test_provider_400_body_is_redacted_truncated_and_logged(
    tmp_path, caplog, monkeypatch
):
    groq_key = "test-only-groq-key"
    provider_token = "provider-private-token"
    monkeypatch.setenv("GROQ_API_KEY", groq_key)

    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": (
                        "invalid tool-call history "
                        f"Bearer {provider_token} " + ("detail " * 500)
                    ),
                    "api_key": groq_key,
                    "authorization": f"Bearer {provider_token}",
                }
            },
        )

    client, _ = make_client(tmp_path, provider)
    with caplog.at_level(logging.INFO, logger="services.workflow.app.models.client"):
        result = client.call(model_request())

    assert result.outcome == "failed"
    assert result.error_code == "provider_http_400"
    assert result.reason is not None
    assert "invalid tool-call history" in result.reason
    error_body = result.reason.partition("response body: ")[2]
    assert error_body
    assert len(error_body.encode("utf-8")) <= 2048
    assert "truncated" in error_body
    assert groq_key not in result.reason
    assert provider_token not in result.reason
    assert "invalid tool-call history" in caplog.text
    assert groq_key not in caplog.text
    assert provider_token not in caplog.text


@pytest.mark.parametrize(
    "code, message, expected",
    [
        (
            "tool_use_failed",
            "tool call validation failed: missing command",
            "tool_call_validation_failed",
        ),
        ("invalid_request_error", "unsupported request parameter", "provider_http_400"),
        ("invalid_request_error", "tool call validation failed", "provider_http_400"),
        ("tool_use_failed", "unrelated request error", "provider_http_400"),
    ],
)
def test_groq_tool_validation_failure_preserves_sanitized_body(
    tmp_path, code, message, expected
):
    def provider(request):
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": code,
                    "message": message + "; Bearer private-token",
                    "failed_generation": "invalid generated tool call",
                }
            },
        )

    client, _ = make_client(tmp_path, provider)
    result = client.call(
        model_request().model_copy(
            update={
                "role": "reproducer",
                "tools": [{"type": "function"}],
            }
        )
    )

    assert result.error_code == expected
    assert result.http_status == 400
    assert message in result.reason
    assert "private-token" not in result.reason
    if expected == "tool_call_validation_failed":
        assert "invalid generated tool call" not in result.reason
        assert "invalid generated tool call" in result.provider_error_body
        assert "private-token" not in result.provider_error_body


def test_connect_error_returns_retryable_outcome_and_retries_same_model(tmp_path):
    calls = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "recovered"}}],
            },
        )

    client, _ = make_client(tmp_path, provider)
    request = model_request()

    first = client.call(request)
    second = client.call(request)

    assert first.outcome == "throttled"
    assert first.retry_in == 5
    assert first.error_code == "provider_unavailable"
    assert second.outcome == "completed"
    assert second.retry_count == 1
    assert calls == 2


def test_503_uses_same_pinned_model_for_one_fitting_retry(tmp_path):
    calls = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, headers={"Retry-After": "2"})
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "completed"}}],
            },
        )

    client, _ = make_client(tmp_path, provider)

    assert client.call(model_request()).outcome == "completed"
    assert calls == 2


def test_retry_after_throttle_uses_same_identity_and_counts_retry(tmp_path):
    calls = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "90"})
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "resumed"}}],
            },
        )

    client, _ = make_client(tmp_path, provider)
    request = model_request()

    assert client.call(request).outcome == "throttled"
    resumed = client.call(request)

    assert resumed.outcome == "completed"
    assert resumed.retry_count == 1
    assert calls == 2


def test_provider_quota_result_carries_retry_at_and_scope(tmp_path):
    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={
                "error": "quota_exhausted",
                "model": MODEL,
                "retry_at": "2026-10-31T00:00:00Z",
                "scope": "day_tokens",
            },
        )

    client, _ = make_client(tmp_path, provider)
    result = client.call(model_request())

    assert result.outcome == "quota_exhausted"
    assert result.retry_at == datetime(2026, 10, 31, tzinfo=UTC)
    assert result.scope == "day_tokens"


@pytest.mark.parametrize("retry_after", ["inf", "Infinity", "1e999", "nan"])
def test_nonfinite_retry_after_falls_back_to_finite_delay(tmp_path, retry_after):
    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": retry_after},
            json={"error": {"code": "rate_limit_exceeded"}},
        )

    client, _ = make_client(tmp_path, provider)

    result = client.call(model_request())

    assert result.outcome == "throttled"
    assert result.retry_in == 5


def test_nonfinite_quota_retry_after_does_not_raise_or_leave_reserved_attempt(
    tmp_path,
):
    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": "Infinity"},
            json={"error": "quota_exhausted", "scope": "day_tokens"},
        )

    client, _ = make_client(tmp_path, provider)
    result = client.call(model_request())

    assert result.outcome == "throttled"
    assert result.retry_in == 5
    with client.store.connection() as connection:
        attempts = connection.execute(
            "SELECT state FROM call_attempt WHERE request_id = ?",
            (result.request_id,),
        ).fetchall()
    assert attempts
    assert {attempt["state"] for attempt in attempts} == {"throttled"}


def test_nonfinite_body_retry_in_falls_back_to_finite_delay(tmp_path):
    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            content=json.dumps(
                {"error": {"code": "rate_limit_exceeded"}, "retry_in": float("nan")},
                allow_nan=True,
            ),
            headers={"Content-Type": "application/json"},
        )

    client, _ = make_client(tmp_path, provider)

    result = client.call(model_request())

    assert result.outcome == "throttled"
    assert result.retry_in == 5


def test_retry_delay_contracts_reject_nonfinite_values():
    for value in (float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            ModelOutcome(
                outcome="throttled",
                request_id="mc-example",
                decided_at=FIXED_NOW,
                model_pinned=MODEL,
                run_id="run-1",
                step="triage",
                retry_in=value,
            )
        with pytest.raises(ValidationError):
            IssueRunResult(
                issue_id="issue-1",
                round_id="round-1",
                event_id="event-1",
                run_id="run-1",
                proposal_id="proposal-1",
                status="throttled",
                retry_in=value,
            )


def test_429_that_does_not_fit_returns_throttled_without_retry(tmp_path):
    calls = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "30"},
            json={"error": {"code": "rate_limit_exceeded"}},
        )

    monotonic_values = iter((0.0, 0.0, 20.0))
    client, _ = make_client(
        tmp_path,
        provider,
        monotonic=lambda: next(monotonic_values),
    )
    result = client.call(model_request())

    assert result.outcome == "throttled"
    assert result.retry_in == 30
    assert calls == 1


def test_sampling_above_role_max_is_rejected_without_provider_call(tmp_path):
    calls = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    client, _ = make_client(tmp_path, provider)
    request = model_request().model_copy(update={"sampling": Sampling(max_tokens=2048)})
    result = client.call(request)

    assert result.outcome == "failed"
    assert result.error_code == "max_tokens_exceeded"
    assert calls == 0


def test_taint_and_prompt_caps_refuse_before_provider_call(tmp_path):
    calls = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500)

    client, _ = make_client(tmp_path, provider, triager_prompt_token_cap=1)
    prompt_too_long = client.call(model_request())
    tainted_feedback = client.call(
        ModelCallRequest(
            run_id="run-feedback",
            step="triage",
            role="triager",
            messages=[{"role": "user", "content": "Feedback"}],
            sampling=Sampling(),
            taint=2,
            source="user_feedback",
        )
    )

    assert prompt_too_long.error_code == "prompt_too_long"
    assert tainted_feedback.error_code == "taint_refused"
    assert calls == 0


@pytest.mark.parametrize(
    ("usage", "content"),
    [
        ({"prompt_tokens": "abc", "completion_tokens": 1}, "Example triage"),
        ([], "Example triage"),
        ({"prompt_tokens": float("inf"), "completion_tokens": 1}, "Example"),
        ({"prompt_tokens": 10**30, "completion_tokens": 1}, "Example"),
        ({"prompt_tokens": 1, "completion_tokens": 1}, float("nan")),
        ({"prompt_tokens": 1, "completion_tokens": 1}, None),
    ],
    ids=[
        "string-token",
        "list-usage",
        "infinite-token",
        "huge-token",
        "nan-content",
        "missing-content-and-tools",
    ],
)
def test_malformed_provider_response_settles_reserved_attempt(tmp_path, usage, content):
    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(
                {
                    "model": MODEL,
                    "choices": [{"message": {"content": content}}],
                    "usage": usage,
                },
                allow_nan=True,
            ),
            headers={"Content-Type": "application/json"},
        )

    client, _ = make_client(tmp_path, provider)

    result = client.call(model_request())

    assert result.outcome == "failed"
    assert result.error_code == "invalid_provider_response"
    with client.store.connection() as connection:
        attempts = connection.execute(
            "SELECT state FROM call_attempt WHERE request_id = ?",
            (result.request_id,),
        ).fetchall()
    assert [attempt["state"] for attempt in attempts] == ["failed"]


def test_non_http_provider_exception_settles_reserved_attempt(tmp_path):
    def provider(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("provider adapter failed")

    client, _ = make_client(tmp_path, provider)

    result = client.call(model_request())

    assert result.outcome == "failed"
    assert result.error_code == "provider_processing_error"
    with client.store.connection() as connection:
        attempts = connection.execute(
            "SELECT state FROM call_attempt WHERE request_id = ?",
            (result.request_id,),
        ).fetchall()
    assert [attempt["state"] for attempt in attempts] == ["failed"]


@pytest.mark.parametrize(
    ("response", "error_code"),
    [
        (
            {
                "model": "another/model",
                "choices": [{"message": {"content": "must not be used"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            },
            "model_mismatch",
        ),
        ({"model": MODEL, "choices": []}, "invalid_provider_response"),
    ],
)
@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
def test_terminal_provider_failure_replays_without_sending(
    tmp_path, response, error_code, legacy
):
    calls = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=response)

    client, _ = make_client(tmp_path, provider)
    first = client.call(model_request())
    if legacy:
        with client.store.connection() as connection:
            connection.execute("ALTER TABLE call_attempt DROP COLUMN failure_json")
    restarted, _ = make_client(tmp_path, provider)
    second = restarted.call(model_request())

    assert first.outcome == "failed"
    assert first.error_code == error_code
    assert second.outcome == "failed"
    assert second.error_code == error_code
    if not legacy:
        assert second == first
    assert calls == 1


def test_token_window_quota_returns_minute_scope_before_provider_call(tmp_path):
    calls = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "completed"}}],
            },
        )

    client, _ = make_client(
        tmp_path,
        provider,
        triager_prompt_token_cap=100,
        groq_tpm=1200,
    )
    # Each call reserves prompt estimate + OUTPUT_RESERVE_TOKENS (270 here),
    # so four calls fit the 1,200 TPM window and the fifth is stopped locally.
    for index in range(4):
        assert client.call(model_request(run_id=f"run-{index}")).outcome == "completed"

    result = client.call(model_request(run_id="run-over"))

    assert result.outcome == "quota_exhausted"
    assert result.scope == "minute_tokens"
    assert calls == 4


def test_daily_quota_exhaustion_is_not_cached_and_retry_after_reset_calls_provider(
    tmp_path,
):
    calls = 0
    current = [FIXED_NOW]

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "completed"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            },
        )

    client, _ = make_client(
        tmp_path,
        provider,
        now=lambda: current[0],
        groq_rpd=1,
    )
    assert client.call(model_request(run_id="run-first")).outcome == "completed"

    stopped = client.call(model_request(run_id="run-second"))
    assert stopped.outcome == "quota_exhausted"
    assert stopped.scope == "day_requests"
    assert stopped.retry_at == datetime(2026, 10, 31, tzinfo=UTC)
    assert calls == 1

    current[0] = datetime(2026, 10, 31, 0, 1, tzinfo=UTC)
    resumed = client.call(model_request(run_id="run-second"))
    assert resumed.outcome == "completed"
    assert calls == 2


@pytest.mark.parametrize("profile", ["local", "compose"])
def test_model_authority_enforces_role_pins_caps_and_shared_rates(
    tmp_path, monkeypatch, profile
):
    monkeypatch.setenv("MODEL_AUTHORITY_PROFILE", profile)
    sent = []

    def provider(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append((body["model"], body["max_tokens"]))
        return httpx.Response(
            200,
            json={"model": body["model"], "choices": [{"message": {"content": "ok"}}]},
        )

    client, _ = make_client(tmp_path, provider)
    pool = client.authority.pool
    assert (pool.rpm, pool.tpm, pool.rpd, pool.tpd) == (30, 8000, 1000, 200000)
    assert pool.base_url == "https://api.groq.com/openai/v1"

    with pytest.raises(ValueError, match="not authorized"):
        client.call(model_request().model_copy(update={"model": "unconfigured/model"}))
    assert sent == []

    expected = [
        ("triager", 1024, 6000),
        ("reproducer", 1200, 5500),
        ("fixer", 1500, 5500),
        ("tester", 1024, 5500),
    ]
    for role, max_tokens, prompt_cap in expected:
        pin = client.authority.pin_for(role)
        expected_model = (
            MODEL if profile == "local" or role == "triager" else "qwen/qwen3.8-27b"
        )
        assert (pin.model, pin.max_tokens, pin.prompt_token_cap) == (
            expected_model,
            max_tokens,
            prompt_cap,
        )

        request = model_request(run_id=f"run-{role}").model_copy(update={"role": role})
        too_many_tokens = request.model_copy(
            update={"sampling": Sampling(max_tokens=max_tokens + 1)}
        )
        assert client.call(too_many_tokens).error_code == "max_tokens_exceeded"
        oversized = [{"role": "user", "content": "x" * (4 * prompt_cap)}]
        long_prompt = request.model_copy(update={"messages": oversized})
        assert client.call(long_prompt).error_code == "prompt_too_long"
        assert client.call(request).outcome == "completed"
        assert sent[-1] == (expected_model, max_tokens)

    assert len(sent) == len(expected)


def test_model_authority_rejects_unconfigured_pin_through_settings(monkeypatch):
    monkeypatch.setenv("FIXER_MODEL", "unconfigured/model")
    with pytest.raises(ValueError, match="configured free Groq model"):
        Settings.from_env()


def test_fixer_cannot_use_another_roles_model_or_exceed_its_output_cap(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MODEL_AUTHORITY_PROFILE", "compose")

    def provider(_: httpx.Request) -> httpx.Response:
        pytest.fail("rejected requests must not reach the provider")

    client, _ = make_client(tmp_path, provider)
    triager = client.authority.pin_for("triager")
    fixer = client.authority.pin_for("fixer")
    assert fixer.model != triager.model
    request = model_request().model_copy(update={"role": "fixer"})
    with pytest.raises(ValueError, match="not authorized for role: fixer"):
        client.call(request.model_copy(update={"model": triager.model}))

    over_cap = request.model_copy(
        update={
            "model": fixer.model,
            "sampling": Sampling(max_tokens=fixer.max_tokens + 1),
        }
    )
    assert client.call(over_cap).error_code == "max_tokens_exceeded"


def test_model_authority_rejects_cached_request_under_current_policy(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MODEL_AUTHORITY_PROFILE", "compose")

    def provider(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={"model": body["model"], "choices": [{"message": {"content": "ok"}}]},
        )

    client, _ = make_client(tmp_path, provider, fixer_max_tokens=128)
    request = model_request().model_copy(
        update={"role": "fixer", "sampling": Sampling(max_tokens=128)}
    )
    completed = client.call(request)
    assert completed.outcome == "completed"

    def unused_provider(_: httpx.Request) -> httpx.Response:
        pytest.fail("rejected requests must not reach the provider")

    restarted, _ = make_client(tmp_path, unused_provider, fixer_max_tokens=127)
    rejected = restarted.call(request)
    assert rejected.request_id == completed.request_id
    assert rejected.outcome == "failed"
    assert rejected.error_code == "max_tokens_exceeded"
    assert rejected.reason == "requested max_tokens exceeds the configured role limit"

    triager_model = restarted.authority.pin_for("triager").model
    wrong_model = request.model_copy(
        update={"model": triager_model, "sampling": Sampling(max_tokens=127)}
    )
    with pytest.raises(
        ValueError, match="requested model is not authorized for role: fixer"
    ):
        restarted.call(wrong_model)


def test_lost_provider_response_keeps_reservation_and_blocks_resend(tmp_path):
    sends = 0

    def provider(request):
        nonlocal sends
        sends += 1
        raise httpx.ReadTimeout("lost response after send")

    client, _ = make_client(tmp_path, provider, groq_rpd=1)
    request = model_request()
    first = client.call(request)
    restarted, _ = make_client(tmp_path, provider, groq_rpd=1)
    replay = restarted.call(request)
    unrelated = restarted.call(model_request(run_id="run-2"))

    assert first.outcome == replay.outcome == "failed"
    assert first.error_code == replay.error_code == "provider_outcome_unknown"
    assert first.request_id == replay.request_id
    assert unrelated.outcome == "quota_exhausted"
    assert unrelated.scope == "day_requests"
    assert sends == 1
    with restarted.store.connection() as connection:
        receipt = connection.execute(
            "SELECT outcome FROM side_effect_receipt"
        ).fetchone()
    assert receipt["outcome"] == "outcome_unknown"


@pytest.mark.parametrize("sent", [False, True], ids=["before-send", "after-send"])
def test_interrupted_attempt_recovers_only_if_send_never_started(
    tmp_path, monkeypatch, sent
):
    class WorkerStopped(BaseException):
        pass

    sends = 0
    clock = FIXED_NOW

    def provider(request):
        nonlocal sends
        sends += 1
        if sent:
            raise WorkerStopped
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "completed"}}],
            },
        )

    client, _ = make_client(tmp_path, provider, now=lambda: clock, groq_rpd=1)
    if not sent:

        def stop_before_send(**kwargs):
            raise WorkerStopped

        monkeypatch.setattr(client.store, "mark_sent", stop_before_send)

    with pytest.raises(WorkerStopped):
        client.call(model_request())

    restored, _ = make_client(tmp_path, provider, now=lambda: clock, groq_rpd=1)
    for _ in range(3):
        outcome = restored.call(model_request())
        if outcome.outcome != "throttled":
            break
        assert outcome.retry_in is not None
        clock += timedelta(seconds=outcome.retry_in)

    assert sends == 1
    if sent:
        assert outcome.outcome == "failed"
        assert outcome.error_code == "provider_outcome_unknown"
    else:
        assert outcome.outcome == "completed"
        assert not restored.store.mark_sent(
            request_id=outcome.request_id, retry_ordinal=1
        )


def test_legacy_interrupted_reservation_is_migrated_conservatively(tmp_path):
    class WorkerStopped(BaseException):
        pass

    sends = 0

    def provider(request):
        nonlocal sends
        sends += 1
        raise WorkerStopped

    client, _ = make_client(tmp_path, provider)
    request = model_request()
    with pytest.raises(WorkerStopped):
        client.call(request)
    with client.store.connection() as connection:
        connection.execute("DROP VIEW side_effect_receipt")
        connection.execute("ALTER TABLE call_attempt DROP COLUMN send_phase")

    restarted, _ = make_client(
        tmp_path, provider, now=lambda: FIXED_NOW + timedelta(minutes=5)
    )
    result = restarted.call(request)
    assert result.error_code == "provider_outcome_unknown"
    assert sends == 1
    with restarted.store.connection() as connection:
        receipt = connection.execute(
            "SELECT outcome FROM side_effect_receipt"
        ).fetchone()
    assert receipt["outcome"] == "outcome_unknown"


def test_pool_allows_only_one_active_call_between_workers(tmp_path):
    entered = Event()
    release = Event()
    sends = []
    clock = FIXED_NOW

    def provider(request):
        body = json.loads(request.content)
        prompt = body["messages"][0]["content"]
        sends.append(prompt)
        if prompt == "first app":
            entered.set()
            assert release.wait(5), "test did not release the fake provider"
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": prompt}}],
            },
        )

    first_worker, _ = make_client(tmp_path, provider, now=lambda: clock)
    second_worker, _ = make_client(tmp_path, provider, now=lambda: clock)
    cached_request = model_request(run_id="cached", content="cached app")
    cached = first_worker.call(cached_request)
    assert cached.outcome == "completed"
    first = model_request(content="first app")
    second = model_request(run_id="run-2", content="second app").model_copy(
        update={"role": "fixer", "target": "example/second/issues/1"}
    )

    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(first_worker.call, first)
        try:
            assert entered.wait(5), "fake provider never received the first call"
            duplicate = second_worker.call(first)
            blocked = second_worker.call(second)
            clock += timedelta(minutes=5)
            late_blocked = second_worker.call(second)

            assert [duplicate.outcome, blocked.outcome, late_blocked.outcome] == [
                "throttled",
                "throttled",
                "throttled",
            ]
            assert blocked.request_id == late_blocked.request_id
            assert blocked.error_code == "provider_pool_busy"
            assert blocked.retry_in > 0
            assert second_worker.call(cached_request) == cached
            assert sends == ["cached app", "first app"]
            with second_worker.store.connection() as connection:
                attempts = connection.execute(
                    "SELECT run_id, state FROM call_attempt ORDER BY run_id"
                ).fetchall()
            assert [tuple(attempt) for attempt in attempts] == [
                ("cached", "completed"),
                ("run-1", "reserved"),
            ]
        finally:
            release.set()
        completed = pending.result(timeout=5)

    assert completed.outcome == "completed"
    assert second_worker.call(first) == completed
    assert second_worker.call(second).outcome == "completed"
    assert sends == ["cached app", "first app", "second app"]


def test_pool_recovers_an_interrupted_send_and_retains_its_quota_charge(tmp_path):
    class WorkerStopped(BaseException):
        pass

    sends = 0
    clock = FIXED_NOW

    def provider(request):
        nonlocal sends
        sends += 1
        if sends == 1:
            raise WorkerStopped
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "completed"}}],
            },
        )

    owner, _ = make_client(tmp_path, provider, now=lambda: clock, groq_rpd=2)
    with pytest.raises(WorkerStopped):
        owner.call(model_request())

    worker, _ = make_client(tmp_path, provider, now=lambda: clock, groq_rpd=2)
    different_request = model_request(run_id="run-2")
    assert worker.call(different_request).outcome == "throttled"
    assert sends == 1

    clock += timedelta(minutes=5)
    assert worker.call(different_request).outcome == "completed"
    assert worker.call(model_request()).error_code == "provider_outcome_unknown"
    exhausted = worker.call(model_request(run_id="run-3"))
    assert exhausted.outcome == "quota_exhausted"
    assert exhausted.scope == "day_requests"
    assert sends == 2


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": 30, "completion_tokens": 20},
        {"prompt_tokens": 30},
        None,
    ],
)
def test_strict_admission_settles_only_complete_provider_usage(tmp_path, usage):
    sends = []

    def provider(request):
        sends.append(json.loads(request.content)["max_tokens"])
        response = {
            "model": MODEL,
            "choices": [{"message": {"content": "completed"}}],
        }
        if usage is not None:
            response["usage"] = usage
        return httpx.Response(200, json=response)

    worker, _ = make_client(
        tmp_path, provider, models_budget_mode="strict", groq_tpd=2600
    )
    request = model_request(content="Unicode prompt: नमस्ते 🧪")
    first = worker.call(request)
    assert first.outcome == "completed"
    with worker.store.connection() as connection:
        attempt = connection.execute(
            "SELECT tokens_est, tokens_accounted, budget_mode FROM call_attempt"
        ).fetchone()
    assert attempt["budget_mode"] == "strict"
    assert 2000 < attempt["tokens_est"] < 2600
    complete_usage = usage is not None and "completion_tokens" in usage
    assert attempt["tokens_accounted"] == (50 if complete_usage else None)

    other, _ = make_client(
        tmp_path, provider, models_budget_mode="strict", groq_tpd=2600
    )
    assert other.call(request) == first
    second = other.call(model_request(run_id="another-app"))
    if complete_usage:
        assert second.outcome == "completed"
        assert sends == [1024, 1024]
    else:
        assert second.outcome == "quota_exhausted"
        assert second.scope == "day_tokens"
        assert sends == [1024]


def test_strict_mode_does_not_mix_accounting_in_an_active_quota_window(tmp_path):
    def provider(request):
        return httpx.Response(
            200,
            json={"model": MODEL, "choices": [{"message": {"content": "completed"}}]},
        )

    legacy, _ = make_client(tmp_path, provider, models_budget_mode="p1_estimate")
    assert legacy.call(model_request()).outcome == "completed"
    clock = FIXED_NOW
    strict, _ = make_client(
        tmp_path, provider, models_budget_mode="strict", now=lambda: clock
    )
    request = model_request(run_id="strict-run")

    deferred = strict.call(request)
    assert deferred.outcome == "quota_exhausted"
    assert deferred.scope == "day_tokens"
    clock = deferred.retry_at
    assert strict.call(request).outcome == "completed"


def test_strict_mode_rejects_tool_prompts_without_a_supported_template_bound(tmp_path):
    def no_provider_call(request):
        pytest.fail("unsupported strict prompt reached the provider")

    client, _ = make_client(tmp_path, no_provider_call, models_budget_mode="strict")
    request = model_request().model_copy(
        update={
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "example"}]}
            ]
        }
    )
    result = client.call(request)
    assert result.outcome == "failed"
    assert result.error_code == "unsupported_strict_prompt"


def test_strict_admission_accounts_for_a_reported_overrun(tmp_path):
    sends = 0

    def provider(request):
        nonlocal sends
        sends += 1
        assert json.loads(request.content)["max_tokens"] == 75
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": {"content": "completed"}}],
                "usage": {
                    "prompt_tokens": 2500,
                    "completion_tokens": 40,
                    "total_tokens": 2540,
                },
            },
        )

    worker, _ = make_client(
        tmp_path, provider, models_budget_mode="strict", groq_tpd=2600
    )
    request = model_request().model_copy(update={"sampling": Sampling(max_tokens=75)})
    result = worker.call(request)
    assert result.outcome == "completed"
    with worker.store.connection() as connection:
        attempt = connection.execute(
            "SELECT tokens_est, tokens_accounted FROM call_attempt"
        ).fetchone()
        decision = connection.execute("SELECT decision FROM call_log").fetchone()[0]
    assert attempt["tokens_accounted"] == 2540 > attempt["tokens_est"]
    assert attempt["tokens_est"] < 1300
    assert decision == "usage_over_reservation"
    assert worker.call(model_request(run_id="next")).scope == "day_tokens"
    assert sends == 1


def test_legacy_cached_outcome_infers_selected_provider_without_resend(tmp_path):
    calls = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(400, json={"error": {"message": "placeholder refusal"}})

    client, _ = make_client(tmp_path, provider)
    first = client.call(model_request())
    with client.store.connection() as connection:
        stored = connection.execute(
            "SELECT failure_json FROM call_attempt WHERE request_id = ?",
            (first.request_id,),
        ).fetchone()["failure_json"]
        old_outcome = json.loads(stored)
        old_outcome.pop("provider", None)
        connection.execute(
            "UPDATE call_attempt SET failure_json = ? WHERE request_id = ?",
            (json.dumps(old_outcome), first.request_id),
        )

    restarted, _ = make_client(tmp_path, provider)
    replay = restarted.call(model_request())

    assert replay.provider == "groq"
    assert replay.request_id == first.request_id
    assert len(calls) == 1


def test_external_quota_exhaustion_does_not_fail_over(monkeypatch, tmp_path):
    config = tmp_path / "model-pools.toml"
    config.write_text(
        "[pools.openrouter]\n"
        'base_url = "https://openrouter.ai/api/v1"\n'
        'key_env = "OPENROUTER_API_KEY"\n'
        'allowed_models = ["meta/muse-ember-1.1:free"]\n'
        'adapter = "openrouter"\n'
    )
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv(
        "MODELS_FREE_HOSTS", "https://api.groq.com,https://openrouter.ai"
    )
    monkeypatch.setenv("TRIAGER_POOL", "openrouter")
    monkeypatch.setenv("TRIAGER_MODEL", "meta/muse-ember-1.1:free")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")
    fixture = json.loads(
        (
            Path(__file__).with_name("fixtures") / "provider_adapters_placeholder.json"
        ).read_text()
    )
    calls = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, json=fixture["openrouter_quota_exhausted"])

    client, _ = make_client(tmp_path, provider)
    outcome = client.call(model_request())

    assert outcome.outcome == "quota_exhausted"
    assert outcome.provider == "openrouter"
    assert outcome.scope == "day_requests"
    assert len(calls) == 1


def test_external_pool_cannot_reuse_groq_key_environment_name(monkeypatch, tmp_path):
    config = tmp_path / "model-pools.toml"
    config.write_text(
        "[pools.openrouter]\n"
        'base_url = "https://openrouter.ai/api/v1"\n'
        'key_env = "GROQ_API_KEY"\n'
        'allowed_models = ["meta/muse-ember-1.1:free"]\n'
        'adapter = "openrouter"\n'
    )
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv(
        "MODELS_FREE_HOSTS", "https://api.groq.com,https://openrouter.ai"
    )

    with pytest.raises(ValueError, match="unique to its own pool"):
        Settings.from_env()


def test_refused_external_request_counts_against_its_pool_quota(monkeypatch, tmp_path):
    config = tmp_path / "model-pools.toml"
    config.write_text(
        "[pools.openrouter]\n"
        'base_url = "https://openrouter.ai/api/v1"\n'
        'key_env = "OPENROUTER_API_KEY"\n'
        'allowed_models = ["meta/muse-ember-1.1:free"]\n'
        'adapter = "openrouter"\n'
        "rpd = 1\n"
    )
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv(
        "MODELS_FREE_HOSTS", "https://api.groq.com,https://openrouter.ai"
    )
    monkeypatch.setenv("TRIAGER_POOL", "openrouter")
    monkeypatch.setenv("TRIAGER_MODEL", "meta/muse-ember-1.1:free")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")
    calls = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(400, json={"error": {"message": "placeholder refusal"}})

    client, _ = make_client(tmp_path, provider)
    first = client.call(model_request(run_id="refused-1"))
    second = client.call(model_request(run_id="refused-2"))

    assert first.error_code == "provider_http_400"
    assert second.outcome == "quota_exhausted"
    assert second.scope == "day_requests"
    assert len(calls) == 1


def test_external_pool_request_identity_changes_with_extra_fields(
    monkeypatch, tmp_path
):
    config = tmp_path / "model-pools.toml"

    def write_config(allow_fallbacks: bool) -> None:
        config.write_text(
            "[pools.openrouter]\n"
            'base_url = "https://openrouter.ai/api/v1"\n'
            'key_env = "OPENROUTER_API_KEY"\n'
            'allowed_models = ["meta/muse-ember-1.1:free"]\n'
            'adapter = "openrouter"\n'
            f"extra_fields = {{ provider = {{ allow_fallbacks = {str(allow_fallbacks).lower()} }} }}\n"
        )

    write_config(False)
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv(
        "MODELS_FREE_HOSTS", "https://api.groq.com,https://openrouter.ai"
    )
    monkeypatch.setenv("TRIAGER_POOL", "openrouter")
    monkeypatch.setenv("TRIAGER_MODEL", "meta/muse-ember-1.1:free")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")
    calls = []

    def provider(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "model": "meta/muse-ember-1.1:free",
                "choices": [{"message": {"content": "Fixture completion"}}],
            },
        )

    first_client, _ = make_client(tmp_path, provider)
    first = first_client.call(model_request())
    write_config(True)
    second_client, _ = make_client(tmp_path, provider)
    second = second_client.call(model_request())

    assert first.request_id != second.request_id
    assert len(calls) == 2


def test_compose_requires_keys_only_for_pools_selected_by_roles(monkeypatch, tmp_path):
    config = tmp_path / "model-pools.toml"
    config.write_text(
        "[pools.openrouter]\n"
        'base_url = "https://openrouter.ai/api/v1"\n'
        'key_env = "OPENROUTER_API_KEY"\n'
        'allowed_models = ["meta/muse-ember-1.1:free"]\n'
        'adapter = "openrouter"\n'
    )
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv(
        "MODELS_FREE_HOSTS", "https://api.groq.com,https://openrouter.ai"
    )
    monkeypatch.setenv("MODEL_REQUIRE_POOL_KEYS", "true")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-test-key")
    for role in ("TRIAGER", "REPRODUCER", "FIXER", "TESTER"):
        monkeypatch.setenv(f"{role}_POOL", "openrouter")
        monkeypatch.setenv(f"{role}_MODEL", "meta/muse-ember-1.1:free")

    settings = Settings.from_env()

    assert settings.validate_model_config().pin_for("triager").pool == "openrouter"


def test_compose_requires_groq_key_when_a_role_uses_groq(monkeypatch):
    monkeypatch.setenv("MODEL_REQUIRE_POOL_KEYS", "true")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    with pytest.raises(ValueError, match="TRIAGER_POOL requires a key in GROQ_API_KEY"):
        Settings.from_env()
