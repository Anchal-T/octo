import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

DEFAULT_PUBLIC_REPO = "Anchal-T/sqlparse"
# Vite dev server and `vite preview`.
DEFAULT_ALLOWED_ORIGINS = ("http://localhost:5173", "http://localhost:4173")
DEFAULT_CACHE_S = 30.0
DEFAULT_UPSTREAM_TIMEOUT_S = 5.0

_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
_ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?$")


class SettingsError(ValueError):
    pass


def _number(
    source: Mapping[str, str], name: str, default: float, low: float, high: float
) -> float:
    raw = source.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as error:
        raise SettingsError(f"{name} must be a number") from error
    if not low <= value <= high:
        raise SettingsError(f"{name} must be between {low:g} and {high:g}")
    return value


def _service_url(source: Mapping[str, str], name: str, default: str) -> str:
    value = (source.get(name) or default).strip().rstrip("/")
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise SettingsError(f"{name} must be an http(s) URL")
    return value


@dataclass(frozen=True)
class GatewaySettings:
    public_repo: str = DEFAULT_PUBLIC_REPO
    allowed_origins: tuple[str, ...] = DEFAULT_ALLOWED_ORIGINS
    cache_s: float = DEFAULT_CACHE_S
    github_url: str = "http://github:8003"
    workflow_url: str = "http://workflow:8002"
    upstream_timeout_s: float = DEFAULT_UPSTREAM_TIMEOUT_S
    # Lets the feed read the github service when that requires an edge token.
    internal_token: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "GatewaySettings":
        source = os.environ if env is None else env

        repo = (source.get("GATEWAY_PUBLIC_REPO") or DEFAULT_PUBLIC_REPO).strip()
        if not _REPO_RE.fullmatch(repo):
            raise SettingsError("GATEWAY_PUBLIC_REPO must be owner/name")

        raw_origins = source.get("GATEWAY_ALLOWED_ORIGINS")
        if raw_origins is None:
            origins = DEFAULT_ALLOWED_ORIGINS
        else:
            origins = tuple(
                dict.fromkeys(
                    origin.strip()
                    for origin in raw_origins.split(",")
                    if origin.strip()
                )
            )
        for origin in origins:
            if not _ORIGIN_RE.fullmatch(origin):
                raise SettingsError(
                    "GATEWAY_ALLOWED_ORIGINS must list scheme://host[:port] origins "
                    "separated by commas (no wildcard, no path)"
                )

        return cls(
            public_repo=repo,
            allowed_origins=origins,
            cache_s=_number(source, "GATEWAY_CACHE_S", DEFAULT_CACHE_S, 1, 3600),
            github_url=_service_url(source, "GITHUB_URL", "http://github:8003"),
            workflow_url=_service_url(source, "WORKFLOW_URL", "http://workflow:8002"),
            upstream_timeout_s=_number(
                source,
                "GATEWAY_UPSTREAM_TIMEOUT_S",
                DEFAULT_UPSTREAM_TIMEOUT_S,
                0.5,
                30,
            ),
            internal_token=source.get("OCTO_INTERNAL_TOKEN", "").strip(),
        )
