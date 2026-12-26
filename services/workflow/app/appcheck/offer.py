"""The pull request that offers one fix."""

from __future__ import annotations

from typing import Any

from agentteam_contracts import OpenPrRequest

from .repair import Fix


def pull_request(
    run_id: str, finding: dict[str, Any], fix: Fix, body: str, *, base_commit: str, base_branch: str
) -> OpenPrRequest:
    return OpenPrRequest(
        idempotency_key=f"{run_id}:{finding['id']}:open-pr",
        # The finding's own id names the branch, so one bug gets one PR.
        issue_id=f"octo-{finding['id']}",
        base_commit=base_commit,
        base_branch=base_branch,
        title=finding["title"],
        body=body,
        files=fix.files,
    )
