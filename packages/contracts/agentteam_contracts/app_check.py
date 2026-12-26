"""What octo is asked to try out, and what it found."""

from datetime import datetime
from typing import Annotated, Literal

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
    # unfinished: it was never built, and only its owner can say what it should do.
    status: Literal["fixed", "confirmed", "unfinished", "not_a_bug", "not_repeatable"]
    reason: str | None = None
    question: str | None = None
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


class AppCheckActivity(Contract):
    """One thing octo did in the app, in words its owner can follow."""

    seq: int = Field(ge=1, le=10_000)
    at: datetime
    kind: Literal[
        "stage", "app",  # how far the check is, and what kind of app it found
        "goal", "step", "saw", "problem", "goal_end",  # using the app
        "repeated", "decided", "fixing", "fixed",  # one finding
        "model", "tool",  # the journal: every model call and everything run
    ]
    text: str = Field(max_length=400)
    # A model's reply, a command's output or the change itself.
    detail: str | None = Field(default=None, max_length=4000)
    goal: int | None = Field(default=None, ge=1)
    finding_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    outcome: Literal[
        "works", "problem", "unfinished", "failed", "bug", "not_a_bug", "not_repeatable", "completed", "stopped"
    ] | None = None
    has_picture: bool = False
    # For a step: the page it ended on, and where on the picture before it octo pointed.
    page: str | None = Field(default=None, max_length=300)
    point: tuple[Annotated[float, Field(ge=0, le=1)], Annotated[float, Field(ge=0, le=1)]] | None = None
    # For the journal.
    name: str | None = Field(default=None, max_length=160)
    role: str | None = Field(default=None, max_length=40)
    model: str | None = Field(default=None, max_length=120)
    took_ms: int | None = Field(default=None, ge=0)
    tokens: int | None = Field(default=None, ge=0)


class AppCheckActivityUpload(AppCheckActivity):
    picture: str | None = Field(default=None, max_length=200_000)  # a JPEG, in base64


class AppCheckActivityBatch(Contract):
    items: list[AppCheckActivityUpload] = Field(min_length=1, max_length=50)


class AppCheckState(Contract):
    """Progress of the latest check, for the website and the CLI."""

    run_id: str
    repo: str
    stage: str
    result: AppCheckResult | None = None
    # Only for checks on GitHub's machines, and only for the latest check of a repo.
    activity: list[AppCheckActivity] = Field(default_factory=list)
    github_url: str | None = None
