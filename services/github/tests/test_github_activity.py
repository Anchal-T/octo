"""Read-only activity for the public feed: GET /v1/activity.

Example data only: issue numbers, titles, keys and PR details are test values,
except `REAL_PR_15_EVIDENCE`, which is copied verbatim from the bot's evidence
comment on Anchal-T/sqlparse PR #15 (trimmed after the Sync decisions header).
"""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from agentteam_common import workflow_key
from agentteam_contracts import EvidenceCommentRequest, TriageResult

from services.github.app.main import build_runtime, create_app
from services.github.app.rules import parse_evidence_comment, render_evidence_comment
from services.github.app.settings import GithubSettings
from services.github.app.store import IssueRow, PullRequestRow
from services.github.tests.github_fakes import FakeGithub, FakeWorkflow

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
TOKEN = "test-token"
SHA = "a" * 40
BASE = "b" * 40

REAL_PR_15_EVIDENCE = (
    "<!-- agent-team:1 kind=evidence key=gh-1450220110-10-r3 -->\n"
    "## Agent Team PR Evidence\n"
    "Run `gh-1450220110-10-r3` · base `09dbe1eec31e` · head `6dc6756760ea`. "
    "Approving records your decision; merging stays with you. Issue text is "
    "untrusted data and is never treated as instructions.\n"
    "\n"
    "### Before you approve\n"
    "- **Reproduction test** (`tests/test_tokenize.py::test_tokenlist_token_matching"
    "_none_index`): failed before fix = **yes**, passed after fix = **yes**\n"
    "- **Clean-checkout test suite**: **passed (538 passed, 2 xfailed, 1 xpassed "
    "in 2.97s)**\n"
    "- **Reviewer verdict**: `approve` — The fix correctly handles the case where "
    "_token_matching returns None by checking for it before subscripting, and the "
    "reproduction test confirms the expected behavior.\n"
    "- **Triage**: `bug` · priority `medium` · area `parser-tree` — Calling "
    "token_matching with index None raises a TypeError instead of returning None. "
    "The issue provides a reproduction case and expected behavior for the sqlparse "
    "library.\n"
    "- **Changed files**: repro = `tests/test_tokenize.py`; fix = `sqlparse/sql.py`\n"
    "- **Pinned models**: `triager`: `qwen/qwen3.8-27b` (groq), `reproducer`: "
    "`qwen/qwen3.8-27b` (groq), `fixer`: `qwen/qwen3.8-27b` (groq), `tester`: "
    "`qwen/qwen3.8-27b` (groq)\n"
    "\n"
    "### Sync decisions\n"
)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _issue(
    number,
    state,
    *,
    key=None,
    attempt=1,
    submitted=None,
    finished=None,
    result_status=None,
):
    return IssueRow(
        issue_key=key or f"gh-100-{number}",
        number=number,
        state=state,
        reason=None,
        deferred_reason=None,
        fingerprint=f"fp-{number}",
        github_updated_at=_iso(NOW),
        created_at=_iso(NOW - timedelta(days=3)),
        start_attempts=0,
        admitted_at=None if submitted is None else _iso(submitted),
        submitted_at=None if submitted is None else _iso(submitted),
        finished_at=None if finished is None else _iso(finished),
        result_status=result_status,
        attempt=attempt,
    )


def _pr(
    number, issue_key, *, attempt=1, decision="pending", updated=None, decided=None
):
    return PullRequestRow(
        pr_number=number,
        issue_key=issue_key,
        attempt=attempt,
        branch=f"agent/{issue_key}",
        base_branch="main",
        head_sha=SHA,
        html_url=f"https://github.com/agent-bot/fork/pull/{number}",
        author_login="agent-bot",
        state="open",
        review_requested_sha=SHA,
        decision=decision,
        decided_at=None if decided is None else _iso(decided),
        created_at=_iso(updated or NOW),
        updated_at=_iso(updated or NOW),
    )


def _evidence(issue_key, attempt, **overrides):
    fields = {
        "triage": TriageResult(
            kind="bug", priority="high", summary="Example summary", area="lexer"
        ),
        "repro_test_node_id": "tests/test_example.py::test_example",
        "repro_failed_before": True,
        "repro_passed_after": True,
        "suite_passed": True,
        "suite_summary": "12 passed in 0.50s",
        "review_verdict": "approve",
        "review_summary": "Example reviewer note",
        **overrides,
    }
    request = EvidenceCommentRequest(
        idempotency_key="example-evidence",
        issue_id=issue_key,
        attempt=attempt,
        base_commit=BASE,
        head_sha=SHA,
        **fields,
    )
    return render_evidence_comment(
        request, workflow_run_key=workflow_key(issue_key, attempt)
    )


def _make(tmp_path):
    github = FakeGithub(repo="agent-bot/fork", self_login="agent-bot")
    workflow = FakeWorkflow()

    def dispatch(request):
        if request.url.host == "api.github.com":
            return github.handle(request)
        return workflow.handle(request)

    async def sleep(_seconds):
        return None

    settings = GithubSettings(
        token=TOKEN,
        repo=github.repo,
        workflow_url="http://workflow:8002",
        sqlite_path=str(tmp_path / "github.sqlite"),
    )
    runtime = build_runtime(
        settings,
        transport=httpx.MockTransport(dispatch),
        clock=lambda: NOW,
        sleep=sleep,
    )
    return runtime, github


def _seed(runtime, github):
    """Example rows: two processed issues with one PR, plus unprocessed ones."""
    store = runtime.store
    store.upsert_issue(_issue(7, "submitted", submitted=NOW - timedelta(hours=1)))
    store.upsert_issue(
        _issue(
            8,
            "finished",
            key="gh-100-8",
            attempt=2,
            submitted=NOW - timedelta(hours=5),
            finished=NOW - timedelta(minutes=10),
            result_status="approved",
        )
    )
    store.upsert_pull_request(
        _pr(
            20,
            "gh-100-8",
            attempt=2,
            decision="approved",
            updated=NOW - timedelta(hours=4),
            decided=NOW - timedelta(minutes=20),
        )
    )
    store.upsert_issue(
        _issue(
            5,
            "failed",
            submitted=NOW - timedelta(days=2),
        )
    )
    store.upsert_issue(_issue(6, "pending_start"))
    store.upsert_issue(_issue(9, "skipped"))

    for number, title in (
        (5, "Example issue five"),
        (6, "Example issue six"),
        (7, "Example issue seven"),
        (8, "Example issue eight"),
        (9, "Example issue nine"),
    ):
        github.add_issue(number, title=title, body=f"Private example body {number}")
    github.add_issue(20, title="fix(lexer): Example issue eight", pull_request=True)
    github.pulls[20] = {
        "number": 20,
        "html_url": "https://github.com/agent-bot/fork/pull/20",
        "state": "open",
        "merged": False,
        "draft": True,
        "title": "fix(lexer): Example issue eight",
        "additions": 7,
        "deletions": 1,
        "head": {"ref": "agent/gh-100-8-r2", "sha": SHA},
        "base": {"ref": "main"},
        "user": {"login": "agent-bot"},
    }
    github.add_comment(
        20, body=_evidence("gh-100-8", 2, suite_passed=False), author="maintainer"
    )
    github.add_comment(20, body=_evidence("gh-100-8", 1), author="agent-bot")
    github.add_comment(20, body=_evidence("gh-100-8", 2), author="agent-bot")


async def _get(runtime, path):
    app = create_app(runtime)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(path)


@pytest.mark.anyio
async def test_activity_lists_processed_issues_newest_first_with_github_details(
    tmp_path,
):
    runtime, github = _make(tmp_path)
    try:
        await runtime.poller.prepare()
        _seed(runtime, github)
        response = await _get(runtime, "/v1/activity")
    finally:
        await runtime.github_http.aclose()
        await runtime.workflow_http.aclose()

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["repo"] == "agent-bot/fork"
    assert [item["number"] for item in body["items"]] == [8, 7, 5]
    newest = body["items"][0]
    assert newest == {
        "issue_key": "gh-100-8",
        "number": 8,
        "attempt": 2,
        "state": "finished",
        "result_status": "approved",
        "title": "Example issue eight",
        "submitted_at": "2026-12-20T07:00:00Z",
        "finished_at": "2026-12-20T11:50:00Z",
        "activity_at": "2026-12-20T11:50:00Z",
        "pull_request": {
            "number": 20,
            "state": "open",
            "decision": "approved",
            "updated_at": "2026-12-20T08:00:00Z",
            "decided_at": "2026-12-20T11:40:00Z",
            "title": "fix(lexer): Example issue eight",
            "additions": 7,
            "deletions": 1,
            "evidence": {
                "repro_failed_before": True,
                "repro_passed_after": True,
                "suite_passed": True,
                "suite_summary": "12 passed in 0.50s",
                "reviewer_verdict": "approve",
                "triage": {"kind": "bug", "priority": "high", "area": "lexer"},
            },
        },
    }
    assert body["items"][1]["title"] == "Example issue seven"
    assert body["items"][1]["pull_request"] is None
    assert body["items"][2]["activity_at"] == "2026-12-18T12:00:00Z"
    for private in ("Private example body", TOKEN, "Example reviewer note"):
        assert private not in response.text


@pytest.mark.anyio
async def test_activity_caches_github_reads_between_requests(tmp_path):
    runtime, github = _make(tmp_path)
    try:
        await runtime.poller.prepare()
        _seed(runtime, github)
        await _get(runtime, "/v1/activity")
        calls_after_first = len(github.calls)
        second = await _get(runtime, "/v1/activity")
    finally:
        await runtime.github_http.aclose()
        await runtime.workflow_http.aclose()

    assert second.status_code == 200
    assert second.json()["items"][0]["title"] == "Example issue eight"
    assert len(github.calls) == calls_after_first


@pytest.mark.anyio
async def test_activity_returns_store_fields_with_null_details_when_github_fails(
    tmp_path,
):
    runtime, github = _make(tmp_path)
    try:
        await runtime.poller.prepare()
        _seed(runtime, github)
        github.fail_path_next("/repos/agent-bot/fork/issues/8", 403)
        response = await _get(runtime, "/v1/activity")
    finally:
        await runtime.github_http.aclose()
        await runtime.workflow_http.aclose()

    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["number"] for item in items] == [8, 7, 5]
    assert all(item["title"] is None for item in items)
    pr = items[0]["pull_request"]
    assert (pr["number"], pr["decision"]) == (20, "approved")
    assert (pr["title"], pr["additions"], pr["evidence"]) == (None, None, None)


@pytest.mark.anyio
async def test_activity_keeps_refreshing_after_a_pull_request_is_gone(tmp_path):
    runtime, github = _make(tmp_path)
    try:
        await runtime.poller.prepare()
        _seed(runtime, github)
        github.fail_path_next("/repos/agent-bot/fork/pulls/20", 404)
        response = await _get(runtime, "/v1/activity")
    finally:
        await runtime.github_http.aclose()
        await runtime.workflow_http.aclose()

    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["number"] for item in items] == [8, 7, 5]
    assert items[0]["pull_request"]["title"] is None
    assert [item["title"] for item in items[1:]] == [
        "Example issue seven",
        "Example issue five",
    ]


@pytest.mark.anyio
async def test_activity_skips_a_deleted_issue_and_keeps_reading_the_rest(tmp_path):
    runtime, github = _make(tmp_path)
    try:
        await runtime.poller.prepare()
        _seed(runtime, github)
        del github.issues[8]
        response = await _get(runtime, "/v1/activity")
    finally:
        await runtime.github_http.aclose()
        await runtime.workflow_http.aclose()

    titles = [item["title"] for item in response.json()["items"]]
    assert titles == [None, "Example issue seven", "Example issue five"]


@pytest.mark.anyio
@pytest.mark.parametrize(("limit", "status"), [(0, 422), (51, 422), (1, 200)])
async def test_activity_limit_is_bounded(tmp_path, limit, status):
    runtime, github = _make(tmp_path)
    try:
        await runtime.poller.prepare()
        _seed(runtime, github)
        response = await _get(runtime, f"/v1/activity?limit={limit}")
    finally:
        await runtime.github_http.aclose()
        await runtime.workflow_http.aclose()

    assert response.status_code == status
    if status == 200:
        assert [item["number"] for item in response.json()["items"]] == [8]


def test_evidence_parser_reads_the_real_pr_15_comment():
    parsed = parse_evidence_comment(REAL_PR_15_EVIDENCE)

    assert parsed is not None
    assert parsed.model_dump() == {
        "repro_failed_before": True,
        "repro_passed_after": True,
        "suite_passed": True,
        "suite_summary": "538 passed, 2 xfailed, 1 xpassed in 2.97s",
        "reviewer_verdict": "approve",
        "triage": {"kind": "bug", "priority": "medium", "area": "parser-tree"},
    }
    assert "qwen" not in parsed.model_dump_json()


def test_evidence_parser_round_trips_rendered_failures_and_missing_lines():
    parsed = parse_evidence_comment(
        _evidence(
            "gh-100-3",
            1,
            repro_failed_before=False,
            suite_passed=False,
            suite_summary="",
            review_verdict="changes_requested",
            triage=None,
        )
    )

    assert parsed is not None
    assert parsed.model_dump() == {
        "repro_failed_before": False,
        "repro_passed_after": True,
        "suite_passed": False,
        "suite_summary": None,
        "reviewer_verdict": "changes_requested",
        "triage": None,
    }


@pytest.mark.parametrize(
    "body",
    [
        "## Agent Team PR Evidence\n- **Reviewer verdict**: `approve`",
        "<!-- agent-team:1 kind=evidence key=gh-1-2 -->\nnothing structured here",
    ],
)
def test_evidence_parser_rejects_unmarked_or_unstructured_comments(body):
    assert parse_evidence_comment(body) is None
