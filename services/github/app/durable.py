"""Keep a copy of the github service's database in Postgres.

The SQLite file is the working copy: every read, and so every quiet poll cycle, is
served from it. Postgres holds the copy that survives a deploy. It is touched only
when a row really changed, never on a timer, so a database that sleeps when idle
stays asleep.

- `start` claims the database, then loads it into the SQLite file.
- `enqueue` hands over changed rows. A thread saves them, close ones together.
- `flush` waits until everything handed over so far is saved. Call it before an
  effect that must not be repeated after a crash.

Only one process may write. Each start raises `writer.epoch`, and every save checks
that it still holds the latest one, so during a deploy the old process cannot
overwrite the new one's rows.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

logger = logging.getLogger(__name__)

Row = dict[str, Any]
# (table, primary key values) -> the whole row, or None when it was deleted.
Changes = dict[tuple[str, tuple[Any, ...]], Row | None]

# Every table that is saved row by row and loaded at start, with its primary key.
# `lease` is missing on purpose: it only orders cycles inside one process. So is
# `app_check_event`, which holds pictures: see `save_story`.
TABLES: dict[str, tuple[str, ...]] = {
    "meta": ("repo_id", "key"),
    "issue": ("repo_id", "issue_key"),
    "admission": ("repo_id", "issue_key", "attempt"),
    "comment": ("repo_id", "issue_key", "attempt", "kind", "fingerprint"),
    "pull_request": ("repo_id", "pr_number"),
    "write_log": ("repo_id", "idempotency_key"),
    "side_effect_receipt": ("seq",),
    "user_repo_connections": ("clerk_user_id",),
    "app_checks": ("run_id",),
    "app_check_run": ("run_id",),
    "app_journey": ("repo_id", "journey_id"),
    "app_journey_result": ("repo_id", "commit_sha", "journey_id"),
}
MIGRATIONS = Path(__file__).with_name("migrations")
_MIGRATION_LOCK = 7_301_226  # any fixed number; it names this service's lock
BATCH_WINDOW_S = 0.05
MAX_RETRY_S = 60.0


class DurableError(RuntimeError):
    """A change could not be saved, so its effect must not go ahead."""


class StaleWriter(DurableError):
    """A newer process has taken over the database."""


class DurableCopy:
    def __init__(
        self,
        url: str,
        *,
        connect: Callable[..., psycopg.Connection[Any]] = psycopg.connect,
        retry_s: float = 1.0,
    ) -> None:
        self._url = url
        self._connect = connect
        self._retry_s = retry_s
        self._epoch = 0
        self._changed = threading.Condition()
        self._pending: Changes = {}
        self._waiters: list[Future[None]] = []
        self._retry_now = False
        self._closing = False
        self._stale = False
        self._sending = False
        self._thread: threading.Thread | None = None
        # How many times Postgres was contacted. Tests hold this at zero when quiet.
        self.connections = 0

    # -- start -----------------------------------------------------------------

    def start(self, local: sqlite3.Connection) -> None:
        """Take over the database and make the local file match it."""
        try:
            self._take_over(local)
        except (psycopg.Error, OSError) as error:
            # psycopg can quote the address, password included, in its message.
            raise DurableError(
                f"the github database could not be opened ({type(error).__name__})"
            ) from None
        self._thread = threading.Thread(
            target=self._run, name="github-durable", daemon=True
        )
        self._thread.start()
        logger.info("durable_started epoch=%s", self._epoch)

    def _take_over(self, local: sqlite3.Connection) -> None:
        with self._open() as connection:
            self._migrate(connection)
            with connection.transaction():
                # The row lock waits for a save by the previous process to finish, so
                # the rows read below include it and nothing can follow it.
                row = connection.execute(
                    "UPDATE github.writer SET epoch = epoch + 1 RETURNING epoch"
                ).fetchone()
                self._epoch = int(row["epoch"])
                if self._epoch == 1:
                    # First use: what this host already recorded becomes the copy.
                    self._write(connection, _all_rows(local))
                else:
                    self._load(connection, local)

    def _open(self) -> psycopg.Connection[Any]:
        self.connections += 1
        # No server-side prepared statements: Neon's pooled address doesn't keep them.
        return self._connect(
            self._url,
            autocommit=True,
            row_factory=dict_row,
            connect_timeout=15,
            prepare_threshold=None,
        )

    @staticmethod
    def _migrate(connection: psycopg.Connection[Any]) -> None:
        with connection.transaction():
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
            connection.execute("CREATE SCHEMA IF NOT EXISTS github")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS github.migrations (name TEXT PRIMARY KEY)"
            )
            done = {
                row["name"]
                for row in connection.execute("SELECT name FROM github.migrations")
            }
            for path in sorted(MIGRATIONS.glob("*.sql")):
                if path.name not in done:
                    connection.execute(path.read_text())
                    connection.execute(
                        "INSERT INTO github.migrations (name) VALUES (%s)", (path.name,)
                    )

    @staticmethod
    def _load(connection: psycopg.Connection[Any], local: sqlite3.Connection) -> None:
        local.execute("PRAGMA foreign_keys=OFF")
        local.execute("BEGIN IMMEDIATE")
        try:
            for table in TABLES:
                local.execute(f"DELETE FROM {table}")
                rows = connection.execute(
                    sql.SQL("SELECT * FROM {}").format(sql.Identifier("github", table))
                ).fetchall()
                if rows:
                    names = list(rows[0])
                    local.executemany(
                        f"INSERT INTO {table} ({', '.join(names)}) "
                        f"VALUES ({', '.join('?' for _ in names)})",
                        [tuple(row[name] for name in names) for row in rows],
                    )
            local.commit()
        except Exception:
            local.rollback()
            raise
        finally:
            local.execute("PRAGMA foreign_keys=ON")

    # -- changes ---------------------------------------------------------------

    def enqueue(self, changes: Changes) -> None:
        with self._changed:
            if not changes or self._stale:
                return
            self._pending.update(changes)
            self._changed.notify_all()

    async def flush(self) -> None:
        """Wait until every change so far is saved; raise when it can't be."""
        with self._changed:
            if self._stale:
                raise StaleWriter("another process has taken over the github database")
            if not self._pending and not self._sending:
                return
            if self._closing:
                raise DurableError("the github service is stopping")
            waiter: Future[None] = Future()
            self._waiters.append(waiter)
            self._retry_now = True
            self._changed.notify_all()
        await asyncio.wrap_future(waiter)

    def close(self, timeout_s: float = 10.0) -> None:
        with self._changed:
            self._closing = True
            self._changed.notify_all()
        if self._thread is not None:
            self._thread.join(timeout_s)
        if self._pending and not self._stale:
            logger.error("durable_unsaved rows=%s", len(self._pending))

    # -- stories: written whole and read on demand, outside the row by row copy ---

    def save_story(self, repo_id: int, run_id: str, rows: list[Row]) -> None:
        """Replace the saved story of the repo's latest check of the same kind.

        The kind is the first letter of the run id: `r` explores, `p` repeats.
        """
        try:
            with self._open() as connection, connection.transaction():
                if not self._still_ours(connection):
                    raise StaleWriter("another process has taken over the github database")
                connection.execute(
                    "DELETE FROM github.app_check_event WHERE repo_id = %s AND left(run_id, 1) = %s",
                    (repo_id, run_id[:1]),
                )
                with connection.cursor() as cursor:
                    cursor.executemany(
                        "INSERT INTO github.app_check_event (run_id, repo_id, seq, event_json, jpeg) "
                        "VALUES (%(run_id)s, %(repo_id)s, %(seq)s, %(event_json)s, %(jpeg)s)",
                        rows,
                    )
        except (psycopg.Error, OSError) as error:
            raise DurableError(f"a story could not be saved ({type(error).__name__})") from None

    def load_story(self, run_id: str) -> list[Row]:
        try:
            with self._open() as connection:
                return connection.execute(
                    "SELECT * FROM github.app_check_event WHERE run_id = %s", (run_id,)
                ).fetchall()
        except (psycopg.Error, OSError) as error:
            raise DurableError(f"a story could not be read ({type(error).__name__})") from None

    def _still_ours(self, connection: psycopg.Connection[Any]) -> bool:
        # The lock holds off a newer process until this transaction ends.
        held = connection.execute("SELECT epoch FROM github.writer FOR SHARE").fetchone()
        return held["epoch"] == self._epoch

    # -- the saving thread -----------------------------------------------------

    def _run(self) -> None:
        delay = 0.0
        while True:
            with self._changed:
                # Without work this waits forever: no timer, no keep-alive query.
                self._changed.wait_for(lambda: self._pending or self._closing)
                if not self._pending:
                    self._finish(None)
                    return
                if delay and not self._closing:
                    self._changed.wait_for(
                        lambda: self._retry_now or self._closing, timeout=delay
                    )
                urgent = self._retry_now or self._closing
            if not urgent:
                time.sleep(BATCH_WINDOW_S)
            with self._changed:
                batch, self._pending = self._pending, {}
                waiters, self._waiters = self._waiters, []
                self._retry_now = False
                self._sending = True
            error = self._send(batch)
            with self._changed:
                self._sending = False
                if error is None:
                    delay = 0.0
                elif not self._stale:
                    # Newer versions of a row win over the ones that failed.
                    self._pending = {**batch, **self._pending}
                    delay = min(max(self._retry_s, delay * 2), MAX_RETRY_S)
                self._finish(error, waiters)
                if self._stale or (self._closing and error is not None):
                    self._finish(error)
                    if self._stale:
                        self._pending = {}
                    return

    def _finish(
        self, error: Exception | None, waiters: list[Future[None]] | None = None
    ) -> None:
        if waiters is None:
            waiters, self._waiters = self._waiters, []
        for waiter in waiters:
            if waiter.set_running_or_notify_cancel():
                if error is None:
                    waiter.set_result(None)
                else:
                    waiter.set_exception(error)

    def _send(self, batch: Changes) -> DurableError | None:
        tables = ",".join(sorted({table for table, _ in batch}))
        try:
            with self._open() as connection, connection.transaction():
                if not self._still_ours(connection):
                    self._stale = True
                    logger.error("durable_stale epoch=%s", self._epoch)
                    return StaleWriter(
                        "another process has taken over the github database"
                    )
                self._write(connection, batch)
        except (psycopg.Error, OSError) as error:
            # The message can carry the host name, so only its type is logged.
            logger.warning(
                "durable_save_failed tables=%s error_type=%s",
                tables,
                type(error).__name__,
            )
            return DurableError("the github database is unavailable")
        logger.info("durable_saved tables=%s rows=%s", tables, len(batch))
        return None

    @staticmethod
    def _write(connection: psycopg.Connection[Any], changes: Changes) -> None:
        for table, keys in TABLES.items():
            name = sql.Identifier("github", table)
            gone = [
                key for (t, key), row in changes.items() if t == table and row is None
            ]
            rows = [row for (t, _), row in changes.items() if t == table and row]
            with connection.cursor() as cursor:
                if gone:
                    cursor.executemany(
                        sql.SQL("DELETE FROM {} WHERE {}").format(
                            name,
                            sql.SQL(" AND ").join(
                                sql.SQL("{} = %s").format(sql.Identifier(key))
                                for key in keys
                            ),
                        ),
                        gone,
                    )
                if rows:
                    columns = list(rows[0])
                    cursor.executemany(
                        sql.SQL(
                            "INSERT INTO {} ({}) VALUES ({}) ON CONFLICT ({}) DO UPDATE SET {}"
                        ).format(
                            name,
                            sql.SQL(", ").join(map(sql.Identifier, columns)),
                            sql.SQL(", ").join(sql.Placeholder() for _ in columns),
                            sql.SQL(", ").join(map(sql.Identifier, keys)),
                            sql.SQL(", ").join(
                                sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(c))
                                for c in columns
                            ),
                        ),
                        [tuple(row[c] for c in columns) for row in rows],
                    )


def _all_rows(local: sqlite3.Connection) -> Changes:
    return {
        (table, tuple(row[key] for key in keys)): dict(row)
        for table, keys in TABLES.items()
        for row in _rows(local, table)
    }


def _rows(local: sqlite3.Connection, table: str) -> Iterable[sqlite3.Row]:
    return local.execute(f"SELECT * FROM {table}").fetchall()
