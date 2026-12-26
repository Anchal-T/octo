import os
import re
from dataclasses import dataclass, field

from .model_authority import (
    FIXER,
    GROQ_DEFAULTS,
    GROQ_ORIGIN,
    REPRODUCER,
    TESTER,
    TRIAGER,
    ModelAuthority,
    model_settings_from_env,
)

_DOCKER_MEMORY = re.compile(r"^[1-9][0-9]*[kKmMgG]?$")
MIN_NODE_HEAP_MB = 64
MAX_NODE_SEMI_SPACE_MB = 128
SCIP_INDEX_MODES = ("on_demand", "cache_only")


def _docker_memory(name: str, value: str) -> str:
    value = value.strip()
    if not _DOCKER_MEMORY.fullmatch(value):
        raise ValueError(
            f"{name} must be a positive size such as 512m or 1g, got {value!r}"
        )
    return value


def _scip_index_mode(raw: str | None) -> str:
    """`cache_only` makes the service read cached indexes and never start Node."""
    if raw is None or not raw.strip():
        return "on_demand"
    value = raw.strip()
    if value not in SCIP_INDEX_MODES:
        raise ValueError(
            f"SCIP_INDEX_MODE must be one of {', '.join(SCIP_INDEX_MODES)}, got {value!r}"
        )
    return value


def _node_semi_space_mb(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(
            f"SCIP_NODE_SEMI_SPACE_MB must be an integer, got {raw!r}"
        ) from None
    if not 1 <= value <= MAX_NODE_SEMI_SPACE_MB:
        raise ValueError(
            f"SCIP_NODE_SEMI_SPACE_MB must be between 1 and {MAX_NODE_SEMI_SPACE_MB}, got {value}"
        )
    return value


def _node_heap_mb(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(
            f"SCIP_NODE_MAX_OLD_SPACE_MB must be an integer, got {raw!r}"
        ) from None
    if value < MIN_NODE_HEAP_MB:
        raise ValueError(
            f"SCIP_NODE_MAX_OLD_SPACE_MB must be at least {MIN_NODE_HEAP_MB}, got {value}"
        )
    return value


@dataclass(frozen=True)
class Settings:
    xtdb_host: str = "localhost"
    xtdb_port: int = 5432
    xtdb_database: str = "xtdb"
    xtdb_user: str = "xtdb"
    xtdb_password: str = ""
    memory_url: str = "http://127.0.0.1:8001"
    github_url: str = "http://127.0.0.1:8003"
    octo_internal_token: str = field(default="", repr=False)
    restate_ingress: str = "http://127.0.0.1:8080"
    scip_repo_path: str | None = None
    scip_project_name: str | None = None
    scip_cache_dir: str | None = None
    app_namespace_dir: str | None = None
    fact_user_report_ttl_commits: int = 50
    fact_user_report_half_life_days: float = 30.0
    fact_min_effective_confidence: float = 0.6
    fact_user_report_initial_confidence: float = 0.8
    sandbox_image: str = "python:3.12-slim"
    sandbox_repo_path: str | None = None
    sandbox_checkpoint_dir: str | None = None
    sandbox_network: str = "none"
    sandbox_cmd_timeout_s: float = 60
    sandbox_memory: str = "1g"
    scip_node_max_old_space_mb: int | None = None
    scip_node_semi_space_mb: int | None = None
    scip_index_mode: str = "on_demand"
    scip_index_source_url: str | None = None
    triager_model: str = TRIAGER.model
    triager_pool: str = TRIAGER.pool
    triager_max_tokens: int = TRIAGER.max_tokens
    triager_prompt_token_cap: int = TRIAGER.prompt_token_cap
    triager_timeout_s: float = TRIAGER.timeout_s
    triager_expected_generation_s: float = TRIAGER.expected_generation_s
    triager_wait_cap_s: float = 7200
    reproducer_model: str = REPRODUCER.model
    reproducer_pool: str = REPRODUCER.pool
    reproducer_max_tokens: int = REPRODUCER.max_tokens
    reproducer_prompt_token_cap: int = REPRODUCER.prompt_token_cap
    reproducer_timeout_s: float = REPRODUCER.timeout_s
    reproducer_expected_generation_s: float = REPRODUCER.expected_generation_s
    reproducer_turn_cap: int = 6
    fixer_model: str = FIXER.model
    fixer_pool: str = FIXER.pool
    fixer_max_tokens: int = FIXER.max_tokens
    fixer_prompt_token_cap: int = FIXER.prompt_token_cap
    fixer_timeout_s: float = FIXER.timeout_s
    fixer_expected_generation_s: float = FIXER.expected_generation_s
    fixer_turn_cap: int = 8
    fixer_max_attempts: int = 2
    tester_model: str = TESTER.model
    tester_pool: str = TESTER.pool
    tester_max_tokens: int = TESTER.max_tokens
    tester_prompt_token_cap: int = TESTER.prompt_token_cap
    tester_timeout_s: float = TESTER.timeout_s
    tester_expected_generation_s: float = TESTER.expected_generation_s
    groq_base_url: str = GROQ_DEFAULTS.base_url
    groq_api_key: str = field(default="", repr=False)
    groq_reset_tz: str = GROQ_DEFAULTS.reset_tz
    groq_rpm: int = int(GROQ_DEFAULTS.rpm or 0)
    groq_tpm: int = int(GROQ_DEFAULTS.tpm or 0)
    groq_rpd: int = int(GROQ_DEFAULTS.rpd or 0)
    groq_tpd: int = int(GROQ_DEFAULTS.tpd or 0)
    models_allowed_hosts: tuple[str, ...] = (GROQ_ORIGIN,)
    model_pools_file: str | None = None
    models_sqlite_path: str = "/var/lib/agent-team/models/models.sqlite"
    models_busy_timeout_ms: int = 5000
    models_budget_mode: str = "p1_estimate"
    model_require_pool_keys: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        settings = cls(
            xtdb_host=os.getenv("XTDB_HOST", "localhost"),
            xtdb_port=int(os.getenv("XTDB_PORT", "5432")),
            xtdb_database=os.getenv("XTDB_DATABASE", "xtdb"),
            xtdb_user=os.getenv("XTDB_USER", "xtdb"),
            xtdb_password=os.getenv("XTDB_PASSWORD", ""),
            memory_url=os.getenv("MEMORY_URL", "http://127.0.0.1:8001").rstrip("/"),
            github_url=os.getenv("GITHUB_URL", "http://127.0.0.1:8003").rstrip("/"),
            octo_internal_token=os.getenv("OCTO_INTERNAL_TOKEN", "").strip(),
            restate_ingress=os.getenv("RESTATE_INGRESS", "http://127.0.0.1:8080"),
            scip_repo_path=os.getenv("SCIP_REPO_PATH") or None,
            scip_project_name=os.getenv("SCIP_PROJECT_NAME") or None,
            scip_cache_dir=os.getenv("SCIP_CACHE_DIR") or None,
            app_namespace_dir=os.getenv("APP_NAMESPACE_DIR") or None,
            fact_user_report_ttl_commits=int(
                os.getenv("FACT_USER_REPORT_TTL_COMMITS", "50")
            ),
            fact_user_report_half_life_days=float(
                os.getenv("FACT_USER_REPORT_HALF_LIFE_DAYS", "30")
            ),
            fact_min_effective_confidence=float(
                os.getenv("FACT_MIN_EFFECTIVE_CONFIDENCE", "0.6")
            ),
            fact_user_report_initial_confidence=float(
                os.getenv("FACT_USER_REPORT_INITIAL_CONFIDENCE", "0.8")
            ),
            sandbox_image=os.getenv("SANDBOX_IMAGE", "python:3.12-slim"),
            sandbox_repo_path=os.getenv("SANDBOX_REPO_PATH") or None,
            sandbox_checkpoint_dir=os.getenv("SANDBOX_CHECKPOINT_DIR") or None,
            sandbox_network=os.getenv("SANDBOX_NETWORK", "none"),
            sandbox_cmd_timeout_s=float(os.getenv("SANDBOX_CMD_TIMEOUT_S", "60")),
            sandbox_memory=_docker_memory(
                "SANDBOX_MEMORY", os.getenv("SANDBOX_MEMORY", "1g")
            ),
            scip_node_max_old_space_mb=_node_heap_mb(
                os.getenv("SCIP_NODE_MAX_OLD_SPACE_MB")
            ),
            scip_node_semi_space_mb=_node_semi_space_mb(
                os.getenv("SCIP_NODE_SEMI_SPACE_MB")
            ),
            scip_index_mode=_scip_index_mode(os.getenv("SCIP_INDEX_MODE")),
            scip_index_source_url=(os.getenv("SCIP_INDEX_SOURCE_URL") or "").strip()
            or None,
            triager_wait_cap_s=float(os.getenv("TRIAGER_WAIT_CAP_S", "7200")),
            reproducer_turn_cap=int(os.getenv("REPRODUCER_TURN_CAP", "6")),
            fixer_turn_cap=int(os.getenv("FIXER_TURN_CAP", "8")),
            fixer_max_attempts=int(os.getenv("FIXER_MAX_ATTEMPTS", "2")),
            groq_api_key=os.getenv("GROQ_API_KEY", ""),
            **model_settings_from_env(),
            models_sqlite_path=os.getenv(
                "MODELS_SQLITE_PATH", "/var/lib/agent-team/models/models.sqlite"
            ),
            models_busy_timeout_ms=int(os.getenv("MODELS_BUSY_TIMEOUT_MS", "5000")),
            models_budget_mode=os.getenv("MODELS_BUDGET_MODE", "p1_estimate"),
            model_require_pool_keys=os.getenv(
                "MODEL_REQUIRE_POOL_KEYS", "false"
            ).lower()
            in {"1", "true", "yes"},
        )
        settings.validate_model_config(strict_all_roles=True)
        return settings

    def validate_model_config(
        self, *, strict_all_roles: bool = False
    ) -> ModelAuthority:
        if self.models_budget_mode not in {"p1_estimate", "strict"}:
            raise ValueError("MODELS_BUDGET_MODE must be p1_estimate or strict")
        authority = ModelAuthority(self, strict_all_roles=strict_all_roles)
        if self.model_require_pool_keys:
            for role in ("triager", "reproducer", "fixer", "tester"):
                pool = authority.pool_for(authority.pin_for(role))
                if not authority.key_for(pool).strip():
                    raise ValueError(
                        f"{role.upper()}_POOL requires a key in {pool.key_env}"
                    )
        if self.triager_wait_cap_s <= 0:
            raise ValueError("triager timeout and generation settings are invalid")
        if (
            self.reproducer_turn_cap < 1
            or self.fixer_turn_cap < 1
            or not 1 <= self.fixer_max_attempts <= 2
            or self.sandbox_cmd_timeout_s <= 0
            or not self.sandbox_image.strip()
        ):
            raise ValueError("role turn caps and sandbox settings must be positive")
        if not self.models_sqlite_path:
            raise ValueError("MODELS_SQLITE_PATH must not be empty")
        if self.models_busy_timeout_ms <= 0:
            raise ValueError("MODELS_BUSY_TIMEOUT_MS must be positive")
        return authority
