"""`MODELS_ALLOWED_HOSTS` and its deprecated alias `MODELS_FREE_HOSTS`.

Every host, key and model id here is example test data.
"""

import pytest
from agentteam_common import Settings

from services.workflow.tests.neon_pool import NEON_ORIGIN, use_neon_pool

GROQ = "https://api.groq.com"
# Example data: a second allowlisted host.
OPENROUTER = "https://openrouter.ai"


@pytest.fixture(autouse=True)
def no_host_env(monkeypatch):
    monkeypatch.delenv("MODELS_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("MODELS_FREE_HOSTS", raising=False)


def test_neither_name_set_defaults_to_groq_only():
    assert Settings.from_env().models_allowed_hosts == (GROQ,)


@pytest.mark.parametrize("name", ["MODELS_ALLOWED_HOSTS", "MODELS_FREE_HOSTS"])
def test_either_name_alone_sets_the_allowlist(monkeypatch, name):
    monkeypatch.setenv(name, f" {GROQ}/ , {OPENROUTER} ")

    assert Settings.from_env().models_allowed_hosts == (GROQ, OPENROUTER)


@pytest.mark.parametrize(
    "deprecated",
    [
        f"{GROQ},{OPENROUTER}",
        f"{GROQ}/, {OPENROUTER}",
        f"{OPENROUTER},{GROQ}",
    ],
    ids=["identical", "same-hosts-other-spelling", "same-hosts-other-order"],
)
def test_both_names_with_the_same_hosts_are_accepted(monkeypatch, deprecated):
    monkeypatch.setenv("MODELS_ALLOWED_HOSTS", f"{GROQ},{OPENROUTER}")
    monkeypatch.setenv("MODELS_FREE_HOSTS", deprecated)

    assert Settings.from_env().models_allowed_hosts == (GROQ, OPENROUTER)


def test_both_names_with_different_hosts_are_rejected(monkeypatch):
    monkeypatch.setenv("MODELS_ALLOWED_HOSTS", f"{GROQ},{OPENROUTER}")
    monkeypatch.setenv("MODELS_FREE_HOSTS", GROQ)

    with pytest.raises(
        ValueError, match="MODELS_ALLOWED_HOSTS.*MODELS_FREE_HOSTS.*differ"
    ):
        Settings.from_env()


@pytest.mark.parametrize("profile", ["local", "compose"])
def test_empty_new_name_falls_back_to_deprecated_name(monkeypatch, profile):
    monkeypatch.setenv("MODEL_AUTHORITY_PROFILE", profile)
    monkeypatch.setenv("MODELS_ALLOWED_HOSTS", "")
    monkeypatch.setenv("MODELS_FREE_HOSTS", f"{GROQ},{OPENROUTER}")

    assert Settings.from_env().models_allowed_hosts == (GROQ, OPENROUTER)


def test_compose_profile_treats_both_empty_names_as_groq_default(monkeypatch):
    # deploy/compose.yaml passes the variables through as empty strings.
    monkeypatch.setenv("MODEL_AUTHORITY_PROFILE", "compose")
    monkeypatch.setenv("MODELS_ALLOWED_HOSTS", "")
    monkeypatch.setenv("MODELS_FREE_HOSTS", "")

    assert Settings.from_env().models_allowed_hosts == (GROQ,)


def test_neon_pool_validates_with_only_the_new_name(monkeypatch, tmp_path):
    use_neon_pool(monkeypatch, tmp_path)
    monkeypatch.delenv("MODELS_FREE_HOSTS", raising=False)
    monkeypatch.setenv("MODELS_ALLOWED_HOSTS", f"{GROQ},{NEON_ORIGIN}")

    authority = Settings.from_env().validate_model_config()

    assert authority.pool_for(authority.pin_for("triager")).pool == "neon"


def test_pool_host_missing_from_allowlist_names_the_new_variable(monkeypatch, tmp_path):
    use_neon_pool(monkeypatch, tmp_path)
    monkeypatch.delenv("MODELS_FREE_HOSTS", raising=False)
    monkeypatch.setenv("MODELS_ALLOWED_HOSTS", GROQ)

    with pytest.raises(ValueError, match="host in MODELS_ALLOWED_HOSTS"):
        Settings.from_env()


def test_groq_host_missing_from_allowlist_names_the_new_variable(monkeypatch):
    monkeypatch.setenv("MODELS_ALLOWED_HOSTS", OPENROUTER)

    with pytest.raises(ValueError, match="Groq HTTPS host in MODELS_ALLOWED_HOSTS"):
        Settings.from_env()
