import json
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agentteam_contracts import Sampling

if TYPE_CHECKING:
    from .settings import Settings

# Response adapters a pool may name; the workflow's adapter registry must match.
POOL_ADAPTERS = frozenset({"groq", "neon", "openai", "openrouter"})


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
    # Model id -> sampling fields the provider rejects for that model; they
    # are left out of the request body and its identity hash.
    omit_sampling: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # Model id -> the exact name the provider puts on that model's answers, when it
    # differs from the id. Any other name is still refused as a model mismatch.
    reported_as: Mapping[str, str] = field(default_factory=dict)

    def is_answer_from(self, model: str, reported: str | None) -> bool:
        return reported in (model, self.reported_as.get(model, model))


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
# `max_tokens` is never omittable: the ledger and role caps depend on it.
_OMITTABLE_SAMPLING = frozenset(Sampling.model_fields) - {"max_tokens"}
# `MODELS_FREE_HOSTS` is the deprecated name of `MODELS_ALLOWED_HOSTS`; it is
# still read (deploy/compose.p1-live.yaml and older setups set it).
_HOSTS_ENV_HINT = "MODELS_ALLOWED_HOSTS (or deprecated MODELS_FREE_HOSTS)"


def _env_value(
    name: str, default: str | float, *, empty_uses_default: bool
) -> str | float:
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
    overrides["models_allowed_hosts"] = _allowed_hosts(
        empty_uses_default=empty_uses_default
    )
    overrides["model_pools_file"] = os.getenv("MODEL_POOLS_FILE") or None
    return overrides


def _host_list(value: str) -> tuple[str, ...]:
    return tuple(host.strip().rstrip("/") for host in value.split(",") if host.strip())


def _allowed_hosts(*, empty_uses_default: bool) -> tuple[str, ...]:
    """Model hosts from `MODELS_ALLOWED_HOSTS`, else `MODELS_FREE_HOSTS`.

    A non-empty `MODELS_ALLOWED_HOSTS` wins. Otherwise the deprecated
    `MODELS_FREE_HOSTS` applies with its original defaults (Groq only when
    unset, and also when empty under the compose profile). Both non-empty
    with different hosts is a configuration error.
    """
    allowed = os.getenv("MODELS_ALLOWED_HOSTS", "")
    deprecated = os.getenv("MODELS_FREE_HOSTS")
    if allowed:
        hosts = _host_list(allowed)
        if deprecated and set(_host_list(deprecated)) != set(hosts):
            raise ValueError(
                "MODELS_ALLOWED_HOSTS and its deprecated alias MODELS_FREE_HOSTS "
                "are both set but differ; set only MODELS_ALLOWED_HOSTS"
            )
        return hosts
    if deprecated is None or (empty_uses_default and not deprecated):
        deprecated = GROQ_ORIGIN
    return _host_list(deprecated)


def _external_pools(path: str | None) -> dict[str, Pool]:
    if not path:
        return {}
    with Path(path).open("rb") as file:
        raw = tomllib.load(file)
    configured = raw.get("pools", {})
    if not isinstance(configured, dict):
        raise TypeError("MODEL_POOLS_FILE must contain a [pools.<name>] table")
    pools: dict[str, Pool] = {}
    for name, config in configured.items():
        if name == "groq" or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ValueError(f"invalid or reserved model pool name: {name!r}")
        if not isinstance(config, dict):
            raise TypeError(f"pool {name!r} must be a TOML table")
        limits = config.get("limits", {})
        if not isinstance(limits, dict):
            raise TypeError(f"pool {name!r} limits must be a TOML table")
        config = {**config, **limits}
        model_ids = config.get("allowed_models")
        extra_fields = config.get("extra_fields", {})
        if (
            not isinstance(model_ids, list)
            or not model_ids
            or any(
                not isinstance(model_id, str) or not model_id for model_id in model_ids
            )
        ):
            raise ValueError(
                f"pool {name!r} allowed_models must be a non-empty string array"
            )
        omit_sampling = _omit_sampling(name, config.get("omit_sampling", {}), model_ids)
        reported_as = config.get("reported_as", {})
        if not isinstance(reported_as, dict):
            raise TypeError(f"pool {name!r} reported_as must be a TOML table")
        for model_id, reported in reported_as.items():
            if model_id not in model_ids or not isinstance(reported, str) or not reported:
                raise ValueError(
                    f"pool {name!r} reported_as must map a model in allowed_models "
                    "to the name its provider reports"
                )
        if not isinstance(extra_fields, dict):
            raise TypeError(f"pool {name!r} extra_fields must be a TOML table")
        reserved_fields = {
            "model",
            "messages",
            "temperature",
            "top_p",
            "seed",
            "max_tokens",
            "tools",
            "tool_choice",
        }
        if reserved_fields.intersection(extra_fields):
            raise ValueError(
                f"pool {name!r} extra_fields cannot replace request fields"
            )
        try:
            json.dumps(extra_fields, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"pool {name!r} extra_fields must be JSON-compatible"
            ) from error
        try:
            base_url = config["base_url"]
            key_env = config["key_env"]
        except KeyError as error:
            raise ValueError(
                f"pool {name!r} requires base_url, key_env, and allowed_models"
            ) from error
        if not isinstance(base_url, str) or not isinstance(key_env, str):
            raise TypeError(f"pool {name!r} base_url and key_env must be strings")
        adapter = config.get("adapter")
        if adapter is None:
            host = urlsplit(base_url).hostname or ""
            adapter = (
                "openrouter"
                if host == "openrouter.ai" or host.endswith(".openrouter.ai")
                else "openai"
            )
        pool = Pool(
            pool=name,
            base_url=base_url.rstrip("/"),
            key_env=key_env,
            allowed_models=frozenset(model_ids),
            reset_tz=str(config.get("reset_tz", "UTC")),
            rpm=_optional_limit(config, "rpm"),
            tpm=_optional_limit(config, "tpm"),
            rpd=_optional_limit(config, "rpd"),
            tpd=_optional_limit(config, "tpd"),
            extra_fields=extra_fields,
            adapter=str(adapter),
            omit_sampling=omit_sampling,
            reported_as=reported_as,
        )
        pools[name] = pool
    return pools


def _omit_sampling(
    name: str, raw: Any, model_ids: list[str]
) -> dict[str, frozenset[str]]:
    if not isinstance(raw, dict):
        raise TypeError(f"pool {name!r} omit_sampling must be a TOML table")
    omit: dict[str, frozenset[str]] = {}
    for model_id, sampling_fields in raw.items():
        if model_id not in model_ids:
            raise ValueError(
                f"pool {name!r} omit_sampling model {model_id!r} "
                "must be listed in allowed_models"
            )
        if (
            not isinstance(sampling_fields, list)
            or not sampling_fields
            or any(
                not isinstance(field_name, str) or field_name not in _OMITTABLE_SAMPLING
                for field_name in sampling_fields
            )
        ):
            raise ValueError(
                f"pool {name!r} omit_sampling for {model_id!r} must be a non-empty "
                f"array drawn from {', '.join(sorted(_OMITTABLE_SAMPLING))}"
            )
        omit[model_id] = frozenset(sampling_fields)
    return omit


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
        seen_keys: set[str] = set()
        for key in self._keys.values():
            if key and key in seen_keys:
                raise ValueError("each model pool must use a distinct API key")
            if key:
                seen_keys.add(key)

    def _validate_pools(self, settings: "Settings") -> None:
        key_env_owners = {"GROQ_API_KEY": "groq"}
        for name, pool in self.pools.items():
            base = urlsplit(pool.base_url)
            origin = f"{base.scheme}://{base.netloc}"
            valid = (
                base.scheme == "https"
                and bool(base.hostname)
                and not base.username
                and not base.password
                and origin in settings.models_allowed_hosts
                and not base.query
                and not base.fragment
            )
            if name == "groq":
                valid = valid and origin == GROQ_ORIGIN
                if not valid:
                    raise ValueError(
                        f"GROQ_BASE_URL must be a Groq HTTPS host in {_HOSTS_ENV_HINT}"
                    )
            elif not valid:
                raise ValueError(
                    f"pool {name!r} base_url must use an HTTPS host in {_HOSTS_ENV_HINT}"
                )
            if pool.adapter not in POOL_ADAPTERS:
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
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", pool.key_env):
                raise ValueError(
                    f"pool {name!r} key_env must be an environment variable name"
                )
            if name != "groq" and pool.key_env in key_env_owners:
                raise ValueError(
                    f"pool {name!r} must use a key_env unique to its own pool"
                )
            key_env_owners[pool.key_env] = name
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
