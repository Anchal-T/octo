import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from services.github.app.connections import (
    RepoConnection,
    RepoConnectionError,
    connect_repo,
    disconnect_repo,
    get_connection,
)
from services.github.app.settings import FORBIDDEN_UPSTREAM_REPOS
from services.github.app.store import Store

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)


def test_connect_then_get_returns_the_record(tmp_path):
    store = Store(str(tmp_path / "github.sqlite"))

    record = connect_repo(store, "user_1", 9001, 12345, "Anchal-T/sqlparse", NOW)

    assert record == RepoConnection(
        clerk_user_id="user_1",
        installation_id=9001,
        repo_id=12345,
        repo_full_name="Anchal-T/sqlparse",
        created_at=NOW.isoformat(),
    )
    assert get_connection(store, "user_1") == record


def test_reconnecting_replaces_the_single_row(tmp_path):
    store = Store(str(tmp_path / "github.sqlite"))
    connect_repo(store, "user_1", 9001, 12345, "Anchal-T/sqlparse", NOW)
    later = NOW + timedelta(minutes=5)

    record = connect_repo(store, "user_1", 9002, 67890, "Anchal-T/octo", later)

    assert record.installation_id == 9002
    assert record.repo_id == 67890
    assert record.repo_full_name == "Anchal-T/octo"
    assert record.created_at == later.isoformat()
    assert get_connection(store, "user_1") == record
    with store.connection() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM user_repo_connections"
        ).fetchone()[0]
    assert count == 1


def test_disconnect_removes_the_record_and_reports_whether_one_existed(tmp_path):
    store = Store(str(tmp_path / "github.sqlite"))
    connect_repo(store, "user_1", 9001, 12345, "Anchal-T/sqlparse", NOW)

    assert disconnect_repo(store, "user_1") is True
    assert get_connection(store, "user_1") is None
    assert disconnect_repo(store, "user_1") is False


@pytest.mark.parametrize(
    ("clerk_user_id", "installation_id", "repo_id", "repo_full_name", "now"),
    [
        ("", 9001, 12345, "Anchal-T/sqlparse", NOW),
        ("   ", 9001, 12345, "Anchal-T/sqlparse", NOW),
        (None, 9001, 12345, "Anchal-T/sqlparse", NOW),
        ("user_1", 0, 12345, "Anchal-T/sqlparse", NOW),
        ("user_1", -1, 12345, "Anchal-T/sqlparse", NOW),
        ("user_1", True, 12345, "Anchal-T/sqlparse", NOW),
        ("user_1", "9001", 12345, "Anchal-T/sqlparse", NOW),
        ("user_1", 9001, 0, "Anchal-T/sqlparse", NOW),
        ("user_1", 9001, -5, "Anchal-T/sqlparse", NOW),
        ("user_1", 9001, False, "Anchal-T/sqlparse", NOW),
        ("user_1", 9001, "12345", "Anchal-T/sqlparse", NOW),
        ("user_1", 9001, 12345, "sqlparse", NOW),
        ("user_1", 9001, 12345, "Anchal-T/sqlparse/extra", NOW),
        ("user_1", 9001, 12345, "Anchal-T/sql parse", NOW),
        ("user_1", 9001, 12345, "/sqlparse", NOW),
        ("user_1", 9001, 12345, "", NOW),
        ("user_1", 9001, 12345, None, NOW),
        ("user_1", 9001, 12345, "Anchal-T/sqlparse", datetime(2026, 12, 24, 12)),
        ("user_1", 9001, 12345, "Anchal-T/sqlparse", "not-a-timestamp"),
    ],
)
def test_connect_rejects_invalid_inputs(
    tmp_path, clerk_user_id, installation_id, repo_id, repo_full_name, now
):
    store = Store(str(tmp_path / "github.sqlite"))

    with pytest.raises(RepoConnectionError):
        connect_repo(
            store,
            clerk_user_id,
            installation_id,
            repo_id,
            repo_full_name,
            now,
        )
    assert get_connection(store, "user_1") is None
    with store.connection() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM user_repo_connections"
        ).fetchone()[0]
    assert count == 0


@pytest.mark.parametrize("repo_full_name", sorted(FORBIDDEN_UPSTREAM_REPOS))
def test_connect_rejects_forbidden_upstream_repos(tmp_path, repo_full_name):
    store = Store(str(tmp_path / "github.sqlite"))

    with pytest.raises(RepoConnectionError, match="someone else's project"):
        connect_repo(store, "user_1", 9001, 12345, repo_full_name, NOW)
    with pytest.raises(RepoConnectionError, match="someone else's project"):
        connect_repo(
            store,
            "user_1",
            9001,
            12345,
            repo_full_name.upper(),
            NOW,
        )
    assert get_connection(store, "user_1") is None


def test_store_adds_the_connection_table_to_an_existing_v3_database(tmp_path):
    path = str(tmp_path / "github.sqlite")
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE schema_version (version INTEGER NOT NULL)")
        connection.execute(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO schema_version(version) VALUES (3)")

    with sqlite3.connect(path) as connection:
        before = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'user_repo_connections'"
        ).fetchone()
    assert before is None

    store = Store(path)
    connect_repo(store, "user_1", 9001, 12345, "Anchal-T/sqlparse", NOW)

    with store.connection() as connection:
        columns = [
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(user_repo_connections)"
            ).fetchall()
        ]
        version = connection.execute("SELECT version FROM schema_version").fetchone()[0]
    assert columns == [
        "clerk_user_id",
        "installation_id",
        "repo_id",
        "repo_full_name",
        "created_at",
    ]
    assert version == 5
    assert get_connection(store, "user_1") is not None


def test_store_keeps_connections_across_reopen(tmp_path):
    path = str(tmp_path / "github.sqlite")
    created = connect_repo(Store(path), "user_1", 9001, 12345, "Anchal-T/sqlparse", NOW)

    assert get_connection(Store(path), "user_1") == created
