"""Record which GitHub repository a signed-in Clerk user chose.

Step one only stores the connection. This module does not expose HTTP routes,
verify GitHub App installations, read issues or comments, or open pull
requests; those are later steps.
"""

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from .settings import FORBIDDEN_UPSTREAM_REPOS
from .store import Store

_REPO_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class RepoConnectionError(ValueError):
    pass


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
            "repo_full_name must be a fork, never an upstream repository"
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
