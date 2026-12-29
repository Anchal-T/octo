"""Record which GitHub repository a signed-in Clerk user chose.

This module only stores the connection and the checks started for it. The
routes, the installation check and the pull requests live elsewhere.
"""

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from agentteam_contracts import AppCheckAllowance

from .settings import FORBIDDEN_UPSTREAM_REPOS
from .store import Store

# The stage of a check that GitHub has not picked up yet, and how long it has for that.
WAITING = "waiting_for_github"
WAIT_FOR_START = timedelta(minutes=15)
_REPO_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class RepoConnectionError(ValueError):
    pass


class MonthUsedUp(Exception):
    """The person has no checks left this month."""


@dataclass(frozen=True)
class RepoConnection:
    clerk_user_id: str
    installation_id: int
    repo_id: int
    repo_full_name: str
    created_at: str


def _validate_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise RepoConnectionError(f"{name} must be a positive integer")
    return value


def _created_at(now: datetime | str) -> str:
    if isinstance(now, str):
        try:
            now = datetime.fromisoformat(now)
        except ValueError as error:
            raise RepoConnectionError("now must be an ISO-8601 timestamp") from error
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise RepoConnectionError("now must be a timezone-aware datetime")
    return now.astimezone(UTC).isoformat()


def connect_repo(
    store: Store,
    clerk_user_id: str,
    installation_id: int,
    repo_id: int,
    repo_full_name: str,
    now: datetime | str,
) -> RepoConnection:
    if not isinstance(clerk_user_id, str) or not clerk_user_id.strip():
        raise RepoConnectionError("clerk_user_id must be a non-empty string")
    _validate_positive_int("installation_id", installation_id)
    _validate_positive_int("repo_id", repo_id)
    if (
        not isinstance(repo_full_name, str)
        or _REPO_FULL_NAME_RE.fullmatch(repo_full_name) is None
    ):
        raise RepoConnectionError("repo_full_name must be in owner/name form")
    if repo_full_name.casefold() in FORBIDDEN_UPSTREAM_REPOS:
        raise RepoConnectionError(
            "that repository is someone else's project; connect your own copy of it"
        )
    created_at = _created_at(now)

    with store.connection() as connection:
        connection.execute(
            "INSERT INTO user_repo_connections "
            "(clerk_user_id, installation_id, repo_id, repo_full_name, created_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(clerk_user_id) DO UPDATE SET "
            "installation_id=excluded.installation_id, "
            "repo_id=excluded.repo_id, "
            "repo_full_name=excluded.repo_full_name, "
            "created_at=excluded.created_at",
            (
                clerk_user_id,
                installation_id,
                repo_id,
                repo_full_name,
                created_at,
            ),
        )
        row = connection.execute(
            "SELECT clerk_user_id, installation_id, repo_id, repo_full_name, "
            "created_at FROM user_repo_connections WHERE clerk_user_id = ?",
            (clerk_user_id,),
        ).fetchone()
    return _connection_row(row)


def get_connection(store: Store, clerk_user_id: str) -> RepoConnection | None:
    with store.connection() as connection:
        row = connection.execute(
            "SELECT clerk_user_id, installation_id, repo_id, repo_full_name, "
            "created_at FROM user_repo_connections WHERE clerk_user_id = ?",
            (clerk_user_id,),
        ).fetchone()
    return None if row is None else _connection_row(row)


def connection_for_repo(store: Store, repo_full_name: str) -> RepoConnection | None:
    with store.connection() as connection:
        row = connection.execute(
            "SELECT clerk_user_id, installation_id, repo_id, repo_full_name, "
            "created_at FROM user_repo_connections "
            "WHERE repo_full_name = ? COLLATE NOCASE ORDER BY created_at DESC LIMIT 1",
            (repo_full_name,),
        ).fetchone()
    return None if row is None else _connection_row(row)


def latest_app_check(store: Store, repo_id: int) -> str | None:
    """The run id of the last check a person started for this repo."""
    with store.connection() as connection:
        row = connection.execute(
            "SELECT run_id FROM app_checks WHERE repo_id = ? AND kind = 'explore' "
            "ORDER BY day DESC, number DESC LIMIT 1",
            (repo_id,),
        ).fetchone()
    return None if row is None else str(row["run_id"])


def owns_app_check(store: Store, repo_id: int, run_id: str) -> bool:
    with store.connection() as connection:
        row = connection.execute(
            "SELECT 1 FROM app_checks WHERE run_id = ? AND repo_id = ?", (run_id, repo_id)
        ).fetchone()
    return row is not None


def checks_this_month(
    connection: sqlite3.Connection, clerk_user_id: str, repo_id: int, now: datetime
) -> int:
    """How many of this month's checks a person has used.

    Another account's checks of the same repo count too, so that a second account
    doesn't bring new ones. A check that never got as far as asking a model doesn't
    count: the app could not be started, or GitHub never picked the check up.
    """
    now = now.astimezone(UTC)
    return connection.execute(
        "SELECT COUNT(*) FROM app_checks c LEFT JOIN app_check_run r USING (run_id) "
        "WHERE c.kind = 'explore' AND c.day LIKE ? AND (c.clerk_user_id = ? OR c.repo_id = ?) "
        "AND COALESCE(json_extract(r.result_json, '$.status'), '') != 'could_not_start' "
        "AND NOT (COALESCE(r.stage, '') = ? AND r.updated_at < ?)",
        (
            now.strftime("%Y%m") + "%", clerk_user_id, repo_id,
            WAITING, (now - WAIT_FOR_START).isoformat(),
        ),
    ).fetchone()[0]


def next_month(now: datetime) -> date:
    """The day a person's checks start again."""
    now = now.astimezone(UTC)
    return date(now.year + now.month // 12, now.month % 12 + 1, 1)


def app_check_allowance(
    store: Store, clerk_user_id: str, repo_id: int, now: datetime, *, per_month: int
) -> AppCheckAllowance:
    with store.connection() as connection:
        used = checks_this_month(connection, clerk_user_id, repo_id, now)
    return AppCheckAllowance(limit=per_month, left=max(0, per_month - used), again_on=next_month(now))


def reserve_app_check(
    store: Store, clerk_user_id: str, repo_id: int, now: datetime, *, per_day: int, per_month: int
) -> str | None:
    """Take a person's next check, or None when today's are used up for this repo."""
    day = now.astimezone(UTC).strftime("%Y%m%d")
    with store.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if checks_this_month(connection, clerk_user_id, repo_id, now) >= per_month:
            raise MonthUsedUp
        used = connection.execute(
            "SELECT COUNT(*) FROM app_checks WHERE repo_id = ? AND day = ? AND kind = 'explore'",
            (repo_id, day),
        ).fetchone()[0]
        if used >= per_day:
            return None
        run_id = f"r{repo_id}-{day}-{used + 1}"
        connection.execute(
            "INSERT INTO app_checks (run_id, repo_id, day, number, clerk_user_id) VALUES (?, ?, ?, ?, ?)",
            (run_id, repo_id, day, used + 1, clerk_user_id),
        )
    return run_id


def release_app_check(store: Store, run_id: str) -> None:
    """Give back a check that never started."""
    with store.connection() as connection:
        connection.execute("DELETE FROM app_checks WHERE run_id = ?", (run_id,))
        connection.execute("DELETE FROM app_check_run WHERE run_id = ?", (run_id,))


def disconnect_repo(store: Store, clerk_user_id: str) -> bool:
    with store.connection() as connection:
        cursor = connection.execute(
            "DELETE FROM user_repo_connections WHERE clerk_user_id = ?",
            (clerk_user_id,),
        )
    return cursor.rowcount > 0


def _connection_row(row: sqlite3.Row) -> RepoConnection:
    return RepoConnection(
        clerk_user_id=row["clerk_user_id"],
        installation_id=int(row["installation_id"]),
        repo_id=int(row["repo_id"]),
        repo_full_name=row["repo_full_name"],
        created_at=row["created_at"],
    )
