"""Shared Neon AI Gateway pool setup for model tests.

Every host, key and model id here is example test data, not a real Neon
branch host or credential.
"""

NEON_ORIGIN = "https://br-example-api.ai.c-2.us-east-2.aws.neon.tech"
NEON_BASE_URL = f"{NEON_ORIGIN}/v1"
NEON_TEST_KEY = "neon-example-test-key"
DEEPSEEK = "deepseek-v4-1-flash-1017"
HELIUM = "gemini-helium"


def neon_pool_toml(*, extra: str = "") -> str:
    """The `[pools.neon]` table, plus any extra TOML tables appended after it."""
    return (
        "[pools.neon]\n"
        f'base_url = "{NEON_BASE_URL}"\n'
        'key_env = "NEON_AI_GATEWAY_TOKEN"\n'
        f'allowed_models = ["{DEEPSEEK}", "{HELIUM}"]\n'
        'adapter = "neon"\n' + extra
    )


def use_neon_pool(
    monkeypatch, tmp_path, *, model: str = DEEPSEEK, toml: str | None = None
):
    """Point the triager at the Neon test pool; returns the TOML path."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "model-pools.toml"
    config.write_text(neon_pool_toml() if toml is None else toml)
    monkeypatch.setenv("MODEL_POOLS_FILE", str(config))
    monkeypatch.setenv("MODELS_ALLOWED_HOSTS", f"https://api.groq.com,{NEON_ORIGIN}")
    monkeypatch.setenv("TRIAGER_POOL", "neon")
    monkeypatch.setenv("TRIAGER_MODEL", model)
    monkeypatch.setenv("NEON_AI_GATEWAY_TOKEN", NEON_TEST_KEY)
    return config
