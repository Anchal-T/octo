"""Per-model `omit_sampling` for external model pools.

All hosts, keys and model replies below are test values (example data).
"""

import json
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from agentteam_common import Settings
from agentteam_contracts import ModelCallRequest, Sampling

from services.workflow.app.models.client import ModelClient
from services.workflow.app.models.ledger import Ledger
from services.workflow.app.models.store import Store

FIXED_NOW = datetime(2026, 10, 30, 12, tzinfo=UTC)
# Test value: an example Neon AI Gateway host, not a real endpoint.
NEON_ORIGIN = "https://example-api.ai.c-2.us-east-2.aws.neon.tech"
NEON_TEST_KEY = "neon-test-key"  # test value, not a real credential
HELIUM = "gemini-helium"
DEEPSEEK = "deepseek-v4-1-flash-1017"
POOL_HEADER = (
    "[pools.neon]\n"
    f'base_url = "{NEON_ORIGIN}/v1"\n'
    'key_env = "NEON_AI_GATEWAY_TOKEN"\n'
    f'allowed_models = ["{DEEPSEEK}", "{HELIUM}"]\n'
)
OMIT_TEMPERATURE = f'\n[pools.neon.omit_sampling]\n"{HELIUM}" = ["temperature"]\n'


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


def make_client(tmp_path, provider):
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
        sleep=lambda _: None,
    )


def use_neon_pool(monkeypatch, tmp_path, toml, model):
    tmp_path.mkdir(exist_ok=True)
    config = tmp_path / "model-pools.toml"
    config.write_text(toml)
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv("MODELS_FREE_HOSTS", f"https://api.groq.com,{NEON_ORIGIN}")
    monkeypatch.setenv("TRIAGER_POOL", "neon")
    monkeypatch.setenv("TRIAGER_MODEL", model)
    monkeypatch.setenv("NEON_AI_GATEWAY_TOKEN", NEON_TEST_KEY)


def call_neon(monkeypatch, tmp_path, toml, model):
    """Run one triager call through the Neon test pool.

    Returns the outcome, the raw request body bytes, and the stored sampling.
    """
    use_neon_pool(monkeypatch, tmp_path, toml, model)
    sent = []

    def provider(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200,
            json={
                "model": model,
                "choices": [{"message": {"content": "Fixture completion"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    client = make_client(tmp_path, provider)
    outcome = client.call(model_request())
    with client.store.connection() as connection:
        row = connection.execute(
            "SELECT sampling_json FROM call_attempt WHERE request_id = ?",
            (outcome.request_id,),
        ).fetchone()
    assert outcome.outcome == "completed"
    assert len(sent) == 1
    assert sent[0].url == f"{NEON_ORIGIN}/v1/chat/completions"
    return outcome, sent[0].content, json.loads(row["sampling_json"])


def test_omitted_temperature_is_left_out_of_body_ledger_and_identity(
    monkeypatch, tmp_path
):
    outcome, content, stored = call_neon(
        monkeypatch, tmp_path / "omit", POOL_HEADER + OMIT_TEMPERATURE, HELIUM
    )
    body = json.loads(content)

    assert "temperature" not in body
    assert body["model"] == HELIUM
    assert body["messages"] == [{"role": "user", "content": "Example issue"}]
    assert body["top_p"] == 1.0
    assert body["max_tokens"] == 1024
    assert stored == {"top_p": 1.0, "max_tokens": 1024}

    # Without the omission the same model sends temperature and gets a
    # different request identity, so a cached helium reply is never reused
    # for a body that differs from what was actually sent.
    unomitted, unomitted_content, _ = call_neon(
        monkeypatch, tmp_path / "plain", POOL_HEADER, HELIUM
    )
    assert json.loads(unomitted_content)["temperature"] == 0.2
    assert unomitted.request_id != outcome.request_id


def test_other_model_in_same_pool_keeps_temperature_and_identity(monkeypatch, tmp_path):
    outcome, content, stored = call_neon(
        monkeypatch, tmp_path / "omit", POOL_HEADER + OMIT_TEMPERATURE, DEEPSEEK
    )
    baseline, baseline_content, baseline_stored = call_neon(
        monkeypatch, tmp_path / "plain", POOL_HEADER, DEEPSEEK
    )

    assert json.loads(content)["temperature"] == 0.2
    assert stored["temperature"] == 0.2
    # A model with no omission is byte-for-byte unchanged by the table.
    assert content == baseline_content
    assert stored == baseline_stored
    assert outcome.request_id == baseline.request_id


def test_settings_expose_omit_sampling_per_model(monkeypatch, tmp_path):
    use_neon_pool(monkeypatch, tmp_path, POOL_HEADER + OMIT_TEMPERATURE, HELIUM)

    authority = Settings.from_env().validate_model_config()
    pool = authority.pool_for(authority.pin_for("triager"))

    assert pool.omit_sampling == {HELIUM: frozenset({"temperature"})}
    assert authority.pools["groq"].omit_sampling == {}


@pytest.mark.parametrize(
    ("omit_table", "message"),
    [
        (
            '\n[pools.neon.omit_sampling]\n"other-model" = ["temperature"]\n',
            "allowed_models",
        ),
        (f'\n[pools.neon.omit_sampling]\n"{HELIUM}" = ["max_tokens"]\n', "omit"),
        (
            f'\n[pools.neon.omit_sampling]\n"{HELIUM}" = ["frequency_penalty"]\n',
            "omit",
        ),
        (f'\n[pools.neon.omit_sampling]\n"{HELIUM}" = []\n', "omit"),
        (f'\n[pools.neon.omit_sampling]\n"{HELIUM}" = "temperature"\n', "omit"),
        (f'\n[pools.neon.omit_sampling]\n"{HELIUM}" = [1]\n', "omit"),
        ('omit_sampling = ["temperature"]\n', "omit_sampling"),
    ],
    ids=[
        "model-not-allowlisted",
        "max-tokens",
        "unknown-field",
        "empty-array",
        "not-an-array",
        "non-string-field",
        "not-a-table",
    ],
)
def test_invalid_omit_sampling_is_rejected(monkeypatch, tmp_path, omit_table, message):
    use_neon_pool(monkeypatch, tmp_path, POOL_HEADER + omit_table, HELIUM)

    with pytest.raises((TypeError, ValueError), match=message):
        Settings.from_env()
