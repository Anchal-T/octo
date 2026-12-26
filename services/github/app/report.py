"""Tells the owner how a repeat went: a commit status, and a comment when it matters.

Every goal, step, reason and title came from the app or a model, so each is shown as
inline code. Nothing here may claim more than octo is sure of.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from agentteam_contracts import AppCheckResult, AppJourneyOutcome, CommitStatusRequest

from .client import GithubFailure
from .journeys import NAME_CHARS
from .pr_service import set_commit_status
from .receipts import GithubReceipts
from .repo_access import RepoAccess
from .schemas import Clock

logger = logging.getLogger(__name__)

CONTEXT = "octo"
MARKER = "<!-- octo:app-check -->"
# A first comment on a pull request is worth the interruption only for these.
_WORTH_SAYING = {"broke", "removed", "changed", "unexplained"}


def plain(text: str | None, limit: int = 200) -> str:
    """Untrusted words as inline code: no markup, links or @mentions work there."""
    words = " ".join((text or "").split()).replace("`", "'")
    if len(words) > limit:
        words = words[:limit] + "..."
    return f"`{words}`" if words else ""


def _no_longer_starts(result: AppCheckResult) -> bool:
    # The engine words it so only when the older commit still starts, so the code is the cause.
    return result.status == "could_not_start" and (result.reason or "").startswith("Your app started at")


def status(result: AppCheckResult) -> tuple[str, str]:
    """The commit status. Red only when octo is sure that something stopped working."""
    if _no_longer_starts(result):
        return "failure", "your app no longer starts on this commit"
    if result.status == "could_not_start":
        return "error", "octo could not try this commit"
    seen = [item.outcome for item in result.outcomes]
    counted = [item for item in seen if item not in {"waiting", "removed"}]
    working = sum(item in {"works", "changed"} for item in counted)
    broke = counted.count("broke")
    unasked = sum(item.unasked for item in result.outcomes)
    said = f"{working} of {len(counted)} things people do still work"
    removed = f"; {seen.count('removed')} removed on purpose" if "removed" in seen else ""
    if broke:
        return "failure", f"{said}; {broke} stopped working{removed}"
    if unasked:
        return "error", f"{said}; {unasked} stopped, and octo could not look into why yet{removed}"
    if not working and (result.status != "completed" or (counted and set(counted) == {"not_tried"})):
        return "error", "octo could not try this commit"
    if not counted:
        return "success", f"octo found nothing to repeat{removed}"
    if working == len(counted):
        return "success", f"{said}{removed}"
    return "success", f"{said}; octo is not sure about {len(counted) - working}{removed}"


def _line(outcome: AppJourneyOutcome, goal: str) -> str | None:
    step = f" at {plain(outcome.step)}" if plain(outcome.step) else ""
    said = {
        "broke": f"stopped working{step}.",
        "removed": "looks removed on purpose.",
        "changed": "still works, but another way now.",
        "unexplained": f"stops{step}. octo could not tell whether it broke or only moved."
        + (" It worked on the older code." if outcome.unasked else ""),
        "stale": f"fails{step}, on the older code too, so this change is not the cause.",
        "unsteady": "did not end the same way each time.",
        "not_tried": "was not tried.",
    }.get(outcome.outcome)
    if said is None:
        return None
    why = f" {plain(outcome.reason, 300)}" if outcome.outcome in {"broke", "removed"} else ""
    return f"- {plain(goal, NAME_CHARS) or 'Something people do'} {said}{why}".rstrip()


def _lines(result: AppCheckResult, goals: dict[str, dict[str, Any]]) -> list[str]:
    if _no_longer_starts(result):
        return [plain(result.reason, 300)]
    lines = (_line(item, goals.get(item.journey_id, {}).get("name", "")) for item in result.outcomes)
    return [line for line in lines if line]


def _pull_request_body(result: AppCheckResult, goals: dict[str, dict[str, Any]], commit: str, run_url: str) -> str:
    title = status(result)[1]
    listed = "\n".join(_lines(result, goals))
    return (
        f"{MARKER}\n**{title[0].upper()}{title[1:]}** on {plain(commit[:7])}.\n\n"
        + (f"{listed}\n\n" if listed else "")
        + f"octo repeated what people do in this app. [The run on GitHub]({run_url})."
    )


def _commit_body(result: AppCheckResult, goals: dict[str, dict[str, Any]], run_url: str) -> str | None:
    """For what newly broke on the default branch and got no pull request."""
    if _no_longer_starts(result):
        return (
            f"{MARKER}\n**Your app no longer starts.**\n\n{plain(result.reason, 300)}\n\n"
            f"[The run on GitHub]({run_url})."
        )
    offered = {item.id for item in result.findings if item.pr_url}
    lines = []
    for item in result.outcomes:
        known = goals.get(item.journey_id, {})
        if item.unasked:
            if known.get("unasked"):
                continue  # said when it began
        elif item.outcome != "broke" or item.finding_id in offered or known.get("broken"):
            continue
        if len(item.suspects) == 1:
            cause = f"Commit {item.suspects[0][:7]} {'is where it stopped' if item.unasked else 'broke it'}."
        elif item.suspects:
            cause = f"The cause is somewhere in these {len(item.suspects)} commits, ending at {item.suspects[-1][:7]}."
        else:
            cause = "octo could not tell which commit broke it."
        lines.append(f"{_line(item, known.get('name', ''))} {cause}")
    if not lines:
        return None
    listed = "\n".join(lines)
    return f"{MARKER}\n**Something people do in this app stopped working.**\n\n{listed}\n\n[The run on GitHub]({run_url})."


async def tell(
    access: RepoAccess,
    clock: Clock,
    *,
    run_id: str,
    github_run: str,
    commit: str,
    pull_request: int | None,
    result: AppCheckResult,
    goals: dict[str, dict[str, Any]],
) -> None:
    """Safe to call again: nothing is posted twice. A GitHub failure is only logged."""
    state, description = status(result)
    outcome = await set_commit_status(
        github=access.github, store=access.store, clock=clock, sha=commit,
        request=CommitStatusRequest(
            idempotency_key=f"check:{run_id}:status", state=state, description=description[:140], context=CONTEXT
        ),
    )
    if outcome.outcome != "ok":
        logger.warning("app_status_not_set outcome=%s", outcome.outcome)
    github, run_url = access.github, f"https://github.com/{access.settings.repo}/actions/runs/{github_run}"

    async def own(comments: list[Any]) -> Any:
        me = (await github.get_self()).casefold()
        return next(
            (item for item in comments
             if item.author_login.casefold() == me and re.match(re.escape(MARKER), item.body)),
            None,
        )

    async def on_pull_request(*, body: str, first: bool) -> int:
        existing = await own(await github.list_comments(pull_request))
        if existing is None:
            return await github.post_comment(pull_request, body) if first else 0
        if existing.body != body:
            await github.update_comment(existing.id, body)
        return existing.id

    async def on_commit(*, body: str) -> int:
        existing = await own(await github.list_commit_comments(commit))
        return existing.id if existing else await github.post_commit_comment(commit, body)

    receipts = GithubReceipts(access.store, github.repo, clock)
    try:
        if pull_request is not None:
            # An older run that ends late must not put its results over a newer one's.
            last = access.store.get_meta(f"app_comment:{pull_request}")
            if last is not None and int(github_run) < int(last):
                return
            first = _no_longer_starts(result) or any(item.outcome in _WORTH_SAYING for item in result.outcomes)
            await receipts.run(
                f"check:{run_id}", "github.app_comment", f"pulls/{pull_request}", int, on_pull_request,
                body=_pull_request_body(result, goals, commit, run_url), first=first,
            )
            access.store.set_meta(f"app_comment:{pull_request}", github_run)
            return
        down = _no_longer_starts(result)
        told = access.store.get_meta("app_down")
        if not down and result.status == "completed":
            access.store.set_meta("app_down", "")
        if down and told and told != run_id:
            return  # said on the commit where it began; the red status says the rest
        if body := _commit_body(result, goals, run_url):
            await receipts.run(
                f"check:{run_id}", "github.app_comment", f"commits/{commit}", int, on_commit, body=body
            )
            if down:
                access.store.set_meta("app_down", run_id)
    except GithubFailure as error:
        logger.warning("app_comment_not_posted error_type=%s outcome=%s", type(error).__name__, error.outcome.outcome)
