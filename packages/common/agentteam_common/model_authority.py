import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    from .settings import Settings


@dataclass(frozen=True)
class Pool:
    pool: str
    base_url: str
    key_env: str
    allowed_models: frozenset[str]
    reset_tz: str = "UTC"
    rpm: int | None = None
    tpm: int | None = None
    rpd: int | None = None
    tpd: int | None = None
    extra_fields: Mapping[str, Any] = field(default_factory=dict)
    adapter: str = "openai"


@dataclass(frozen=True)
class Pin:
    role: str
    model: str
    pool: str
    max_tokens: int
    prompt_token_cap: int
    timeout_s: float
    expected_generation_s: float


GROQ_ORIGIN = "https://api.groq.com"
GPT_OSS_20B = "openai/gpt-oss-20b"
QWEN_27B = "qwen/qwen3.8-27b"
FREE_MODELS = frozenset({GPT_OSS_20B, QWEN_27B})
GROQ_DEFAULTS = Pool(
    pool="groq",
    base_url=f"{GROQ_ORIGIN}/openai/v1",
    key_env="GROQ_API_KEY",
    allowed_models=FREE_MODELS,
    reset_tz="UTC",
    rpm=30,
    tpm=8000,
    rpd=1000,
    tpd=200000,
    adapter="groq",
)

TRIAGER = Pin("triager", GPT_OSS_20B, "groq", 1024, 6000, 60.0, 15.0)
REPRODUCER = Pin("reproducer", GPT_OSS_20B, "groq", 1200, 5500, 60.0, 15.0)
FIXER = Pin("fixer", GPT_OSS_20B, "groq", 1500, 5500, 60.0, 15.0)
TESTER = Pin("tester", GPT_OSS_20B, "groq", 1024, 5500, 60.0, 15.0)

_ROLE_PROFILES = {
    "local": (TRIAGER, REPRODUCER, FIXER, TESTER),
    "compose": (
        TRIAGER,
        replace(REPRODUCER, model=QWEN_27B),
        replace(FIXER, model=QWEN_27B),
        replace(TESTER, model=QWEN_27B),
    ),
}
_ROLE_FIELDS = tuple(field.name for field in fields(Pin) if field.name != "role")
_GROQ_FIELDS = ("base_url", "reset_tz", "rpm", "tpm", "rpd", "tpd")


def _env_value(
    name: str, default: str | int | float, *, empty_uses_default: bool
) -> str | int | float:
    value = os.getenv(name.upper())
    if value is None or (empty_uses_default and not value):
        return default
    return type(default)(value)


def model_settings_from_env() -> dict[str, Any]:
    profile = os.getenv("MODEL_AUTHORITY_PROFILE", "local")
    if profile not in _ROLE_PROFILES:
        raise ValueError("MODEL_AUTHORITY_PROFILE must be local or compose")
    empty_uses_default = profile == "compose"
    overrides: dict[str, Any] = {}
    for pin in _ROLE_PROFILES[profile]:
        for field_name in _ROLE_FIELDS:
            name = f"{pin.role}_{field_name}"
            overrides[name] = _env_value(
                name, getattr(pin, field_name), empty_uses_default=empty_uses_default
            )
    for field_name in _GROQ_FIELDS:
        name = f"groq_{field_name}"
        overrides[name] = _env_value(
            name,
            getattr(GROQ_DEFAULTS, field_name),
            empty_uses_default=empty_uses_default,
        )
    overrides["groq_base_url"] = overrides["groq_base_url"].rstrip("/")
    free_hosts = os.getenv("MODELS_FREE_HOSTS", GROQ_ORIGIN)
    if empty_uses_default and not free_hosts:
        free_hosts = GROQ_ORIGIN
    overrides["models_free_hosts"] = tuple(
        host.strip().rstrip("/") for host in free_hosts.split(",") if host.strip()
    )
    overrides["model_pools_file"] = os.getenv("MODEL_POOLS_FILE") or None
    return overrides


def _external_pools(path: str | None) -> dict[str, Pool]:
    if not path:
        return {}
    with Path(path).open("rb") as file:
        raw = tomllib.load(file)
    configured = raw.get("pools", {})
    if not isinstance(configured, dict):
        raise ValueError("MODEL_POOLS_FILE must contain a [pools.<name>] table")
    pools: dict[str, Pool] = {}
    for name, config in configured.items():
        if name == "groq" or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError(f"invalid or reserved model pool name: {name!r}")
        if not isinstance(config, dict):
            raise ValueError(f"pool {name!r} must be a TOML table")
        try:
            limits = config.get("limits", {})
            if not isinstance(limits, dict):
                raise ValueError(f"pool {name!r} limits must be a TOML table")
            config = {**config, **limits}
            models = frozenset(config["allowed_models"])
            pool = Pool(
                pool=name,
                base_url=str(config["base_url"]).rstrip("/"),
                key_env=str(config["key_env"]),
                allowed_models=models,
                reset_tz=str(config.get("reset_tz", "UTC")),
                rpm=_optional_limit(config, "rpm"),
                tpm=_optional_limit(config, "tpm"),
                rpd=_optional_limit(config, "rpd"),
                tpd=_optional_limit(config, "tpd"),
                extra_fields=config.get("extra_fields", {}),
                adapter=str(config.get("adapter", "openai")),
            )
        except (KeyError, TypeError) as error:
            raise ValueError(
                f"pool {name!r} requires base_url, key_env, and allowed_models"
            ) from error
        pools[name] = pool
    return pools


def _optional_limit(config: dict[str, Any], key: str) -> int | None:
    value = config.get(key)
    if value is None:
        return None
    if type(value) is not int:
        raise ValueError(f"pool limit {key} must be an integer")
    return value


class ModelAuthority:
    def __init__(self, settings: "Settings", *, strict_all_roles: bool = False) -> None:
        groq_pool = replace(
            GROQ_DEFAULTS,
            **{
                field_name: getattr(settings, f"groq_{field_name}")
                for field_name in _GROQ_FIELDS
            },
        )
        external_pools = _external_pools(settings.model_pools_file)
        self.pools = {"groq": groq_pool, **external_pools}
        self.pool = groq_pool
        self._keys = {"groq": settings.groq_api_key}
        self._pins = {
            pin.role: replace(
                pin,
                **{
                    field_name: getattr(settings, f"{pin.role}_{field_name}")
                    for field_name in _ROLE_FIELDS
                },
            )
            for pin in _ROLE_PROFILES["local"]
        }
        self._validate_pools(settings)
        for pin in self._pins.values():
            if pin.pool not in self.pools:
                raise ValueError(
                    f"{pin.role.upper()}_POOL must name a configured model pool"
                )
            pool = self.pools[pin.pool]
            if not pin.model or pin.model not in pool.allowed_models:
                if pin.pool == "groq":
                    raise ValueError(
                        f"{pin.role.upper()}_MODEL must be a configured free Groq model"
                    )
                raise ValueError(
                    f"{pin.role.upper()}_MODEL must be allowlisted by pool {pin.pool!r}"
                )
            if pool.adapter == "openrouter" and not pin.model.endswith(":free"):
                raise ValueError("OpenRouter models must use the :free suffix")
            if min(pin.max_tokens, pin.prompt_token_cap) <= 0:
                raise ValueError(
                    "model token caps and Groq quota limits must be positive"
                )
            if (
                not 0 <= pin.expected_generation_s <= pin.timeout_s
                or pin.timeout_s <= 0
            ):
                raise ValueError(
                    f"{pin.role} timeout and generation settings are invalid"
                )
            if pin.role == "triager" or strict_all_roles:
                self._validate_budget(pin)
        for name, pool in self.pools.items():
            if name != "groq":
                self._keys[name] = os.getenv(pool.key_env, "")

    def _validate_pools(self, settings: "Settings") -> None:
        for name, pool in self.pools.items():
            base = urlsplit(pool.base_url)
            origin = f"{base.scheme}://{base.netloc}"
            valid = (
                base.scheme == "https"
                and bool(base.hostname)
                and not base.username
                and not base.password
                and origin in settings.models_free_hosts
                and not base.query
                and not base.fragment
            )
            if name == "groq":
                valid = valid and origin == GROQ_ORIGIN
                if not valid:
                    raise ValueError(
                        "GROQ_BASE_URL must be a Groq HTTPS host in MODELS_FREE_HOSTS"
                    )
            elif not valid:
                raise ValueError(
                    f"pool {name!r} base_url must use an HTTPS host in MODELS_FREE_HOSTS"
                )
            if pool.adapter not in {"groq", "openai", "openrouter"}:
                raise ValueError(f"pool {name!r} uses an unsupported adapter")
            if not pool.allowed_models:
                raise ValueError(f"pool {name!r} must allow at least one model id")
            if any(
                limit is not None and limit <= 0
                for limit in (pool.rpm, pool.tpm, pool.rpd, pool.tpd)
            ):
                if name == "groq":
                    raise ValueError(
                        "model token caps and Groq quota limits must be positive"
                    )
                raise ValueError(
                    f"pool {name!r} limits must be positive when configured"
                )
            if not pool.key_env or not pool.key_env.replace("_", "").isalnum():
                raise ValueError(
                    f"pool {name!r} key_env must be an environment variable name"
                )
            try:
                ZoneInfo(pool.reset_tz)
            except ZoneInfoNotFoundError as error:
                if name == "groq":
                    raise ValueError(
                        "GROQ_RESET_TZ must be a valid timezone"
                    ) from error
                raise ValueError(
                    f"pool {name!r} reset_tz must be a valid timezone"
                ) from error

    def pin_for(self, role: str, *, model: str | None = None) -> Pin:
        pin = self._pins.get(role)
        if pin is None:
            raise ValueError(f"unsupported model role: {role}")
        if model is not None and model != pin.model:
            raise ValueError(f"requested model is not authorized for role: {role}")
        self._validate_budget(pin)
        return pin

    def pool_for(self, pin: Pin) -> Pool:
        return self.pools[pin.pool]

    def key_for(self, pool: Pool) -> str:
        return self._keys[pool.pool]

    def configured_keys(self) -> tuple[str, ...]:
        return tuple(key for key in self._keys.values() if key)

    def _validate_budget(self, pin: Pin) -> None:
        pool = self.pools[pin.pool]
        if pool.tpm is not None and pin.prompt_token_cap + pin.max_tokens > pool.tpm:
            if pool.pool == "groq":
                raise ValueError(
                    f"{pin.role} prompt cap plus max tokens exceeds GROQ_TPM"
                )
            raise ValueError(
                f"{pin.role} prompt cap plus max tokens exceeds pool {pool.pool!r} TPM"
            )
