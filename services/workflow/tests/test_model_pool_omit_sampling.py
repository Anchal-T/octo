"""Per-model `omit_sampling` for external model pools.

All hosts, keys and model replies below are test values (example data).
"""

import json

import httpx
import pytest
from agentteam_common import Settings

from services.workflow.tests.neon_pool import (
    DEEPSEEK,
    HELIUM,
    NEON_ORIGIN,
    neon_pool_toml,
    use_neon_pool,
)
from services.workflow.tests.test_models_client import make_client, model_request

OMIT_TEMPERATURE = f'\n[pools.neon.omit_sampling]\n"{HELIUM}" = ["temperature"]\n'


def call_neon(monkeypatch, tmp_path, toml, model):
    """Run one triager call through the Neon test pool.

    Returns the outcome, the raw request body bytes, and the stored sampling.
    """
    use_neon_pool(monkeypatch, tmp_path, model=model, toml=toml)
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

    client, _ = make_client(tmp_path, provider)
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
        monkeypatch, tmp_path / "omit", neon_pool_toml(extra=OMIT_TEMPERATURE), HELIUM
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
        monkeypatch, tmp_path / "plain", neon_pool_toml(), HELIUM
    )
    assert json.loads(unomitted_content)["temperature"] == 0.2
    assert unomitted.request_id != outcome.request_id


def test_other_model_in_same_pool_keeps_temperature_and_identity(monkeypatch, tmp_path):
    outcome, content, stored = call_neon(
        monkeypatch,
        tmp_path / "omit",
        neon_pool_toml(extra=OMIT_TEMPERATURE),
        DEEPSEEK,
    )
    baseline, baseline_content, baseline_stored = call_neon(
        monkeypatch, tmp_path / "plain", neon_pool_toml(), DEEPSEEK
    )

    assert json.loads(content)["temperature"] == 0.2
    assert stored["temperature"] == 0.2
    # A model with no omission is byte-for-byte unchanged by the table.
    assert content == baseline_content
    assert stored == baseline_stored
    assert outcome.request_id == baseline.request_id


def test_settings_expose_omit_sampling_per_model(monkeypatch, tmp_path):
    use_neon_pool(
        monkeypatch, tmp_path, model=HELIUM, toml=neon_pool_toml(extra=OMIT_TEMPERATURE)
    )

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
    use_neon_pool(
        monkeypatch, tmp_path, model=HELIUM, toml=neon_pool_toml(extra=omit_table)
    )

    with pytest.raises((TypeError, ValueError), match=message):
        Settings.from_env()


def test_invalid_omit_sampling_message_lists_fields_from_sampling_contract(
    monkeypatch, tmp_path
):
    omit_table = f'\n[pools.neon.omit_sampling]\n"{HELIUM}" = ["max_tokens"]\n'
    use_neon_pool(
        monkeypatch, tmp_path, model=HELIUM, toml=neon_pool_toml(extra=omit_table)
    )

    with pytest.raises(ValueError, match="drawn from seed, temperature, top_p$"):
        Settings.from_env()
