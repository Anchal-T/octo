import asyncio
import copy
import json
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from weakref import WeakValueDictionary

from .durable import TABLES, Changes, DurableCopy

IssueState = Literal[
    "ignored",
    "skipped",
    "pending_start",
    "submitted",
    "finished",
    "failed",
    "cancelled",
]
CommentKind = Literal["ack", "queued", "skip", "failure", "result"]
ResultStatus = Literal[
    "committed",
    "quota_exhausted",
    "throttled",
    "approved",
    "rejected",
    "failed",
]
PrState = Literal["open", "closed", "merged"]
PrDecision = Literal["pending", "approved", "rejected"]

_MIGRATE_V1_TO_V2 = (
    (
        "ALTER TABLE issue ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1 "
        "CHECK (attempt BETWEEN 1 AND 99)"
    ),
    "ALTER TABLE issue ADD COLUMN label_seen_at TEXT",
    (
        "CREATE TABLE admission ("
        "issue_key TEXT NOT NULL REFERENCES issue(issue_key), "
        "attempt INTEGER NOT NULL, "
        "admitted_at TEXT NOT NULL, "
        "PRIMARY KEY (issue_key, attempt))"
    ),
    "CREATE INDEX admission_admitted_at ON admission(admitted_at)",
    (
        "INSERT INTO admission SELECT issue_key, 1, admitted_at FROM issue "
        "WHERE admitted_at IS NOT NULL"
    ),
    (
        "CREATE TABLE comment_v2 ("
        "issue_key TEXT NOT NULL REFERENCES issue(issue_key), "
        "attempt INTEGER NOT NULL DEFAULT 1, "
        "kind TEXT NOT NULL CHECK (kind IN "
        "('ack','queued','skip','failure','result')), "
        "fingerprint TEXT NOT NULL, "
        "github_comment_id INTEGER NOT NULL, "
        "posted_at TEXT NOT NULL, "
        "PRIMARY KEY (issue_key, attempt, kind, fingerprint))"
    ),
    (
        "INSERT INTO comment_v2 SELECT issue_key, 1, kind, fingerprint, "
        "github_comment_id, posted_at FROM comment"
    ),
    "DROP TABLE comment",
    "ALTER TABLE comment_v2 RENAME TO comment",
    "UPDATE schema_version SET version = 2",
)


_MIGRATE_V2_TO_V3 = (
    (
        "CREATE TABLE issue_v3 ("
        "issue_key TEXT PRIMARY KEY, "
        "number INTEGER NOT NULL UNIQUE, "
        "state TEXT NOT NULL CHECK (state IN "
        "('ignored','skipped','pending_start','submitted','finished','failed','cancelled')), "
        "reason TEXT, "
        "deferred_reason TEXT, "
        "fingerprint TEXT NOT NULL, "
        "github_updated_at TEXT NOT NULL, "
        "created_at TEXT NOT NULL, "
        "start_attempts INTEGER NOT NULL DEFAULT 0 CHECK (start_attempts >= 0), "
        "admitted_at TEXT, "
        "submitted_at TEXT, "
        "finished_at TEXT, "
        "result_status TEXT CHECK (result_status IN "
        "('committed','quota_exhausted','throttled','approved','rejected','failed')), "
        "attempt INTEGER NOT NULL DEFAULT 1 CHECK (attempt BETWEEN 1 AND 99), "
        "label_seen_at TEXT)"
    ),
    (
        "INSERT INTO issue_v3 SELECT issue_key, number, state, reason, "
        "deferred_reason, fingerprint, github_updated_at, created_at, "
        "start_attempts, admitted_at, submitted_at, finished_at, result_status, "
        "attempt, label_seen_at FROM issue"
    ),
    "DROP TABLE issue",
    "ALTER TABLE issue_v3 RENAME TO issue",
    "CREATE INDEX issue_state_created ON issue(state, created_at)",
    "CREATE INDEX issue_admitted_at ON issue(admitted_at)",
    (
        "CREATE TABLE pull_request ("
        "pr_number INTEGER PRIMARY KEY, "
        "issue_key TEXT NOT NULL, "
        "attempt INTEGER NOT NULL CHECK (attempt BETWEEN 1 AND 99), "
        "branch TEXT NOT NULL, "
        "base_branch TEXT NOT NULL, "
        "head_sha TEXT NOT NULL, "
        "html_url TEXT NOT NULL, "
        "author_login TEXT NOT NULL, "
        "state TEXT NOT NULL CHECK (state IN ('open','closed','merged')), "
        "review_requested_sha TEXT, "
        "decision TEXT NOT NULL DEFAULT 'pending' CHECK (decision IN ('pending','approved','rejected')), "
        "decided_by TEXT, "
        "decision_reason TEXT, "
        "decided_review_id INTEGER, "
        "decided_head_sha TEXT, "
        "decided_at TEXT, "
        "delivered_at TEXT, "
        "created_at TEXT NOT NULL, "
        "updated_at TEXT NOT NULL)"
    ),
    "CREATE INDEX pull_request_state ON pull_request(state, pr_number)",
    "CREATE INDEX pull_request_issue_attempt ON pull_request(issue_key, attempt)",
    (
        "CREATE TABLE write_log ("
        "idempotency_key TEXT PRIMARY KEY, "
        "endpoint TEXT NOT NULL, "
        "request_sha256 TEXT NOT NULL, "
        "response_json TEXT NOT NULL, "
        "created_at TEXT NOT NULL)"
    ),
    "UPDATE schema_version SET version = 3",
)


# What version 5 added to tables an older file may already have. A table that is
# missing altogether is made by schema.sql.
_V5_COLUMNS = {
    "app_checks": (
        "kind TEXT NOT NULL DEFAULT 'explore'",
        "models_used INTEGER NOT NULL DEFAULT 0",
    ),
    "app_check_run": (
        "event TEXT NOT NULL DEFAULT 'repository_dispatch'",
        "commit_sha TEXT",
        "pull_request INTEGER",
        "goals_json TEXT",
        "opened_at TEXT",
    ),
}
_V6_COLUMNS = {"app_checks": ("clerk_user_id TEXT",)}


def _capture_script() -> str:
    """Temporary triggers that note the key of every row a connection really changes."""
    parts = ["CREATE TEMP TABLE changed_row (tbl TEXT, key TEXT);"]
    columns = {
        table: re.findall(r"^    ([a-z_0-9]+) (?:INTEGER|TEXT)", body, re.MULTILINE)
        for table, body in re.findall(
            r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", _SCHEMA, re.DOTALL
        )
    }
    for table, keys in TABLES.items():

        def note(row: str, table: str = table, keys: tuple[str, ...] = keys) -> str:
            key = ", ".join(f"{row}.{name}" for name in keys)
            return f"INSERT INTO changed_row VALUES ('{table}', json_array({key}));"

        differs = " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in columns[table])
        for event, when, body in (
            ("INSERT", "", note("NEW")),
            ("DELETE", "", note("OLD")),
            ("UPDATE", f"WHEN {differs}", note("OLD") + note("NEW")),
        ):
            parts.append(
                f"CREATE TEMP TRIGGER {table}_{event.lower()} AFTER {event} "
                f"ON main.{table} {when} BEGIN {body} END;"
            )
    return "\n".join(parts)


_SCHEMA = Path(__file__).with_name("schema.sql").read_text()
_CAPTURE = _capture_script()


class SchemaVersionError(RuntimeError):
    pass


class WriteConflictError(RuntimeError):
    pass


@dataclass(frozen=True)
class IssueRow:
    issue_key: str
    number: int
    state: IssueState
    reason: str | None
    deferred_reason: str | None
    fingerprint: str
    github_updated_at: str
    created_at: str
    start_attempts: int
    admitted_at: str | None
    submitted_at: str | None
    finished_at: str | None
    result_status: ResultStatus | None
    attempt: int = 1
    label_seen_at: str | None = None


@dataclass(frozen=True)
class PullRequestRow:
    pr_number: int
    issue_key: str
    attempt: int
    branch: str
    base_branch: str
    head_sha: str
    html_url: str
    author_login: str
    state: PrState
    review_requested_sha: str | None
    decision: PrDecision = "pending"
    decided_by: str | None = None
    decision_reason: str | None = None
    decided_review_id: int | None = None
    decided_head_sha: str | None = None
    decided_at: str | None = None
    delivered_at: str | None = None
    created_at: str = ""
    updated_at: str = ""


class Store:
    _MIGRATE_V1_TO_V2 = _MIGRATE_V1_TO_V2
    _MIGRATE_V2_TO_V3 = _MIGRATE_V2_TO_V3

    def __init__(
        self,
        path: str,
        busy_timeout_ms: int = 5000,
        *,
        durable: DurableCopy | None = None,
    ) -> None:
        self.path = path
        # Which repository the rows belong to; 0 is the polled one. See `for_repo`.
        self.repo_id = 0
        self.durable: DurableCopy | None = None
        # Finished checks whose story this machine already looked for.
        self.stories_fetched: set[str] = set()
        self._commit_lock = threading.Lock()
        self.busy_timeout_ms = busy_timeout_ms
        self._receipt_locks: WeakValueDictionary[str, asyncio.Lock] = (
            WeakValueDictionary()
        )
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as connection:
            version = self._schema_version(connection)
            if version == 1:
                self._migrate_v1_to_v2(connection)
                version = 2
            if version == 2:
                self._migrate_v2_to_v3(connection)
                version = 3
            if version == 3:
                self._migrate_v3_to_v4(connection)
                version = 4
            if version == 4:
                self._add_columns(connection, _V5_COLUMNS, 5)
                version = 5
            if version == 5:
                self._add_columns(connection, _V6_COLUMNS, 6)
            elif version is not None and version != 6:
                raise SchemaVersionError(
                    f"unsupported GitHub schema version: {[version]}"
                )
            connection.executescript(_SCHEMA)
            versions = connection.execute(
                "SELECT version FROM schema_version"
            ).fetchall()
            if not versions:
                connection.execute("INSERT INTO schema_version(version) VALUES (6)")
            elif len(versions) != 1 or versions[0]["version"] != 6:
                value = [row["version"] for row in versions]
                raise SchemaVersionError(f"unsupported GitHub schema version: {value}")

        if durable is not None:
            with self.connection() as connection:
                durable.start(connection)
            self.durable = durable

    def for_repo(self, repo_id: int) -> "Store":
        """The same database, limited to one repository's rows."""
        view = copy.copy(self)
        view.repo_id = repo_id
        return view

    async def flush(self) -> None:
        """Make sure everything written so far survives losing this machine.

        Call it before an effect that must not be repeated, and before telling a
        person that something was saved. Does nothing without a Postgres copy.
        """
        if self.durable is not None:
            await self.durable.flush()

    def close(self) -> None:
        if self.durable is not None:
            self.durable.close()

    def adopt_repo_file(self, path: Path, repo_id: int) -> None:
        """Take in a database from when every connected repo had a file of its own."""
        other = Store(str(path))
        with other.connection() as source, self.connection() as connection:
            for table in ("pull_request", "write_log", "side_effect_receipt"):
                order = " ORDER BY seq" if table == "side_effect_receipt" else ""
                for row in source.execute(f"SELECT * FROM {table}{order}"):
                    values = {**dict(row), "repo_id": repo_id}
                    values.pop("seq", None)
                    connection.execute(
                        f"INSERT OR IGNORE INTO {table} ({', '.join(values)}) "
                        f"VALUES ({', '.join('?' for _ in values)})",
                        tuple(values.values()),
                    )

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            if self.durable is not None:
                connection.executescript(_CAPTURE)
            yield connection
            if self.durable is not None and connection.in_transaction:
                changes = self._changes(connection)
                # Hand rows over in the order they were committed.
                with self._commit_lock:
                    connection.commit()
                    self.durable.enqueue(changes)
            else:
                connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1000,
            check_same_thread=True,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @staticmethod
    def _changes(connection: sqlite3.Connection) -> Changes:
        changes: Changes = {}
        noted_rows = connection.execute(
            "SELECT DISTINCT tbl, key FROM changed_row"
        ).fetchall()
        for noted in noted_rows:
            table, key = noted["tbl"], tuple(json.loads(noted["key"]))
            where = " AND ".join(f"{name} = ?" for name in TABLES[table])
            row = connection.execute(
                f"SELECT * FROM {table} WHERE {where}", key
            ).fetchone()
            changes[(table, key)] = None if row is None else dict(row)
        return changes

    def get_meta(self, key: str) -> str | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT value FROM meta WHERE repo_id = ? AND key = ?",
                (self.repo_id, key),
            ).fetchone()
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO meta (repo_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(repo_id, key) DO UPDATE SET value = excluded.value",
                (self.repo_id, key, value),
            )

    def upsert_issue(self, issue: IssueRow) -> None:
        columns = (
            "repo_id, issue_key, number, state, reason, deferred_reason, fingerprint, "
            "github_updated_at, created_at, start_attempts, admitted_at, "
            "submitted_at, finished_at, result_status, attempt, label_seen_at"
        )
        placeholders = ", ".join("?" for _ in range(16))
        values = (self.repo_id, *issue.__dict__.values())
        with self.connection() as connection:
            connection.execute(
                f"INSERT INTO issue ({columns}) VALUES ({placeholders}) "
                "ON CONFLICT(repo_id, issue_key) DO UPDATE SET "
                "number=excluded.number, state=excluded.state, reason=excluded.reason, "
                "deferred_reason=excluded.deferred_reason, "
                "fingerprint=excluded.fingerprint, "
                "github_updated_at=excluded.github_updated_at, "
                "created_at=excluded.created_at, "
                "start_attempts=excluded.start_attempts, "
                "admitted_at=excluded.admitted_at, "
                "submitted_at=excluded.submitted_at, "
                "finished_at=excluded.finished_at, "
                "result_status=excluded.result_status, "
                "attempt=excluded.attempt, "
                "label_seen_at=excluded.label_seen_at",
                values,
            )

    def get_issue(self, issue_key: str) -> IssueRow | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM issue WHERE repo_id = ? AND issue_key = ?",
                (self.repo_id, issue_key),
            ).fetchone()
        return None if row is None else self._issue_row(row)

    def list_issues(self, state: IssueState | None = None) -> list[IssueRow]:
        query = "SELECT * FROM issue WHERE repo_id = ?"
        values: tuple[int | str, ...] = (self.repo_id,)
        if state is not None:
            query += " AND state = ?"
            values = (self.repo_id, state)
        query += " ORDER BY created_at, issue_key"
        with self.connection() as connection:
            rows = connection.execute(query, values).fetchall()
        return [self._issue_row(row) for row in rows]

    def pending_starts(self, limit: int) -> list[IssueRow]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM issue WHERE repo_id = ? AND state = 'pending_start' "
                "ORDER BY created_at, issue_key LIMIT ?",
                (self.repo_id, limit),
            ).fetchall()
        return [self._issue_row(row) for row in rows]

    def submitted_issues(self) -> list[IssueRow]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM issue WHERE repo_id = ? AND state = 'submitted' "
                "ORDER BY created_at, issue_key",
                (self.repo_id,),
            ).fetchall()
        return [self._issue_row(row) for row in rows]

    def count_admitted_since(self, day_start: datetime) -> int:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM admission "
                "WHERE repo_id = ? AND admitted_at >= ?",
                (
                    self.repo_id,
                    self._iso(day_start),
                ),
            ).fetchone()
        return int(row["count"])

    def record_admission(
        self, issue_key: str, attempt: int, admitted_at: datetime | str
    ) -> None:
        with self.connection() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO admission "
                "(repo_id, issue_key, attempt, admitted_at) VALUES (?, ?, ?, ?)",
                (
                    self.repo_id,
                    issue_key,
                    attempt,
                    self._iso(admitted_at)
                    if isinstance(admitted_at, datetime)
                    else admitted_at,
                ),
            )

    def record_comment(
        self,
        issue_key: str,
        attempt: int,
        kind: CommentKind,
        fingerprint: str,
        github_comment_id: int,
        posted_at: datetime | str,
    ) -> None:
        with self.connection() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO comment "
                "(repo_id, issue_key, attempt, kind, fingerprint, github_comment_id, "
                "posted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    self.repo_id,
                    issue_key,
                    attempt,
                    kind,
                    fingerprint,
                    github_comment_id,
                    self._iso(posted_at)
                    if isinstance(posted_at, datetime)
                    else posted_at,
                ),
            )

    def comment_exists(
        self, issue_key: str, attempt: int, kind: CommentKind, fingerprint: str
    ) -> bool:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM comment WHERE repo_id = ? AND issue_key = ? AND attempt = ? "
                "AND kind = ? AND fingerprint = ?",
                (self.repo_id, issue_key, attempt, kind, fingerprint),
            ).fetchone()
        return row is not None

    def acquire_lease(self, holder: str, now: datetime, ttl_s: int) -> bool:
        if ttl_s <= 0:
            raise ValueError("lease TTL must be positive")
        now_text = self._iso(now)
        expires_at = self._iso(now + timedelta(seconds=ttl_s))
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT holder, expires_at FROM lease WHERE name = 'poller'"
            ).fetchone()
            if (
                row is not None
                and row["expires_at"] > now_text
                and row["holder"] != holder
            ):
                return False
            connection.execute(
                "INSERT INTO lease (name, holder, expires_at) VALUES ('poller', ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET holder=excluded.holder, "
                "expires_at=excluded.expires_at",
                (holder, expires_at),
            )
        return True

    def release_lease(self, holder: str) -> None:
        with self.connection() as connection:
            connection.execute(
                "DELETE FROM lease WHERE name = 'poller' AND holder = ?", (holder,)
            )

    def upsert_pull_request(self, pr: PullRequestRow) -> None:
        fields = tuple(PullRequestRow.__dataclass_fields__)
        columns = ", ".join(fields)
        placeholders = ", ".join("?" for _ in range(len(fields) + 1))
        updates = ", ".join(
            f"{name}=excluded.{name}" for name in fields if name != "pr_number"
        )
        values = (self.repo_id, *(getattr(pr, name) for name in fields))
        with self.connection() as connection:
            connection.execute(
                f"INSERT INTO pull_request (repo_id, {columns}) VALUES ({placeholders}) "
                f"ON CONFLICT(repo_id, pr_number) DO UPDATE SET {updates}",
                values,
            )

    def get_pull_request(self, pr_number: int) -> PullRequestRow | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM pull_request WHERE repo_id = ? AND pr_number = ?",
                (self.repo_id, pr_number),
            ).fetchone()
        return None if row is None else self._pr_row(row)

    def list_open_pull_requests(self) -> list[PullRequestRow]:
        with self.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM pull_request WHERE repo_id = ? AND (delivered_at IS NULL "
                "OR (state = 'open' AND decision = 'pending')) ORDER BY pr_number",
                (self.repo_id,),
            ).fetchall()
        return [self._pr_row(row) for row in rows]

    def get_pull_request_for_issue(
        self, issue_key: str, attempt: int
    ) -> PullRequestRow | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT * FROM pull_request WHERE repo_id = ? AND issue_key = ? AND attempt = ? "
                "ORDER BY pr_number DESC LIMIT 1",
                (self.repo_id, issue_key, attempt),
            ).fetchone()
        return None if row is None else self._pr_row(row)

    def receipt_lock(self, key: str) -> asyncio.Lock:
        lock = self._receipt_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._receipt_locks[key] = lock
        return lock

    def get_side_effect_receipt(self, key: str) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute(
                "SELECT * FROM side_effect_receipt "
                "WHERE repo_id = ? AND idempotency_key = ? "
                "ORDER BY (outcome = 'ok') DESC, (outcome = 'pending') DESC, seq DESC LIMIT 1",
                (self.repo_id, key),
            ).fetchone()

    def record_side_effect_receipt(
        self,
        key: str,
        *,
        action: str,
        target: str,
        request_sha256: str,
        outcome: str,
        response_json: str,
        decided_at: datetime,
    ) -> None:
        with self.connection() as connection:
            connection.execute(
                "INSERT INTO side_effect_receipt "
                "(repo_id, idempotency_key, action, target, request_sha256, outcome, "
                "response_json, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self.repo_id,
                    key,
                    action,
                    target,
                    request_sha256,
                    outcome,
                    response_json,
                    self._iso(decided_at),
                ),
            )

    def get_write_log(
        self, idempotency_key: str, *, endpoint: str, request_sha256: str
    ) -> str | None:
        with self.connection() as connection:
            row = connection.execute(
                "SELECT endpoint, request_sha256, response_json FROM write_log "
                "WHERE repo_id = ? AND idempotency_key = ?",
                (self.repo_id, idempotency_key),
            ).fetchone()
        if row is None:
            return None
        if row["endpoint"] != endpoint or row["request_sha256"] != request_sha256:
            raise WriteConflictError(
                "idempotency_key was already used with a different request"
            )
        return str(row["response_json"])

    def record_write_log(
        self,
        idempotency_key: str,
        *,
        endpoint: str,
        request_sha256: str,
        response_json: str,
        created_at: datetime | str,
    ) -> None:
        stamp = (
            self._iso(created_at) if isinstance(created_at, datetime) else created_at
        )
        with self.connection() as connection:
            existing = connection.execute(
                "SELECT endpoint, request_sha256 FROM write_log "
                "WHERE repo_id = ? AND idempotency_key = ?",
                (self.repo_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                if (
                    existing["endpoint"] != endpoint
                    or existing["request_sha256"] != request_sha256
                ):
                    raise WriteConflictError(
                        "idempotency_key was already used with a different request"
                    )
                return
            connection.execute(
                "INSERT INTO write_log "
                "(repo_id, idempotency_key, endpoint, request_sha256, response_json, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    self.repo_id,
                    idempotency_key,
                    endpoint,
                    request_sha256,
                    response_json,
                    stamp,
                ),
            )

    def _migrate_v1_to_v2(self, connection: sqlite3.Connection) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in self._MIGRATE_V1_TO_V2:
                connection.execute(statement)
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    def _migrate_v2_to_v3(self, connection: sqlite3.Connection) -> None:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in self._MIGRATE_V2_TO_V3:
                connection.execute(statement)
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise sqlite3.IntegrityError(
                    "foreign key check failed during v3 migration"
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.execute("PRAGMA foreign_keys=ON")

    def _migrate_v3_to_v4(self, connection: sqlite3.Connection) -> None:
        """Rebuild every table from schema.sql, which adds `repo_id` to the keys."""
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("BEGIN IMMEDIATE")
        try:
            names = connection.execute(
                "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'index') "
                "AND sql IS NOT NULL AND name != 'schema_version'"
            ).fetchall()
            for item in names:
                if item["type"] == "index":
                    connection.execute(f"DROP INDEX {item['name']}")
            tables = [item["name"] for item in names if item["type"] == "table"]
            for table in tables:
                connection.execute(f"ALTER TABLE {table} RENAME TO {table}_v3")
            for statement in _SCHEMA.split(";\n"):
                connection.execute(statement)
            for table in tables:
                columns = ", ".join(
                    row["name"]
                    for row in connection.execute(f"PRAGMA table_info({table}_v3)")
                )
                connection.execute(
                    f"INSERT INTO {table} ({columns}) SELECT {columns} FROM {table}_v3"
                )
            for table in tables:
                connection.execute(f"DROP TABLE {table}_v3")
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise sqlite3.IntegrityError(
                    "foreign key check failed during v4 migration"
                )
            connection.execute("UPDATE schema_version SET version = 4")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.execute("PRAGMA foreign_keys=ON")

    @staticmethod
    def _add_columns(connection: sqlite3.Connection, added: dict[str, tuple[str, ...]], version: int) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for table, columns in added.items():
                here = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
                for column in columns:
                    if here and column.split()[0] not in here:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
            connection.execute("UPDATE schema_version SET version = ?", (version,))
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    @staticmethod
    def _schema_version(connection: sqlite3.Connection) -> int | None:
        row = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'schema_version'"
        ).fetchone()
        if row is None:
            return None
        versions = connection.execute("SELECT version FROM schema_version").fetchall()
        if not versions:
            return None
        if len(versions) != 1:
            value = [item["version"] for item in versions]
            raise SchemaVersionError(f"unsupported GitHub schema version: {value}")
        return int(versions[0]["version"])

    @staticmethod
    def _issue_row(row: sqlite3.Row) -> IssueRow:
        return IssueRow(**{key: row[key] for key in IssueRow.__dataclass_fields__})

    @staticmethod
    def _pr_row(row: sqlite3.Row) -> PullRequestRow:
        return PullRequestRow(
            **{key: row[key] for key in PullRequestRow.__dataclass_fields__}
        )

    @staticmethod
    def _iso(value: datetime) -> str:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")
        return value.astimezone(UTC).isoformat()
