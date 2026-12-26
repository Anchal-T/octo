"""What octo is asked to try out, and what it found."""

from datetime import datetime
from typing import Literal

from pydantic import Field

from .models import Contract

REPO_PATTERN = r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$"
RUN_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{2,39}$"

AppCheckStatus = Literal[
    "completed", "could_not_start", "quota_exhausted", "throttled", "failed"
]


class AppCheckRequest(Contract):
    run_id: str = Field(pattern=RUN_ID_PATTERN)
    repo: str = Field(pattern=REPO_PATTERN)
    # Things the owner wants tried, in their words. octo adds its own.
    flows: list[str] = Field(default_factory=list, max_length=10)


class AppFinding(Contract):
    id: str = Field(pattern=r"^[0-9a-f]{16}$")
    title: str
    goal: str
    steps: list[str]
    expected: str
    actual: str
    # fixed: a change was proven to work. confirmed: real, but not fixed yet.
    status: Literal["fixed", "confirmed", "not_a_bug", "not_repeatable"]
    reason: str | None = None
    patch: str | None = None
    pr_number: int | None = None
    pr_url: str | None = None


class AppCheckResult(Contract):
    run_id: str
    repo: str
    status: AppCheckStatus
    reason: str | None = None
    pages_seen: int = Field(default=0, ge=0)
    goals_tried: list[str] = Field(default_factory=list)
    flows_working: int = Field(default=0, ge=0)
    findings: list[AppFinding] = Field(default_factory=list)
    retry_at: datetime | None = None


class AppCheckStart(Contract):
    """What a check on GitHub's machines is told when it begins."""

    run_id: str
    repo: str
    default_branch: str
    flows: list[str] = Field(default_factory=list)


class AppCheckStage(Contract):
    stage: Literal["starting_app", "using_app", "confirming", "fixing"]


class AppCheckState(Contract):
    """Progress of the latest check, for the website and the CLI."""

    run_id: str
    repo: str
    stage: str
    result: AppCheckResult | None = None
