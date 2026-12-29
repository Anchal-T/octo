import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

GITHUB_LABEL = "agent-team"
GITHUB_API_BASE_URL = "https://api.github.com"
GITHUB_PAGE_SIZE = 100
GITHUB_MAX_PAGES = 10
GITHUB_POLL_OVERLAP_S = 600
GITHUB_MAX_START_ATTEMPTS = 5
GITHUB_LEASE_TTL_S = 300
GITHUB_RATE_LIMIT_FLOOR = 50
GITHUB_SECONDARY_LIMIT_WAIT_CAP_S = 120
GITHUB_CONNECT_TIMEOUT_S = 5
GITHUB_READ_TIMEOUT_S = 20
WORKFLOW_START_TIMEOUT_S = 10
GITHUB_APP_JWT_BACKDATE_S = 60
GITHUB_APP_JWT_TTL_S = 540
GITHUB_APP_TOKEN_REFRESH_BUFFER_S = 300
GITHUB_ARCHIVE_MAX_BYTES = 200 * 1024 * 1024
APP_CHECKS_PER_DAY = 3
# Every check spends AI credits, so a person gets this many in a calendar month (UTC).
APP_CHECKS_PER_MONTH = 3
APP_CHECK_WORKFLOW = "Anchal-T/octo/.github/workflows/app-check.yml@refs/heads/main"
# octo works on any repository its owner connects. These two are other people's
# projects that the demo and the evaluation copy, so it must never write to them.
FORBIDDEN_UPSTREAM_REPOS = frozenset(
    {
        "andialbrecht/sqlparse",
        "marshmallow-code/marshmallow",
    }
)

_WORKFLOW_REF = re.compile(
    r"[\w.-]+/[\w.-]+/\.github/workflows/[\w.-]+\.ya?ml@refs/heads/[\w./-]+"
)
_TRUTHY_FALSY = {
    "true": True,
    "1": True,
    "yes": True,
    "false": False,
    "0": False,
    "no": False,
    "": False,
}


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class GithubSettings:
    token: str = field(default="", repr=False)
    app_id: str = ""
    app_private_key: str = field(default="", repr=False)
    app_private_key_path: str = ""
    app_client_id: str = ""
    app_client_secret: str = field(default="", repr=False)
    app_installation_id: int | None = None
    approvers: tuple[str, ...] = ()
    # Shared with the workflow service. Without it the /v1/repos routes are off.
    internal_token: str = field(default="", repr=False)
    repo: str = ""
    memory_url: str = "http://memory:8001"
    workflow_url: str = "http://workflow:8002"
    workflow_version: Literal["v1", "v2"] = "v1"
    sqlite_path: str = "/var/lib/agent-team/github/github.sqlite"
    # Postgres copy of the SQLite file, so its rows survive a deploy. Empty: no copy.
    database_url: str = field(default="", repr=False)
    poll_interval_s: float = 60
    max_starts_per_cycle: int = 1
    max_starts_per_day: int = 10
    body_max_chars: int = 8000
    process_own_issues: bool = False
    clerk_jwks_url: str = ""
    clerk_issuer: str = ""
    # Secret that Vercel's route adds as `x-edge-token`. Empty turns the check off.
    # The workflow and gateway services get in with `internal_token` instead.
    edge_token: str = field(default="", repr=False)
    # Whose machine a check runs on: ours (the workflow service) or GitHub's, in the
    # connected repo itself.
    app_checks_run_on: str = "server"
    # The one workflow whose runs may use octo's models and open its pull requests.
    app_check_workflow: str = APP_CHECK_WORKFLOW
    # People who may have more checks a month than everybody else: Clerk user id -> how many.
    app_checks_more: Mapping[str, int] = field(default_factory=dict)

    def checks_per_month(self, clerk_user_id: str) -> int:
        return self.app_checks_more.get(clerk_user_id, APP_CHECKS_PER_MONTH)

    @property
    def auth_mode(self) -> Literal["app", "pat", "none"]:
        has_app = bool(
            self.app_id.strip()
            or self.app_private_key.strip()
            or self.app_private_key_path.strip()
            or self.app_installation_id is not None
        )
        if has_app:
            return "app"
        if self.token.strip():
            return "pat"
        return "none"

    def load_private_key_pem(self) -> str:
        if self.app_private_key.strip():
            return self.app_private_key.replace("\\n", "\n").strip()
        if self.app_private_key_path.strip():
            try:
                return (
                    Path(self.app_private_key_path).read_text(encoding="utf-8").strip()
                )
            except OSError as error:
                raise SettingsError(
                    "GITHUB_APP_PRIVATE_KEY_PATH could not be read"
                ) from error
        raise SettingsError(
            "GITHUB_APP_PRIVATE_KEY or GITHUB_APP_PRIVATE_KEY_PATH must be set"
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "GithubSettings":
        source = os.environ if env is None else env
        try:
            poll_interval_s = float(source.get("GITHUB_POLL_INTERVAL_S", "60"))
        except ValueError as error:
            raise SettingsError("GITHUB_POLL_INTERVAL_S must be a number") from error
        try:
            max_starts_per_cycle = int(source.get("GITHUB_MAX_STARTS_PER_CYCLE", "1"))
        except ValueError as error:
            raise SettingsError(
                "GITHUB_MAX_STARTS_PER_CYCLE must be an integer"
            ) from error
        try:
            max_starts_per_day = int(source.get("GITHUB_MAX_STARTS_PER_DAY", "10"))
        except ValueError as error:
            raise SettingsError(
                "GITHUB_MAX_STARTS_PER_DAY must be an integer"
            ) from error
        try:
            body_max_chars = int(source.get("GITHUB_BODY_MAX_CHARS", "8000"))
        except ValueError as error:
            raise SettingsError("GITHUB_BODY_MAX_CHARS must be an integer") from error
        raw_own_issues = source.get("GITHUB_PROCESS_OWN_ISSUES", "false")
        process_own_issues = _TRUTHY_FALSY.get(raw_own_issues.strip().lower())
        if process_own_issues is None:
            raise SettingsError("GITHUB_PROCESS_OWN_ISSUES must be true or false")

        raw_install_id = source.get("GITHUB_APP_INSTALLATION_ID", "").strip()
        if raw_install_id:
            try:
                app_installation_id: int | None = int(raw_install_id)
            except ValueError as error:
                raise SettingsError(
                    "GITHUB_APP_INSTALLATION_ID must be an integer"
                ) from error
        else:
            app_installation_id = None

        app_id = source.get("GITHUB_APP_ID", "").strip()
        app_private_key = source.get("GITHUB_APP_PRIVATE_KEY", "")
        app_private_key_path = source.get("GITHUB_APP_PRIVATE_KEY_PATH", "").strip()
        app_client_id = source.get("GITHUB_APP_CLIENT_ID", "").strip()
        app_client_secret = source.get("GITHUB_APP_CLIENT_SECRET", "")
        has_app = bool(
            app_id
            or app_private_key.strip()
            or app_private_key_path
            or app_installation_id is not None
        )
        default_wf_version = "v2" if has_app else "v1"
        raw_wf_version = (
            source.get("GITHUB_WORKFLOW_VERSION", default_wf_version).strip().lower()
        )
        if raw_wf_version not in {"v1", "v2"}:
            raise SettingsError("GITHUB_WORKFLOW_VERSION must be v1 or v2")
        workflow_version: Literal["v1", "v2"] = "v2" if raw_wf_version == "v2" else "v1"
        approvers = tuple(
            login.strip()
            for login in source.get("GITHUB_APPROVERS", "").split(",")
            if login.strip()
        )

        app_checks_more: dict[str, int] = {}
        for item in filter(None, (part.strip() for part in source.get("APP_CHECKS_MORE", "").split(","))):
            person, _, number = item.partition("=")
            if not person.strip() or re.fullmatch(r"[0-9]{1,4}", number.strip()) is None:
                raise SettingsError("APP_CHECKS_MORE must look like user_abc=10,user_def=5")
            app_checks_more[person.strip()] = int(number)

        return cls(
            token=source.get("GITHUB_TOKEN", ""),
            app_id=app_id,
            app_private_key=app_private_key,
            app_private_key_path=app_private_key_path,
            app_client_id=app_client_id,
            app_client_secret=app_client_secret,
            app_installation_id=app_installation_id,
            approvers=approvers,
            internal_token=source.get("OCTO_INTERNAL_TOKEN", "").strip(),
            repo=source.get("GITHUB_REPO", ""),
            memory_url=source.get("MEMORY_URL", "http://memory:8001").rstrip("/"),
            workflow_url=source.get("WORKFLOW_URL", "http://workflow:8002").rstrip("/"),
            workflow_version=workflow_version,
            sqlite_path=source.get(
                "GITHUB_SQLITE_PATH", "/var/lib/agent-team/github/github.sqlite"
            ),
            database_url=source.get("GITHUB_DATABASE_URL", "").strip(),
            poll_interval_s=poll_interval_s,
            max_starts_per_cycle=max_starts_per_cycle,
            max_starts_per_day=max_starts_per_day,
            body_max_chars=body_max_chars,
            process_own_issues=process_own_issues,
            clerk_jwks_url=source.get("CLERK_JWKS_URL", "").strip(),
            clerk_issuer=source.get("CLERK_ISSUER", "").strip(),
            edge_token=source.get("GITHUB_EDGE_TOKEN", "").strip(),
            app_checks_run_on=source.get("APP_CHECKS_RUN_ON", "").strip().lower() or "server",
            app_check_workflow=source.get("APP_CHECK_WORKFLOW", "").strip() or APP_CHECK_WORKFLOW,
            app_checks_more=app_checks_more,
        )

    def validate_for_start(self) -> None:
        has_app = bool(
            self.app_id.strip()
            or self.app_private_key.strip()
            or self.app_private_key_path.strip()
            or self.app_installation_id is not None
        )
        if has_app and self.token.strip():
            raise SettingsError(
                "configure GitHub App credentials (GITHUB_APP_ID) or GITHUB_TOKEN, not both"
            )
        if has_app:
            if not self.app_id.strip():
                raise SettingsError("GITHUB_APP_ID must be set")
            if self.app_installation_id is not None and self.app_installation_id < 1:
                raise SettingsError("GITHUB_APP_INSTALLATION_ID must be positive")
            pem = self.load_private_key_pem()
            try:
                loaded = serialization.load_pem_private_key(
                    pem.encode("utf-8"),
                    password=None,
                )
            except (TypeError, ValueError) as error:
                raise SettingsError(
                    "GITHUB_APP_PRIVATE_KEY is not a valid unencrypted PEM key"
                ) from error
            if not isinstance(loaded, rsa.RSAPrivateKey):
                raise SettingsError("GITHUB_APP_PRIVATE_KEY must be an RSA private key")
        elif not self.token.strip():
            raise SettingsError("GITHUB_APP_ID or GITHUB_TOKEN must be set")

        if not self.repo.strip():
            raise SettingsError("GITHUB_REPO must be set")
        if re.fullmatch(r"[^/\s]+/[^/\s]+", self.repo) is None:
            raise SettingsError("GITHUB_REPO must be in owner/name form")
        if self.repo.strip().casefold() in FORBIDDEN_UPSTREAM_REPOS:
            raise SettingsError(
                "GITHUB_REPO is someone else's project; use your own repository or a fork of it"
            )
        if self.database_url and not self.database_url.startswith(
            ("postgres://", "postgresql://")
        ):
            raise SettingsError("GITHUB_DATABASE_URL must be a postgresql:// address")
        if self.app_checks_run_on not in {"server", "github"}:
            raise SettingsError("APP_CHECKS_RUN_ON must be server or github")
        if self.app_checks_run_on == "github" and not (has_app and self.internal_token):
            raise SettingsError(
                "APP_CHECKS_RUN_ON=github needs the GitHub App and OCTO_INTERNAL_TOKEN"
            )
        if _WORKFLOW_REF.fullmatch(self.app_check_workflow) is None:
            raise SettingsError(
                "APP_CHECK_WORKFLOW must look like owner/repo/.github/workflows/file.yml@refs/heads/branch"
            )
        if self.workflow_version not in {"v1", "v2"}:
            raise SettingsError("GITHUB_WORKFLOW_VERSION must be v1 or v2")
        if not math.isfinite(self.poll_interval_s) or self.poll_interval_s < 30:
            raise SettingsError("GITHUB_POLL_INTERVAL_S must be at least 30")
        if self.max_starts_per_cycle < 1:
            raise SettingsError("GITHUB_MAX_STARTS_PER_CYCLE must be positive")
        if self.max_starts_per_day < self.max_starts_per_cycle:
            raise SettingsError(
                "GITHUB_MAX_STARTS_PER_DAY must be at least GITHUB_MAX_STARTS_PER_CYCLE"
            )
        if not 100 <= self.body_max_chars <= 100_000:
            raise SettingsError("GITHUB_BODY_MAX_CHARS must be between 100 and 100000")
