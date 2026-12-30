"""Trying a model on an app before the live backend uses it."""

import httpx
import pytest
from agentteam_common import Settings

from services.workflow.app.appcheck.trial import (
    ROLES,
    cost,
    reported_name,
    settings_for,
)

BASE = "https://br-example-api.ai.c-2.us-east-2.aws.neon.tech/v1"


def test_every_role_uses_the_model_and_accepts_the_name_it_reports(tmp_path, monkeypatch):
    monkeypatch.delenv("MODELS_FREE_HOSTS", raising=False)
    for name, value in settings_for(tmp_path, BASE, "example-model", "vendor.example-model").items():
        monkeypatch.setenv(name, value)
    settings = Settings.from_env()
    authority = settings.validate_model_config()
    for role in ROLES:
        pin = authority.pin_for(role.lower())
        pool = authority.pool_for(pin)
        assert (pin.model, pool.pool, pool.base_url) == ("example-model", "neon", BASE)
        assert pool.is_answer_from(pin.model, "vendor.example-model")
        assert not pool.is_answer_from(pin.model, "something-else")
        assert pool.omit_sampling["example-model"] == {"temperature", "top_p"}


def test_the_name_comes_from_the_gateway_and_a_refusal_is_shown():
    answers = iter([httpx.Response(200, json={"model": "vendor.x", "usage": {"prompt_tokens": 9, "completion_tokens": 4}}), httpx.Response(403, text="no credits")])
    with httpx.Client(transport=httpx.MockTransport(lambda _: next(answers))) as http:
        assert reported_name(http, BASE, "example", "x") == ("vendor.x", 9, 4)
        with pytest.raises(SystemExit, match="403: no credits"):
            reported_name(http, BASE, "example", "x")


def test_a_run_without_prices_does_not_look_free():
    assert cost(1_000_000, 100_000, 0.1, 0.5) == "$0.150"
    assert cost(1_000_000, 100_000, None, None).startswith("cost not known")
