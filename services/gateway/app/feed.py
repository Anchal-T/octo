"""Assemble the public feed from recorded state, and cache it.

Every value comes from a github or workflow read. When neither source has a
value, the field is None; nothing is inferred or defaulted.
"""

import asyncio
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import httpx
from agentteam_contracts import (
    FeedEvidence,
    FeedPullRequest,
    FeedTriage,
    IssueActivity,
    PrEvidenceSummary,
    PublicFeed,
    PublicFeedItem,
    RunProgress,
)
from agentteam_contracts.feed import FeedStage, FeedStatus

from .settings import GatewaySettings
from .upstream import UpstreamUnavailable, read_activity, read_all_progress

logger = logging.getLogger(__name__)

TEXT_MAX_CHARS = 200
_AREA_MAX_CHARS = 80
_PYTEST_DURATION_RE = re.compile(r" in [0-9]+(?:\.[0-9]+)?s$")
_SPACE_LIKE = {"\t", "\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"}

Placement = tuple[FeedStage | None, FeedStatus | None]

_RESULT_PLACEMENT: dict[str, Placement] = {
    "approved": ("done", "approved"),
    "rejected": ("done", "rejected"),
    "failed": ("stopped", "failed"),
    "quota_exhausted": ("stopped", "failed"),
    "throttled": ("stopped", "failed"),
    "committed": ("done", None),
}
_LIVE_STATUS: dict[str, FeedStatus] = {
    "running": "running",
    "suspended": "running",
    "timed_wait": "waiting",
    "paused": "waiting",
}


def clean_text(value: str | None, max_chars: int = TEXT_MAX_CHARS) -> str | None:
    """Untrusted text as plain text: no control or format characters, capped."""
    if value is None:
        return None
    kept = []
    for character in value:
        if character in _SPACE_LIKE:
            kept.append(" ")
        elif unicodedata.category(character) in {"Cc", "Cf", "Cs"}:
            continue
        else:
            kept.append(character)
    text = " ".join("".join(kept).split())
    return text[:max_chars].strip() or None


def _triage(value: FeedTriage | None) -> FeedTriage | None:
    if value is None:
        return None
    area = clean_text(value.area, _AREA_MAX_CHARS)
    if area is None:
        return None
    return FeedTriage(kind=value.kind, priority=value.priority, area=area)


def _suite(evidence: PrEvidenceSummary) -> str | None:
    summary = clean_text(evidence.suite_summary)
    if summary is not None:
        return _PYTEST_DURATION_RE.sub("", summary) or None
    if evidence.suite_passed is None:
        return None
    return "passed" if evidence.suite_passed else "failed"


def _evidence(value: PrEvidenceSummary | None) -> FeedEvidence | None:
    if value is None:
        return None
    return FeedEvidence(
        repro_failed_before=value.repro_failed_before,
        repro_passed_after=value.repro_passed_after,
        suite=_suite(value),
        reviewer_verdict=value.reviewer_verdict,
    )


def place(item: IssueActivity, progress: RunProgress | None) -> Placement:
    """Map the recorded github and workflow state to the public stage/status."""
    if item.state == "finished":
        if item.result_status is None:
            return (None, None)
        return _RESULT_PLACEMENT[item.result_status]
    if item.state == "failed":
        return ("stopped", "failed")

    state = None if progress is None else progress.state
    if state in {"completed", "quota_stop", "throttled"}:
        outcome = None if progress is None else progress.outcome
        return _RESULT_PLACEMENT.get(outcome or "", (None, None))
    if state == "dead_letter":
        return ("stopped", "failed")
    if state == "awaiting_approval":
        return ("pull_request", "awaiting_approval")
    if state in _LIVE_STATUS:
        return (progress.step, _LIVE_STATUS[state])

    # No live run evidence (unknown, purged or history only): use github's record.
    pr = item.pull_request
    if pr is not None:
        if pr.decision == "pending" and pr.state == "open":
            return ("pull_request", "awaiting_approval")
        if pr.decision in {"approved", "rejected"}:
            return ("pull_request", pr.decision)
        return ("pull_request", None)
    if item.state == "submitted":
        return (None, "running")
    return (None, None)


def build_item(
    repo: str, item: IssueActivity, progress: RunProgress | None
) -> PublicFeedItem:
    stage, status = place(item, progress)
    pr = item.pull_request
    pr_evidence = None if pr is None else pr.evidence
    triage = _triage(None if progress is None else progress.triage) or _triage(
        None if pr_evidence is None else pr_evidence.triage
    )
    return PublicFeedItem(
        issue_number=item.number,
        issue_title=clean_text(item.title),
        issue_url=f"https://github.com/{repo}/issues/{item.number}",
        stage=stage,
        status=status,
        triage=triage,
        pull_request=None
        if pr is None
        else FeedPullRequest(
            number=pr.number,
            url=f"https://github.com/{repo}/pull/{pr.number}",
            title=clean_text(pr.title),
            additions=pr.additions,
            deletions=pr.deletions,
        ),
        evidence=_evidence(pr_evidence),
        updated_at=item.activity_at.astimezone(UTC),
    )


async def assemble_feed(
    http: httpx.AsyncClient,
    settings: GatewaySettings,
    clock: Callable[[], datetime],
) -> PublicFeed:
    activity = await read_activity(http, settings)
    if activity.repo.casefold() != settings.public_repo.casefold():
        raise UpstreamUnavailable("github activity is for a different repository")
    items = [item for item in activity.items if item.submitted_at is not None]
    progress = await read_all_progress(http, settings, items)
    feed_items = [
        build_item(settings.public_repo, item, run)
        for item, run in zip(items, progress, strict=True)
    ]
    feed_items.sort(
        key=lambda entry: (entry.updated_at, entry.issue_number), reverse=True
    )
    return PublicFeed(
        repo=settings.public_repo,
        generated_at=clock().astimezone(UTC),
        items=feed_items,
    )


class FeedCache:
    """Keep the last good feed; refresh at most once per `cache_s`.

    A failed refresh keeps serving the last good feed (with its original
    `generated_at`) and is not retried until `cache_s` has passed again, so an
    outage does not turn every public request into an upstream call.
    """

    def __init__(
        self,
        build: Callable[[], Awaitable[PublicFeed]],
        *,
        cache_s: float,
        refresh_timeout_s: float,
        monotonic: Callable[[], float],
    ) -> None:
        self._build = build
        self._cache_s = cache_s
        self._refresh_timeout_s = refresh_timeout_s
        self._monotonic = monotonic
        self._feed: PublicFeed | None = None
        self._checked_at: float | None = None
        self._lock = asyncio.Lock()

    def _fresh(self) -> bool:
        return (
            self._checked_at is not None
            and self._monotonic() - self._checked_at < self._cache_s
        )

    async def get(self) -> PublicFeed | None:
        if self._fresh():
            return self._feed
        async with self._lock:
            if self._fresh():
                return self._feed
            try:
                async with asyncio.timeout(self._refresh_timeout_s):
                    self._feed = await self._build()
            except Exception as error:  # noqa: BLE001 - any failure keeps the last good feed
                logger.warning(
                    "public feed refresh failed (%s); keeping the last good feed, if any",
                    type(error).__name__,
                )
            self._checked_at = self._monotonic()
            return self._feed
