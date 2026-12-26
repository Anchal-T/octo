"""What people do in each connected app, and on which commits it worked.

Written only when a check ends, in one transaction with the check's result. Every row
is found by `repo_id`, so one repository never sees another's.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from agentteam_contracts import (
    AppCheckResult,
    AppJourney,
    AppJourneyOutcome,
    AppMap,
    AppMapCell,
    AppMapCommit,
    AppMapRow,
)
from agentteam_contracts.app_check import MAX_JOURNEYS

from .store import Store

COMMITS_KEPT = 30
NAME_CHARS = 60
# Steps are free-form, so their size is capped here as well as their number.
JOURNEY_CHARS = 20_000
_NEWEST_FIRST = "CAST(github_run AS INTEGER) DESC"


@dataclass(frozen=True)
class Tried:
    """The check whose result is being applied."""

    repo_id: int
    repo: str
    github_run: str
    commit: str | None
    pull_request: int | None
    at: datetime
    opened_at: str | None  # when a person asked for the check


def name_of(journey: AppJourney) -> str:
    """What people read for it. A goal can be a whole paragraph of instructions."""
    return (journey.name or journey.goal)[:NAME_CHARS]


def read_journeys(store: Store, repo_id: int) -> list[AppJourney]:
    with store.connection() as connection:
        rows = connection.execute(
            "SELECT journey_json FROM app_journey WHERE repo_id = ? ORDER BY position", (repo_id,)
        ).fetchall()
    return [AppJourney.model_validate_json(row["journey_json"]) for row in rows]


@dataclass(frozen=True)
class _Known:
    position: int
    unsteady: int
    journey: AppJourney
    changed_at: str | None


def _known(connection: sqlite3.Connection, repo_id: int) -> dict[str, _Known]:
    rows = connection.execute(
        "SELECT * FROM app_journey WHERE repo_id = ? ORDER BY position", (repo_id,)
    ).fetchall()
    return {
        row["journey_id"]: _Known(
            row["position"], row["unsteady"], AppJourney.model_validate_json(row["journey_json"]), row["changed_at"]
        )
        for row in rows
    }


def goals(connection: sqlite3.Connection, repo_id: int) -> dict[str, dict[str, Any]]:
    """The name of each journey, and what the owner knows about it, before a result changes that."""

    def last(journey_id: str) -> dict[str, Any]:
        row = connection.execute(
            "SELECT outcome_json FROM app_journey_result WHERE repo_id = ? AND journey_id = ? "
            f"ORDER BY {_NEWEST_FIRST} LIMIT 1", (repo_id, journey_id),
        ).fetchone()
        return json.loads(row["outcome_json"]) if row else {}

    return {
        journey_id: {
            "name": name_of(known.journey), "broken": known.journey.broken,
            "unasked": bool(last(journey_id).get("unasked")),
        }
        for journey_id, known in _known(connection, repo_id).items()
    }


def apply(connection: sqlite3.Connection, check: Tried, result: AppCheckResult) -> None:
    """Keep what the finished check learned. A pull request's repeat changes nothing."""
    if check.pull_request is not None:
        return
    # GitHub numbers its runs in the order they are made, so a run older than one already
    # applied must not take `worked_at` back to an older commit.
    seen = connection.execute(
        "SELECT value FROM meta WHERE repo_id = ? AND key = 'journeys_run'", (check.repo_id,)
    ).fetchone()
    late = seen is not None and int(check.github_run) < int(seen["value"])
    if result.kind == "explore":
        _learn(connection, check, result, late)
    else:
        _update(connection, check, result, late)
    if not late:
        connection.execute(
            "INSERT INTO meta (repo_id, key, value) VALUES (?, 'journeys_run', ?) "
            "ON CONFLICT(repo_id, key) DO UPDATE SET value = excluded.value",
            (check.repo_id, check.github_run),
        )
    _forget_old_commits(connection, check.repo_id)


def _fits(journey: AppJourney) -> bool:
    return len(journey.model_dump_json()) <= JOURNEY_CHARS


def _save(
    connection: sqlite3.Connection, repo_id: int, journey: AppJourney, position: int,
    unsteady: int = 0, changed_at: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO app_journey (repo_id, journey_id, position, unsteady, journey_json, changed_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(repo_id, journey_id) DO UPDATE SET "
        "position=excluded.position, unsteady=excluded.unsteady, journey_json=excluded.journey_json, "
        "changed_at=excluded.changed_at",
        (repo_id, journey.id, position, unsteady, journey.model_dump_json(), changed_at),
    )


def _forget(connection: sqlite3.Connection, repo_id: int, journey_id: str) -> None:
    connection.execute("DELETE FROM app_journey WHERE repo_id = ? AND journey_id = ?", (repo_id, journey_id))


def _record(
    connection: sqlite3.Connection, check: Tried, result: AppCheckResult, outcome: AppJourneyOutcome
) -> None:
    """One cell of the grid, with the pull request octo offered for it, if any."""
    cell = outcome.model_dump(mode="json", exclude={"learned"})
    finding = next((item for item in result.findings if item.id == outcome.finding_id), None)
    # The link is shown to the owner, so only one into their own repo is kept.
    if finding and finding.pr_url and finding.pr_url.startswith(f"https://github.com/{check.repo}/pull/"):
        cell |= {"pr_number": finding.pr_number, "pr_url": finding.pr_url}
    connection.execute(
        "INSERT INTO app_journey_result "
        "(repo_id, commit_sha, journey_id, outcome_json, tried_at, commit_title, github_run) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(repo_id, commit_sha, journey_id) DO UPDATE SET outcome_json=excluded.outcome_json, "
        "tried_at=excluded.tried_at, commit_title=excluded.commit_title, github_run=excluded.github_run",
        (
            check.repo_id, check.commit, outcome.journey_id, json.dumps(cell), check.at.isoformat(),
            result.commit_title, check.github_run,
        ),
    )


def _learn(connection: sqlite3.Connection, check: Tried, result: AppCheckResult, late: bool) -> None:
    """A completed explore hands over the whole list; an unfinished one only adds to it."""
    known = _known(connection, check.repo_id)
    # What a repeat changed after the explore began, the explore never saw.
    unseen = {
        journey_id for journey_id, item in known.items()
        if item.changed_at and check.opened_at and item.changed_at >= check.opened_at
    }
    if result.status == "completed":
        sent = {journey.id for journey in result.journeys}
        for journey_id in set(known) - sent - unseen:
            _forget(connection, check.repo_id, journey_id)
            del known[journey_id]
    position = max((item.position for item in known.values()), default=0)
    for journey in result.journeys:
        # The list holds known ones that did not work this time too, with the commit they last did.
        works = journey.worked_at is not None and journey.worked_at == check.commit
        if not _fits(journey):
            continue
        if journey.id in known:
            # A copy that did not work here says nothing new about a known one.
            if works and not late and journey.id not in unseen:
                _save(connection, check.repo_id, journey, known[journey.id].position)
        elif len(known) < MAX_JOURNEYS:
            position += 1
            _save(connection, check.repo_id, journey, position)
            known[journey.id] = _Known(position, 0, journey, None)
        else:
            continue
        if check.commit and (works or journey.worked_at is None):
            _record(connection, check, result, AppJourneyOutcome(
                journey_id=journey.id, outcome="works" if works else "waiting",
                finding_id=journey.finding_id,
            ))


def _update(connection: sqlite3.Connection, check: Tried, result: AppCheckResult, late: bool) -> None:
    known = _known(connection, check.repo_id)
    now = check.at.isoformat()
    for outcome in result.outcomes:
        item = known.get(outcome.journey_id)
        if item is None:
            continue
        journey, position, kept = item.journey, item.position, outcome.journey_id
        if not late:
            healthy = {"worked_at": check.commit, "broken": False, "suspects": [], "finding_id": None}
            if outcome.outcome == "works":
                recovered = journey.broken or journey.worked_at is None or item.unsteady
                _save(
                    connection, check.repo_id, journey.model_copy(update=healthy), position,
                    changed_at=now if recovered else item.changed_at,
                )
            elif outcome.outcome == "changed" and outcome.learned and _fits(outcome.learned):
                learned = outcome.learned.model_copy(update=healthy | {"name": outcome.learned.name or journey.name})
                _forget(connection, check.repo_id, journey.id)
                _save(connection, check.repo_id, learned, position, changed_at=now)
                kept = learned.id
            elif outcome.outcome == "broke":
                broken = journey.model_copy(update={
                    "broken": True, "suspects": outcome.suspects,
                    "finding_id": outcome.finding_id or journey.finding_id,
                })
                _save(connection, check.repo_id, broken, position, changed_at=now)
            elif outcome.outcome in {"removed", "stale"} or (outcome.outcome == "unsteady" and item.unsteady):
                _forget(connection, check.repo_id, journey.id)
            elif outcome.outcome == "unsteady":
                _save(connection, check.repo_id, journey, position, unsteady=1, changed_at=now)
        if check.commit:
            _record(connection, check, result, outcome.model_copy(update={"journey_id": kept}))


def _forget_old_commits(connection: sqlite3.Connection, repo_id: int) -> None:
    old = connection.execute(
        "SELECT commit_sha FROM app_journey_result WHERE repo_id = ? GROUP BY commit_sha "
        "ORDER BY MAX(CAST(github_run AS INTEGER)) DESC LIMIT -1 OFFSET ?",
        (repo_id, COMMITS_KEPT),
    ).fetchall()
    connection.executemany(
        "DELETE FROM app_journey_result WHERE repo_id = ? AND commit_sha = ?",
        [(repo_id, row["commit_sha"]) for row in old],
    )


def read_map(store: Store, repo_id: int, repo: str) -> AppMap:
    with store.connection() as connection:
        known = _known(connection, repo_id)
        rows = connection.execute(
            f"SELECT * FROM app_journey_result WHERE repo_id = ? ORDER BY {_NEWEST_FIRST}, tried_at DESC",
            (repo_id,),
        ).fetchall()
        # The runs whose story is still kept, so that they can still be watched.
        watchable = {
            row["github_run"]: row["run_id"]
            for row in connection.execute(
                "SELECT r.run_id, r.github_run FROM meta m JOIN app_check_run r ON r.run_id = m.value "
                "WHERE m.repo_id = ? AND m.key IN ('story:r', 'story:p')",
                (repo_id,),
            )
        }
    commits: dict[str, AppMapCommit] = {}
    cells: dict[str, list[AppMapCell]] = {journey_id: [] for journey_id in known}
    for row in rows:
        sha = row["commit_sha"]
        if sha not in commits:
            commits[sha] = AppMapCommit(
                sha=sha, title=row["commit_title"], at=datetime.fromisoformat(row["tried_at"]),
                github_url=f"https://github.com/{repo}/actions/runs/{row['github_run']}",
            )
        elif commits[sha].title is None:
            commits[sha] = commits[sha].model_copy(update={"title": row["commit_title"]})
        if row["github_run"] in watchable:
            commits[sha] = commits[sha].model_copy(update={"run_id": watchable[row["github_run"]]})
        if row["journey_id"] in cells:
            cell = json.loads(row["outcome_json"])
            cells[row["journey_id"]].append(AppMapCell(
                sha=sha, outcome=cell["outcome"], step=cell["step"], reason=cell["reason"],
                suspects=cell["suspects"], pr_number=cell.get("pr_number"), pr_url=cell.get("pr_url"),
            ))
    return AppMap(
        repo=repo,
        commits=list(commits.values()),
        rows=[
            AppMapRow(
                journey_id=journey_id, goal=item.journey.goal, name=name_of(item.journey), told=item.journey.told,
                worked_at=item.journey.worked_at, cells=cells[journey_id],
            )
            for journey_id, item in known.items()
        ],
    )
