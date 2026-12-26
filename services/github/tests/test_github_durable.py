"""The Postgres copy, against a real Postgres."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import psycopg
import pytest
from agentteam_contracts import AppCheckActivityUpload
from psycopg.rows import dict_row

from services.github.app.check_story import (
    add_events,
    fetch_story,
    read_events,
    read_picture,
    save_story,
)
from services.github.app.connections import (
    connect_repo,
    disconnect_repo,
    get_connection,
)
from services.github.app.durable import TABLES, DurableCopy, DurableError, StaleWriter
from services.github.app.receipts import GithubReceipts
from services.github.app.settings import GithubSettings, SettingsError
from services.github.app.store import PullRequestRow, Store
from services.github.tests.github_fakes import FakeGithub, FakeWorkflow
from services.github.tests.test_github_connections_api import (
    CODE,
    FakeGithubConnections,
    _fixed_verifier,
    make_runtime,
    serving,
)
from services.github.tests.test_github_poller import (
    ISSUE_KEY,
    NOW,
    make_poller,
    make_row,
)

pgserver = pytest.importorskip("pixeltable_pgserver")


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    running = pgserver.get_server(tmp_path_factory.mktemp("pg"))
    yield running.get_uri()
    running.cleanup()


@pytest.fixture
def url(server):
    with psycopg.connect(server, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS github CASCADE")
    return server


@pytest.fixture
def opened(url, tmp_path):
    """Open stores as if each were a new machine with an empty disk."""
    stores = []

    def make(name="a", **options):
        copy = DurableCopy(url, retry_s=0.05, **options)
        store = Store(str(tmp_path / f"{name}.sqlite"), durable=copy)
        stores.append(store)
        return store, copy

    make.folder = tmp_path / "world"
    yield make
    for store in stores:
        store.close()


def saved(url, table):
    with psycopg.connect(url, row_factory=dict_row) as connection:
        return connection.execute(f"SELECT * FROM github.{table}").fetchall()


def pull_request(number=5, **fields):
    return PullRequestRow(
        pr_number=number,
        issue_key="gh-1-2",
        attempt=1,
        branch="agent/x",
        base_branch="main",
        head_sha="a" * 40,
        html_url="https://example.test/pull/5",
        author_login="octo[bot]",
        state="open",
        review_requested_sha=None,
        created_at="2026-11-06T12:00:00+00:00",
        updated_at="2026-11-06T12:00:00+00:00",
        **fields,
    )


def fill(store):
    """One row or more in every saved table."""
    store.set_meta("watermark", "2026-11-06T12:00:00+00:00")
    row = make_row()
    store.upsert_issue(row)
    store.record_admission(row.issue_key, 1, NOW)
    store.record_comment(row.issue_key, 1, "ack", row.fingerprint, 9_000_000_000, NOW)
    view = store.for_repo(4_000_000_001)
    view.upsert_pull_request(pull_request())
    view.record_write_log(
        "k", endpoint="e", request_sha256="h", response_json="{}", created_at=NOW
    )
    view.record_side_effect_receipt(
        "k",
        action="a",
        target="t",
        request_sha256="h",
        outcome="ok",
        response_json="1",
        decided_at=NOW,
    )
    connect_repo(store, "user_1", 9001, 12345, "Anchal-T/sqlparse", NOW)
    with store.connection() as connection:
        connection.execute(
            "INSERT INTO app_checks (run_id, repo_id, day, number) VALUES ('r1', 12345, '20261106', 1)"
        )
        connection.execute(
            "INSERT INTO app_check_run (run_id, stage, github_run, result_json, updated_at) "
            "VALUES ('r1', 'done', '555', '{}', ?)",
            (NOW.isoformat(),),
        )
        connection.execute("INSERT INTO app_journey VALUES (4000000001, 'j1', 1, 0, '{}', NULL)")
        connection.execute(
            "INSERT INTO app_journey_result VALUES (4000000001, 'a', 'j1', '{}', ?, 'Example', '555')",
            (NOW.isoformat(),),
        )


def contents(store):
    with store.connection() as connection:
        return {
            table: [tuple(row) for row in connection.execute(f"SELECT * FROM {table}")]
            for table in TABLES
        }


def test_the_copy_has_the_columns_and_keys_of_the_working_file(url, opened):
    store, _ = opened()
    with psycopg.connect(url) as pg, store.connection() as local:
        for table, keys in TABLES.items():
            info = local.execute(f"PRAGMA table_info({table})").fetchall()
            columns = [
                row[0]
                for row in pg.execute(
                    "SELECT column_name FROM information_schema.columns WHERE "
                    "table_schema = 'github' AND table_name = %s "
                    "ORDER BY ordinal_position",
                    (table,),
                )
            ]
            assert columns == [row["name"] for row in info]
            in_key = sorted((row["pk"], row["name"]) for row in info if row["pk"])
            assert tuple(name for _, name in in_key) == keys
        everything = {
            row["name"]
            for row in local.execute(
                "SELECT name FROM main.sqlite_master WHERE type = 'table'"
            )
        }
    assert everything == {*TABLES, "lease", "schema_version", "app_check_event"}


@pytest.mark.anyio
async def test_a_new_machine_gets_every_row_back(opened):
    first, _ = opened("a")
    fill(first)
    before = contents(first)
    assert all(before.values())
    await first.flush()

    second, _ = opened("b")

    assert contents(second) == before


@pytest.mark.anyio
async def test_changes_and_deletes_reach_the_copy(opened):
    first, _ = opened("a")
    fill(first)
    await first.flush()
    first.upsert_issue(replace(make_row(), state="finished"))
    assert disconnect_repo(first, "user_1")
    await first.flush()

    second, _ = opened("b")

    assert [row.state for row in second.list_issues()] == ["finished"]
    assert get_connection(second, "user_1") is None


def test_a_host_that_already_has_records_starts_the_copy_with_them(url, tmp_path):
    path = str(tmp_path / "old.sqlite")
    fill(Store(path))

    store = Store(path, durable=DurableCopy(url))
    store.close()

    assert all(saved(url, table) for table in TABLES)


@pytest.mark.anyio
async def test_a_hundred_quiet_cycles_never_contact_postgres(opened, tmp_path):
    fake = FakeGithub(repo="agent-bot/fork")
    fake.add_issue(
        7, created_at=NOW - timedelta(days=2), updated_at=NOW - timedelta(hours=1)
    )
    workflow = FakeWorkflow()
    workflow.set_response(
        "GET",
        f"/v1/issues/{ISSUE_KEY}/run",
        202,
        {"issue_id": ISSUE_KEY, "state": "running"},
    )
    poller, *_, now, _sleeps = make_poller(tmp_path, fake, workflow)
    store, copy = opened("quiet")
    poller.store = poller.receipts.store = store
    store.upsert_issue(make_row())
    await poller.prepare()
    await poller.run_cycle()
    await store.flush()
    contacted = copy.connections

    for _ in range(100):
        now[0] += timedelta(minutes=1)
        summary = await poller.run_cycle()
        assert summary.aborted_reason is None
    await asyncio.sleep(0.2)

    assert copy.connections == contacted
    assert store.get_issue(ISSUE_KEY).state == "submitted"


@pytest.mark.anyio
async def test_writing_the_same_values_again_is_not_a_change(opened):
    store, copy = opened()
    fill(store)
    await store.flush()
    contacted = copy.connections

    store.set_meta("watermark", "2026-11-06T12:00:00+00:00")
    store.upsert_issue(make_row())
    store.for_repo(4_000_000_001).upsert_pull_request(pull_request())
    await store.flush()

    assert copy.connections == contacted


@pytest.mark.anyio
async def test_the_older_process_cannot_write_after_a_deploy(url, opened):
    old, _ = opened("old")
    old.set_meta("watermark", "1")
    await old.flush()
    new, _ = opened("new")
    new.set_meta("watermark", "2")
    await new.flush()

    old.set_meta("watermark", "stale")
    with pytest.raises(StaleWriter):
        await old.flush()
    with pytest.raises(StaleWriter):
        await old.flush()

    assert [row["value"] for row in saved(url, "meta")] == ["2"]


@pytest.mark.anyio
async def test_an_effect_waits_for_its_receipt_and_is_skipped_without_it(url, opened):
    down = False

    def connect(*args, **kwargs):
        if down:
            raise psycopg.OperationalError("down")
        return psycopg.connect(*args, **kwargs)

    store, _ = opened(connect=connect)
    seen = []

    async def effect():
        seen.append([row["outcome"] for row in saved(url, "side_effect_receipt")])
        return 1

    receipts = GithubReceipts(store, "o/n", lambda: NOW)
    assert await receipts.run("one", "post", "x", int, effect) == 1
    assert seen == [["pending"]]

    down = True
    with pytest.raises(DurableError):
        await receipts.run("two", "post", "x", int, effect)
    assert len(seen) == 1

    # Rows from the outage are saved once Postgres is back, without a new write.
    down = False
    for _ in range(100):
        if len(saved(url, "side_effect_receipt")) == 3:
            break
        await asyncio.sleep(0.05)
    assert len(saved(url, "side_effect_receipt")) == 3


@pytest.mark.anyio
async def test_connecting_a_repo_is_saved_before_it_is_confirmed(url, tmp_path):
    runtime = make_runtime(tmp_path, FakeGithubConnections(), database_url=url)
    async with serving(runtime, clerk_verifier=_fixed_verifier("user_1")) as client:
        response = await client.post(
            "/v1/connections",
            json={"code": CODE},
            headers={"Authorization": "Bearer session"},
        )
        assert response.status_code == 200
        assert [r["repo_id"] for r in saved(url, "user_repo_connections")] == [12345]

        Store(str(tmp_path / "newer.sqlite"), durable=DurableCopy(url)).close()
        refused = await client.delete(
            "/v1/connections/me", headers={"Authorization": "Bearer session"}
        )
    assert refused.status_code == 503
    assert len(saved(url, "user_repo_connections")) == 1


def tell(store, run_id, *, repo_id=2):
    add_events(store, run_id, repo_id, [
        AppCheckActivityUpload(seq=1, at=NOW, kind="step", text="opened /", picture="/9j/AAAA"),
        AppCheckActivityUpload(seq=2, at=NOW, kind="step", text="went back"),
    ])


@pytest.mark.anyio
async def test_a_story_is_saved_once_and_read_only_when_wanted(url, opened):
    first, copy = opened("a")
    contacted = copy.connections
    tell(first, "r2-1")
    await first.flush()
    assert copy.connections == contacted  # nothing yet: the check is still going
    save_story(first, "r2-1", 2)
    assert copy.connections == contacted + 1

    second, copy = opened("b")
    contacted = copy.connections
    assert read_events(second, "r2-1") == []  # a start doesn't load pictures
    for _ in range(3):
        fetch_story(second, "r2-1")
        fetch_story(second, "a-check-from-before-stories")
    assert copy.connections == contacted + 2
    assert [event.text for event in read_events(second, "r2-1")] == ["opened /", "went back"]
    assert read_picture(second, "r2-1", 1) == b"\xff\xd8\xff\x00\x00\x00"
    assert read_picture(second, "r2-1", 2) is None

    tell(second, "r2-2")
    tell(second, "r3-1", repo_id=3)
    save_story(second, "r3-1", 3)
    save_story(second, "r2-2", 2)
    assert {row["run_id"] for row in saved(url, "app_check_event")} == {"r2-2", "r3-1"}
    # The process that a deploy replaced can't put its own back.
    save_story(first, "r2-1", 2)
    assert {row["run_id"] for row in saved(url, "app_check_event")} == {"r2-2", "r3-1"}


def test_closing_saves_what_is_left(url, tmp_path):
    store = Store(str(tmp_path / "a.sqlite"), durable=DurableCopy(url))
    store.set_meta("watermark", "1")
    store.close()
    assert [row["value"] for row in saved(url, "meta")] == ["1"]


def test_the_address_never_shows_up(tmp_path):
    secret = "hunter2"
    address = f"postgresql://u:{secret}@127.0.0.1:1/db"
    assert secret not in repr(
        GithubSettings(token="t", repo="o/n", database_url=address)
    )
    with pytest.raises(DurableError) as caught:
        Store(str(tmp_path / "a.sqlite"), durable=DurableCopy(address))
    assert secret not in str(caught.value)
    with pytest.raises(SettingsError) as wrong:
        GithubSettings(
            token="t", repo="o/n", database_url=f"mysql://u:{secret}@h/db"
        ).validate_for_start()
    assert secret not in str(wrong.value)


def test_two_repos_can_have_the_same_pr_number_and_keys(tmp_path):
    store = Store(str(tmp_path / "a.sqlite"))
    one, two = store.for_repo(1), store.for_repo(2)
    one.upsert_pull_request(pull_request())
    two.upsert_pull_request(replace(pull_request(), branch="agent/y"))
    one.record_write_log(
        "k", endpoint="e", request_sha256="h", response_json="1", created_at=NOW
    )

    assert one.get_pull_request(5).branch == "agent/x"
    assert two.get_pull_request(5).branch == "agent/y"
    assert store.get_pull_request(5) is None
    assert store.list_open_pull_requests() == []
    assert two.get_write_log("k", endpoint="other", request_sha256="z") is None


def test_the_old_file_per_repo_is_taken_in_once(tmp_path):
    folder = tmp_path / "repos"
    folder.mkdir()
    Store(str(folder / "77.sqlite")).upsert_pull_request(pull_request())

    runtime = make_runtime(tmp_path, FakeGithubConnections())

    assert runtime.store.for_repo(77).get_pull_request(5).branch == "agent/x"
    assert [path.name for path in folder.glob("77*adopted")] == ["77.sqlite.adopted"]
    assert not list(folder.glob("*.sqlite"))


@pytest.mark.anyio
async def test_journeys_survive_a_new_machine_and_quiet_reads_stay_quiet(url, opened):
    from services.github.tests.test_github_app_repeats import RunnerWorld, journey, went

    world = RunnerWorld(opened.folder, database_url=url)
    store, copy = world.runtime.store, world.runtime.store.durable
    await world.explore([journey("a" * 16)])
    await world.repeat([went("a" * 16, "works")])
    await store.flush()
    contacted = copy.connections
    for _ in range(3):
        await world.map()
        await world.website("GET", "/v1/connections/me/setup")
        await world.website("GET", "/v1/connections/me/check")
    await asyncio.sleep(0.2)
    # At most one read of the explore's story, the first time its page is opened.
    assert copy.connections <= contacted + 1
    shown = await world.map()
    store.close()

    second, _ = opened("new-machine")
    from services.github.app.journeys import read_map

    assert read_map(second, 2, "example-org/shop").model_dump(mode="json") == shown
