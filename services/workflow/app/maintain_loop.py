"""V8b fixture maintain loop. No live Groq and no GitHub writes.

Recorded fixture role outputs drive the V8a task engine. A successful
repair produces a local draft-PR evidence receipt. Writes to any owner
other than the allowlisted Anchal-T target are rejected before mutation.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from agentteam_contracts import TaskRequest, TaskRunResult

from .task_engine import ScriptedRoleDriver, run_maintenance_task

ALLOWED_WRITE_OWNER = "Anchal-T"


class MaintainLoopError(ValueError):
    pass


def reject_foreign_write(owner: str, repo: str) -> None:
    if owner != ALLOWED_WRITE_OWNER:
        raise MaintainLoopError(
            f"write target {owner}/{repo} is not the allowlisted owner"
        )


def run_fixture_maintain(
    task: TaskRequest,
    *,
    sandbox_factory: Callable[[str], object],
    roles: ScriptedRoleDriver,
    checkpoint_root: Path,
    write_owner: str = ALLOWED_WRITE_OWNER,
    write_repo: str = "linkding",
    recorded_model: dict[str, object] | None = None,
) -> dict[str, object]:
    reject_foreign_write(write_owner, write_repo)
    result: TaskRunResult = run_maintenance_task(
        task,
        sandbox_factory=sandbox_factory,
        roles=roles,
        checkpoint_root=checkpoint_root,
    )
    receipt = {
        "task_id": result.task_id,
        "status": result.status,
        "verdict": result.verdict,
        "issue_id": None,
        "model_calls": 0,
        "recorded_fixture": recorded_model or {"source": "fixture", "live_groq": False},
        "write_owner": write_owner,
        "write_repo": write_repo,
        "draft_pr": None,
        "github_writes": 0,
    }
    if result.verdict == "success":
        receipt["draft_pr"] = {
            "title": f"Repair {task.task_id}",
            "head": f"octo/{task.task_id}",
            "base": "main",
            "draft": True,
            "evidence": {
                "repro_failed_before": result.repro_failed_before,
                "repro_passed_after": result.repro_passed_after,
            },
        }
    return receipt
