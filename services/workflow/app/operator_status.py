import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from agentteam_common import Settings, stable_id, workflow_key
from agentteam_common.ids import issue_run_v2_prefix
from agentteam_contracts import (
    FeedTriage,
    IssueRunResultV2,
    OperatorRunStatus,
    RunProgress,
    RunSpend,
)
from agentteam_contracts.feed import RunStep
from pydantic import ValidationError

from .checkpoints import SandboxCheckpoints
from .models.ledger import COUNTED_STATES_SQL


def _sql_text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _query(client: httpx.Client, admin_url: str, sql: str) -> list[dict[str, Any]]:
    response = client.post(
        f"{admin_url}/query",
        json={"query": sql},
        headers={"Accept": "application/json"},
    )
    response.raise_for_status()
    rows = response.json()["rows"]
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Invalid Restate query result")
    return rows


def _spend(settings: Settings, issue_id: str, attempt: int) -> RunSpend | None:
    path = Path(settings.models_sqlite_path).resolve()
    if not path.is_file():
        return None
    prefix = issue_run_v2_prefix(issue_id, attempt)
    steps = ["triage:1", "repro:1"]
    for index in range(1, max(2, settings.fixer_max_attempts) + 1):
        steps.extend([f"fix:{index}", f"test:{index}"])
    run_ids = [stable_id("run", f"{prefix}:{step}") for step in steps]
    placeholders = ", ".join("?" for _ in run_ids)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(call_attempt)")
        }
        if not columns:
            return None
        accounted = (
            "COALESCE(a.tokens_accounted, a.tokens_est)"
            if "tokens_accounted" in columns
            else "a.tokens_est"
        )
        unknown = "a.send_phase = 'unknown'" if "send_phase" in columns else "0"
        charged = f"a.state IN {COUNTED_STATES_SQL}"
        row = connection.execute(
            f"""
            SELECT COUNT(*) AS attempts,
                   COUNT(CASE WHEN a.retry_ordinal > 1 THEN 1 END) AS retries,
                   COUNT(CASE WHEN {charged} THEN 1 END) AS charged_requests,
                   COALESCE(SUM(CASE WHEN {charged} THEN a.tokens_est END), 0) AS reserved_tokens,
                   COALESCE(SUM(CASE WHEN {charged} THEN {accounted} END), 0) AS accounted_tokens,
                   COALESCE(SUM(c.tokens_in), 0) AS reported_input_tokens,
                   COALESCE(SUM(c.tokens_out), 0) AS reported_output_tokens,
                   COUNT(CASE WHEN {unknown} THEN 1 END) AS unknown_attempts
            FROM call_attempt AS a
            LEFT JOIN completion AS c ON c.request_id = a.request_id AND a.state = 'completed'
            WHERE a.run_id IN ({placeholders})
            """,
            run_ids,
        ).fetchone()
    return RunSpend.model_validate(dict(row))


def _failure_record(
    client: httpx.Client, memory_url: str, invocation: dict[str, Any]
) -> str | None:
    invocation_id = invocation["id"]
    status = invocation["status"]
    record_id = stable_id(
        "ev", f"workflow-failure:{invocation_id}:{invocation['created_at']}:{status}"
    )
    try:
        response = client.get(f"{memory_url}/v1/events/{record_id}")
        response.raise_for_status()
        event = response.json()
        if (
            event["id"] == record_id
            and event["kind"] == "failure_record"
            and event["payload"]["invocation_id"] == invocation_id
        ):
            return record_id
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    return None


def _current_wait(
    client: httpx.Client, admin_url: str, invocation: dict[str, Any]
) -> dict[str, Any]:
    rows = _query(
        client,
        admin_url,
        "SELECT name, promise_name, CAST(sleep_wakeup_at AS VARCHAR) AS wakeup_at, "
        "entry_lite_json FROM sys_journal "
        f"WHERE id = {_sql_text(invocation['id'])} AND ("
        "entry_type IN ('Command: Sleep', 'Command: GetPromise') OR "
        "(completed = false AND (sleep_wakeup_at IS NOT NULL OR promise_name = 'pr_approval'))) "
        "ORDER BY index DESC",
    )
    waiting_ids = invocation.get("suspended_waiting_for_completions", [])
    for row in rows:
        promise = row.get("promise_name")
        wakeup_at = row.get("wakeup_at")
        if not promise and not wakeup_at:
            command = json.loads(row["entry_lite_json"])["Command"]
            entry = next(iter(command.values()))
            if entry.get("completion_id") not in waiting_ids:
                continue
            if "GetPromise" in command:
                promise = entry.get("key") or entry.get("name")
            elif "Sleep" in command:
                wakeup_at = datetime.fromtimestamp(entry["wake_up_time"] / 1000, UTC)
        if promise == "pr_approval":
            return {"state": "awaiting_approval"}
        if wakeup_at:
            parts = (row.get("name") or "").rsplit(":", 2)
            reason = parts[-2] if len(parts) >= 2 else None
            return {
                "state": "timed_wait",
                "wait_until": wakeup_at,
                "wait_reason": reason if reason in {"quota", "throttle"} else "timer",
            }
    return {"state": "suspended"}


def _live_status(
    client: httpx.Client,
    settings: Settings,
    admin_url: str,
    key: str,
    invocation: dict[str, Any],
) -> dict[str, Any]:
    status = invocation["status"]
    details: dict[str, Any] = {
        "invocation_id": invocation["id"],
        "restate_status": status,
    }
    if status == "paused" or (
        status == "completed" and invocation.get("completion_result") == "failure"
    ):
        return {
            **details,
            "state": "paused" if status == "paused" else "dead_letter",
            "failure_record_id": _failure_record(
                client, settings.memory_url, invocation
            ),
        }
    if status == "completed":
        response = client.post(
            f"{settings.restate_ingress.rstrip('/')}/restate/output",
            json={
                "target": "workflow",
                "workflowName": "IssueRunV2",
                "workflowKey": key,
            },
        )
        if response.status_code == 404:
            return {**details, "state": "completed"}
        response.raise_for_status()
        result = IssueRunResultV2.model_validate(response.json())
        return {
            **details,
            "state": {
                "quota_exhausted": "quota_stop",
                "throttled": "throttled",
            }.get(result.status, "completed"),
            "outcome": result.status,
            "wait_until": result.retry_at,
            "wait_reason": result.scope,
        }
    if invocation.get("next_retry_at"):
        return {
            **details,
            "state": "timed_wait",
            "wait_reason": "retry",
            "wait_until": invocation["next_retry_at"],
        }
    if status == "suspended":
        return {**details, **_current_wait(client, admin_url, invocation)}
    return {**details, "state": "running"}


def _invocations(
    client: httpx.Client, admin_url: str, key: str
) -> list[dict[str, Any]]:
    invocations = _query(
        client,
        admin_url,
        "SELECT id, status, completion_result, CAST(created_at AS VARCHAR) AS created_at, "
        "CAST(next_retry_at AS VARCHAR) AS next_retry_at, "
        "suspended_waiting_for_completions FROM sys_invocation "
        "WHERE target_service_name = 'IssueRunV2' AND target_handler_name = 'run' "
        f"AND target_service_key = {_sql_text(key)} LIMIT 2",
    )
    if len(invocations) > 1:
        raise ValueError("Restate returned multiple invocations for the workflow key")
    return invocations


_LIVE_STATES = {"running", "timed_wait", "awaiting_approval", "suspended", "paused"}


def _current_step(
    client: httpx.Client, admin_url: str, invocation_id: str
) -> RunStep | None:
    """Name the pipeline step from the journal entries the v2 run has reached.

    Each round opens with a `open-round:<seq>` run entry (1 triage, 2 reproduce,
    then fix and test alternate) and the PR step starts at `open-pr:<n>`. These
    names are part of the journal, so they cannot change for in-flight runs.
    """
    rows = _query(
        client,
        admin_url,
        "SELECT name FROM sys_journal "
        f"WHERE id = {_sql_text(invocation_id)} "
        "AND (name LIKE 'open-round:%' OR name LIKE 'open-pr:%')",
    )
    names = [str(row.get("name") or "") for row in rows]
    if any(name.startswith("open-pr:") for name in names):
        return "pull_request"
    seqs = [
        int(matched.group(1))
        for name in names
        if (matched := re.fullmatch(r"open-round:([1-9][0-9]*)", name))
    ]
    if not seqs:
        return None
    seq = max(seqs)
    if seq == 1:
        return "triage"
    if seq == 2:
        return "reproduce"
    return "fix" if seq % 2 == 1 else "test"


def _recorded_triage(
    client: httpx.Client, memory_url: str, issue_id: str, attempt: int
) -> FeedTriage | None:
    """Read the triager's route_issue proposal for this attempt from memory."""
    proposal_id = stable_id(
        "prop", f"{issue_run_v2_prefix(issue_id, attempt)}:triage-proposal:1"
    )
    response = client.get(f"{memory_url.rstrip('/')}/v1/proposals/{proposal_id}")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    proposal = response.json()
    if not isinstance(proposal, dict) or proposal.get("op") != "route_issue":
        return None
    payload = proposal.get("payload")
    triage = payload.get("triage") if isinstance(payload, dict) else None
    if not isinstance(triage, dict):
        return None
    try:
        return FeedTriage(
            kind=triage.get("kind"),
            priority=triage.get("priority"),
            area=triage.get("area"),
        )
    except ValidationError:
        return None


def inspect_progress(
    client: httpx.Client, settings: Settings, issue_id: str, attempt: int
) -> RunProgress | None:
    """Public-safe progress of one v2 run attempt: state, step and triage only."""
    key = workflow_key(issue_id, attempt)
    admin_url = os.getenv("RESTATE_ADMIN_URL", "http://127.0.0.1:9070").rstrip("/")
    invocations = _invocations(client, admin_url, key)
    state = outcome = step = None
    if invocations:
        live = _live_status(client, settings, admin_url, key, invocations[0])
        state = live["state"]
        outcome = live.get("outcome")
        if state in _LIVE_STATES:
            step = _current_step(client, admin_url, invocations[0]["id"])
    triage = _recorded_triage(client, settings.memory_url, issue_id, attempt)
    if not invocations and triage is None:
        return None
    return RunProgress(
        issue_id=issue_id,
        attempt=attempt,
        state=state,
        outcome=outcome,
        step=step,
        triage=triage,
    )


def inspect_run(
    client: httpx.Client, settings: Settings, issue_id: str, attempt: int
) -> OperatorRunStatus | None:
    key = workflow_key(issue_id, attempt)
    admin_url = os.getenv("RESTATE_ADMIN_URL", "http://127.0.0.1:9070").rstrip("/")
    invocations = _invocations(client, admin_url, key)
    spend = _spend(settings, issue_id, attempt)
    checkpoints = (
        SandboxCheckpoints(settings.sandbox_checkpoint_dir, key).history()
        if settings.sandbox_checkpoint_dir is not None
        else []
    )
    if invocations:
        live = _live_status(client, settings, admin_url, key, invocations[0])
    elif checkpoints or (spend is not None and spend.attempts):
        live = {"state": "history_only"}
    else:
        return None
    return OperatorRunStatus.model_validate(
        {
            "issue_id": issue_id,
            "attempt": attempt,
            "workflow_id": key,
            "spend": spend,
            "checkpoints": checkpoints,
            **live,
        }
    )
