"""Contracts for the public read-only feed and the internal reads behind it.

`PublicFeed` is what the `gateway` service serves to the public website. The
other models are internal read responses: `GithubActivity` from the `github`
service and `RunProgress` from the `workflow` service. Every field that an
owning service cannot source is `None`; nothing here carries a default value
that could be mistaken for real data.
"""

from datetime import datetime
from typing import Literal

from pydantic import Field

from .models import Contract

TriageKind = Literal["bug", "feature", "question", "docs", "other"]
TriagePriority = Literal["low", "medium", "high"]
ReviewVerdict = Literal["approve", "changes_requested"]
RunStep = Literal["triage", "reproduce", "fix", "test", "pull_request"]
FeedStage = Literal[
    "triage", "reproduce", "fix", "test", "pull_request", "done", "stopped"
]
FeedStatus = Literal[
    "running", "waiting", "awaiting_approval", "approved", "rejected", "failed"
]
RunState = Literal[
    "running",
    "timed_wait",
    "awaiting_approval",
    "suspended",
    "paused",
    "quota_stop",
    "throttled",
    "dead_letter",
    "completed",
    "history_only",
]
RunOutcome = Literal["approved", "rejected", "failed", "quota_exhausted", "throttled"]
IssueIntakeState = Literal[
    "ignored",
    "skipped",
    "pending_start",
    "submitted",
    "finished",
    "failed",
    "cancelled",
]
IssueResultStatus = Literal[
    "committed", "quota_exhausted", "throttled", "approved", "rejected", "failed"
]


class FeedTriage(Contract):
    kind: TriageKind
    priority: TriagePriority
    area: str = Field(min_length=1, max_length=80)


# --- Public feed (gateway GET /v1/public/feed) ---


class FeedPullRequest(Contract):
    number: int = Field(ge=1)
    url: str
    title: str | None = Field(default=None, max_length=200)
    additions: int | None = Field(default=None, ge=0)
    deletions: int | None = Field(default=None, ge=0)


class FeedEvidence(Contract):
    repro_failed_before: bool | None = None
    repro_passed_after: bool | None = None
    suite: str | None = Field(default=None, max_length=200)
    reviewer_verdict: ReviewVerdict | None = None


class PublicFeedItem(Contract):
    issue_number: int = Field(ge=1)
    issue_title: str | None = Field(default=None, max_length=200)
    issue_url: str
    stage: FeedStage | None = None
    status: FeedStatus | None = None
    triage: FeedTriage | None = None
    pull_request: FeedPullRequest | None = None
    evidence: FeedEvidence | None = None
    updated_at: datetime


class PublicFeed(Contract):
    repo: str
    generated_at: datetime
    items: list[PublicFeedItem] = Field(max_length=50)


# --- github GET /v1/activity ---


class PrEvidenceSummary(Contract):
    """Fields parsed from the bot's own PR evidence comment."""

    repro_failed_before: bool | None = None
    repro_passed_after: bool | None = None
    suite_passed: bool | None = None
    suite_summary: str | None = Field(default=None, max_length=500)
    reviewer_verdict: ReviewVerdict | None = None
    triage: FeedTriage | None = None


class PullRequestActivity(Contract):
    number: int = Field(ge=1)
    state: Literal["open", "closed", "merged"]
    decision: Literal["pending", "approved", "rejected"]
    updated_at: datetime | None = None
    decided_at: datetime | None = None
    title: str | None = Field(default=None, max_length=500)
    additions: int | None = Field(default=None, ge=0)
    deletions: int | None = Field(default=None, ge=0)
    evidence: PrEvidenceSummary | None = None


class IssueActivity(Contract):
    issue_key: str = Field(min_length=1, max_length=200)
    number: int = Field(ge=1)
    attempt: int = Field(ge=1, le=99)
    state: IssueIntakeState
    result_status: IssueResultStatus | None = None
    title: str | None = Field(default=None, max_length=500)
    submitted_at: datetime | None = None
    finished_at: datetime | None = None
    activity_at: datetime
    pull_request: PullRequestActivity | None = None


class GithubActivity(Contract):
    repo: str = Field(min_length=1, max_length=200)
    items: list[IssueActivity] = Field(max_length=50)


# --- workflow GET /v2/issues/{issue_id}/progress ---


class RunProgress(Contract):
    issue_id: str = Field(min_length=1, max_length=200)
    attempt: int = Field(ge=1, le=99)
    state: RunState | None = None
    outcome: RunOutcome | None = None
    step: RunStep | None = None
    triage: FeedTriage | None = None
