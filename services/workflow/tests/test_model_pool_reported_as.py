"""Per-model `reported_as` for providers that answer under a longer name."""

import httpx
import pytest
from agentteam_common import Settings

from services.workflow.tests.neon_pool import (
    DEEPSEEK,
    HELIUM,
    neon_pool_toml,
    use_neon_pool,
)
from services.workflow.tests.test_models_client import make_client, model_request

FULL_NAME = "deepseek-ai/Example-Flash"
REPORTED = f'\n[pools.neon.reported_as]\n"{DEEPSEEK}" = "{FULL_NAME}"\n'


@pytest.mark.parametrize(
    ("reported", "outcome"),
    [
        (FULL_NAME, "completed"),
        (DEEPSEEK, "completed"),
        ("deepseek-ai/Example-Flash-2", "failed"),
        (HELIUM, "failed"),
    ],
)
def test_only_the_configured_name_counts_as_the_pinned_model(
    monkeypatch, tmp_path, reported, outcome
):
    use_neon_pool(monkeypatch, tmp_path, toml=neon_pool_toml(extra=REPORTED))

    def provider(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": reported,
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            },
        )

    result = make_client(tmp_path, provider)[0].call(model_request())

    assert result.outcome == outcome
    assert result.model_reported == reported
    assert result.error_code == (None if outcome == "completed" else "model_mismatch")


@pytest.mark.parametrize(
    "entry", ['"other" = "x"', f'"{DEEPSEEK}" = ""', f'"{DEEPSEEK}" = 3']
)
def test_a_bad_entry_is_refused(monkeypatch, tmp_path, entry):
    toml = neon_pool_toml(extra=f"\n[pools.neon.reported_as]\n{entry}\n")
    use_neon_pool(monkeypatch, tmp_path, toml=toml)
    with pytest.raises(ValueError, match="reported_as"):
        Settings.from_env()
