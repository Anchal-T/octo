"""Read-only activity view behind the public feed (GET /v1/activity).

The store says which issues the bot processed and which PRs it opened. Titles,
PR diff sizes and the evidence comment are read from GitHub with GET requests
only, cached in memory, and limited by a time budget so public traffic cannot
use up the poller's rate limit or hold a request open.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from agentteam_common import workflow_key
from agentteam_contracts import (
    GithubActivity,
    IssueActivity,
    PrEvidenceSummary,
    PullRequestActivity,
)

from .client import GithubClient, GithubFailure
from .rules import parse_evidence_comment, parse_evidence_marker
from .store import IssueRow, PullRequestRow, Store

logger = logging.getLogger(__name__)

ACTIVITY_MAX_ITEMS = 50
# How long a GitHub read stays fresh before it is fetched again.
ACTIVITY_GITHUB_CACHE_S = 300.0
# A PR whose evidence comment is not posted yet is checked again sooner.
ACTIVITY_GITHUB_MISS_CACHE_S = 30.0
# Total time one activity request may spend on GitHub reads.
ACTIVITY_GITHUB_BUDGET_S = 3.0
_TITLE_MAX_CHARS = 500


@dataclass(frozen=True)
class _PrDetail:
    key: tuple[str, str]
    title: str | None
    additions: int | None
    deletions: int | None
    evidence: PrEvidenceSummary | None


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


class ActivityReader:
    def __init__(
        self,
        *,
        store: Store,
        github: GithubClient,
        repo: str,
        monotonic: Callable[[], float] = time.monotonic,
        cache_s: float = ACTIVITY_GITHUB_CACHE_S,
        miss_cache_s: float = ACTIVITY_GITHUB_MISS_CACHE_S,
        budget_s: float = ACTIVITY_GITHUB_BUDGET_S,
    ) -> None:
        self.store = store
        self.github = github
        self.repo = repo
        self.monotonic = monotonic
        self.cache_s = cache_s
        self.miss_cache_s = miss_cache_s
        self.budget_s = budget_s
        self._titles: dict[int, tuple[float, str | None]] = {}
        self._prs: dict[int, tuple[float, _PrDetail]] = {}
        self._lock = asyncio.Lock()

    async def read(self, limit: int) -> GithubActivity:
        limit = max(1, min(limit, ACTIVITY_MAX_ITEMS))
        entries = []
        for row in self.store.list_issues():
            submitted_at = _parse_time(row.submitted_at)
            if submitted_at is None:
                continue  # never handed to the workflow, so not processed
            pr = self.store.get_pull_request_for_issue(row.issue_key, row.attempt)
            times = [submitted_at, _parse_time(row.finished_at)]
            if pr is not None:
                times += [_parse_time(pr.updated_at), _parse_time(pr.decided_at)]
            activity_at = max(value for value in times if value is not None)
            entries.append((activity_at, row, pr))
        entries.sort(key=lambda entry: (entry[0], entry[1].number), reverse=True)
        selected = entries[:limit]

        async with self._lock:
            await self._refresh([(row, pr) for _, row, pr in selected])

        return GithubActivity(
            repo=self.store.get_meta("repo_full_name") or self.repo,
            items=[
                self._item(activity_at, row, pr) for activity_at, row, pr in selected
            ],
        )

    def _item(
        self, activity_at: datetime, row: IssueRow, pr: PullRequestRow | None
    ) -> IssueActivity:
        cached_title = self._titles.get(row.number)
        return IssueActivity(
            issue_key=row.issue_key,
            number=row.number,
            attempt=row.attempt,
            state=row.state,
            result_status=row.result_status,
            title=None if cached_title is None else cached_title[1],
            submitted_at=_parse_time(row.submitted_at),
            finished_at=_parse_time(row.finished_at),
            activity_at=activity_at,
            pull_request=None if pr is None else self._pull_request(pr),
        )

    def _pull_request(self, pr: PullRequestRow) -> PullRequestActivity:
        cached = self._prs.get(pr.pr_number)
        detail = None
        if cached is not None and cached[1].key == self._pr_key(pr):
            detail = cached[1]
        return PullRequestActivity(
            number=pr.pr_number,
            state=pr.state,
            decision=pr.decision,
            updated_at=_parse_time(pr.updated_at),
            decided_at=_parse_time(pr.decided_at),
            title=None if detail is None else detail.title,
            additions=None if detail is None else detail.additions,
            deletions=None if detail is None else detail.deletions,
            evidence=None if detail is None else detail.evidence,
        )

    @staticmethod
    def _pr_key(pr: PullRequestRow) -> tuple[str, str]:
        return (pr.head_sha, pr.updated_at)

    def _fresh(self, fetched_at: float, ttl: float) -> bool:
        return self.monotonic() - fetched_at < ttl

    async def _refresh(self, selected: list[tuple[IssueRow, PullRequestRow | None]]):
        self_login = self.store.get_meta("self_login")
        try:
            async with asyncio.timeout(self.budget_s):
                for row, pr in selected:
                    if self.github.rate_limit_floor_reached:
                        return
                    await self._refresh_title(row.number)
                    if pr is not None:
                        await self._refresh_pr(pr, self_login)
        except TimeoutError:
            logger.info("activity GitHub reads stopped at the time budget")
        except GithubFailure as error:
            logger.info("activity GitHub reads stopped: %s", error.outcome.error_code)

    async def _refresh_title(self, number: int) -> None:
        cached = self._titles.get(number)
        if cached is not None and self._fresh(cached[0], self.cache_s):
            return
        try:
            title: str | None = (await self.github.get_issue(number)).title
        except GithubFailure as error:
            if error.outcome.outcome != "not_found":
                raise
            title = None
        self._titles[number] = (
            self.monotonic(),
            None if title is None else title[:_TITLE_MAX_CHARS],
        )

    async def _pull_request_stats_or_none(self, pr_number: int):
        try:
            return await self.github.get_pull_request_stats(pr_number)
        except GithubFailure as error:
            if error.outcome.outcome != "not_found":
                raise
            return None

    async def _refresh_pr(self, pr: PullRequestRow, self_login: str | None) -> None:
        cached = self._prs.get(pr.pr_number)
        if cached is not None and cached[1].key == self._pr_key(pr):
            ttl = self.cache_s if cached[1].evidence else self.miss_cache_s
            if self._fresh(cached[0], ttl):
                return
        stats = await self._pull_request_stats_or_none(pr.pr_number)
        if stats is None:
            # GitHub no longer has this PR. Cache that miss, so the rest of the
            # refresh continues and the PR is not re-read on every request.
            self._prs[pr.pr_number] = (
                self.monotonic(),
                _PrDetail(
                    key=self._pr_key(pr),
                    title=None,
                    additions=None,
                    deletions=None,
                    evidence=None,
                ),
            )
            return
        evidence = None
        if self_login:
            run_key = workflow_key(pr.issue_key, pr.attempt)
            for comment in await self.github.list_comments(pr.pr_number):
                if (
                    comment.author_login.casefold() == self_login.casefold()
                    and parse_evidence_marker(comment.body) == run_key
                ):
                    evidence = parse_evidence_comment(comment.body)
                    break
        self._prs[pr.pr_number] = (
            self.monotonic(),
            _PrDetail(
                key=self._pr_key(pr),
                title=stats.title[:_TITLE_MAX_CHARS] or None,
                additions=stats.additions,
                deletions=stats.deletions,
                evidence=evidence,
            ),
        )
