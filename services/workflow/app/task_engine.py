"""V8a generalized maintenance task/role engine.

D5 recommendation (not an owner decision): generic approved command runners.
D11 recommendation (not an owner decision): additive ReproSpec; IssueRunV2 is
left in place so existing pytest journals stay replayable.

This engine uses deterministic role drivers and sandbox oracles. It does not
call live models or write to GitHub, and it never forges a GitHub issue id.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any

from agentteam_contracts import (
    BrowserFlowRepro,
    CommandTestRepro,
    PytestNodeRepro,
    TaskCleanCheck,
    TaskRequest,
    TaskRunResult,
)
from agentteam_contracts.tasks import is_declared_protected_path, repro_oracle_hash

from .checkpoints import CheckpointError, SandboxCheckpoints
from .sandbox import Sandbox, SandboxLost, TestResult

SandboxFactory = Callable[[str], Sandbox]


class TaskEngineError(RuntimeError):
    pass


@dataclass
class ScriptedRoleDriver:
    """Deterministic reproducer/fixer/tester stand-in for V8a checks."""

    repro_writes: dict[str, str] = field(default_factory=dict)
    fix_writes: dict[str, str] = field(default_factory=dict)
    review_verdict: str = "approve"

    def apply_repro(
        self, sandbox: Sandbox, writes: Mapping[str, str] | None = None
    ) -> None:
        for path, content in (writes or self.repro_writes).items():
            sandbox.write_file(path, content, append=False, timeout_s=30.0)

    def apply_fix(
        self, sandbox: Sandbox, writes: Mapping[str, str] | None = None
    ) -> None:
        for path, content in (writes or self.fix_writes).items():
            sandbox.write_file(path, content, append=False, timeout_s=30.0)

    def review(self, check: TaskCleanCheck) -> str:
        if check.repro_failed_before and check.repro_passed_after:
            return self.review_verdict
        return "changes_requested"


@dataclass(frozen=True)
class OracleObservation:
    failed: bool
    passed: bool
    exit_code: int
    output: str
    snapshot: str


def _failed_result(
    task: TaskRequest,
    reason: str,
    *,
    clean_check: TaskCleanCheck | None = None,
    checkpoint: str | None = None,
) -> TaskRunResult:
    return TaskRunResult(
        task_id=task.task_id,
        status="failed",
        verdict="rejected",
        failure_reason=reason,
        repro_failed_before=False
        if clean_check is None
        else clean_check.repro_failed_before,
        repro_passed_after=False
        if clean_check is None
        else clean_check.repro_passed_after,
        clean_check=clean_check,
        checkpoint=checkpoint,
    )


def _file_hash(sandbox: Sandbox, path: str) -> str | None:
    content = sandbox.read_files([path]).get(path)
    if content is None:
        return None
    return sha256(content.encode("utf-8")).hexdigest()


def _snapshot_hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _stable_pytest_output(output: str) -> str:
    lines = []
    for line in output.splitlines():
        if re.search(r"\bin \d+(?:\.\d+)?s\b", line):
            continue
        lines.append(line)
    return "\n".join(lines)


def _protected_hits(
    paths: tuple[str, ...] | list[str], declared: tuple[str, ...]
) -> list[str]:
    return [path for path in paths if is_declared_protected_path(path, declared)]


def _run_pytest_oracle(sandbox: Sandbox, repro: PytestNodeRepro) -> OracleObservation:
    result = sandbox.pytest([repro.node_id], timeout_s=60.0)
    output = result.output_trimmed
    stable = _stable_pytest_output(output)
    return OracleObservation(
        failed=result.exit_code == 1,
        passed=result.exit_code == 0,
        exit_code=result.exit_code,
        output=output,
        snapshot=_snapshot_hash(f"{result.exit_code}\n{stable}"),
    )


def _command_matches(
    result: TestResult, repro: CommandTestRepro, *, expect_fail: bool
) -> bool:
    contract = repro.result
    output = result.output_trimmed
    if expect_fail:
        if result.exit_code != contract.fail_exit_code:
            return False
        return not (
            contract.fail_stdout_contains
            and contract.fail_stdout_contains not in output
        )
    if result.exit_code != contract.pass_exit_code:
        return False
    return not (
        contract.pass_stdout_contains and contract.pass_stdout_contains not in output
    )


def _run_command_oracle(sandbox: Sandbox, repro: CommandTestRepro) -> OracleObservation:
    result = sandbox.run_argv(repro.argv, cwd=repro.cwd, timeout_s=repro.timeout_s)
    failed = _command_matches(result, repro, expect_fail=True)
    passed = _command_matches(result, repro, expect_fail=False)
    output = result.output_trimmed
    return OracleObservation(
        failed=failed,
        passed=passed,
        exit_code=result.exit_code,
        output=output,
        snapshot=_snapshot_hash(f"{result.exit_code}\n{output}"),
    )


def _browser_hashes_match(sandbox: Sandbox, repro: BrowserFlowRepro) -> bool:
    return (
        _file_hash(sandbox, repro.script_path) == repro.script_hash
        and _file_hash(sandbox, repro.fixture_path) == repro.fixture_hash
        and _file_hash(sandbox, repro.environment_path) == repro.environment_hash
    )


def _run_browser_oracle(sandbox: Sandbox, repro: BrowserFlowRepro) -> OracleObservation:
    if not _browser_hashes_match(sandbox, repro):
        return OracleObservation(
            failed=False,
            passed=False,
            exit_code=2,
            output="oracle hash mismatch",
            snapshot="",
        )
    raw = sandbox.read_files([repro.script_path]).get(repro.script_path)
    if raw is None:
        return OracleObservation(
            failed=False,
            passed=False,
            exit_code=2,
            output="missing flow script",
            snapshot="",
        )
    try:
        script = json.loads(raw)
        steps = script["steps"]
    except (ValueError, KeyError, TypeError):
        return OracleObservation(
            failed=False,
            passed=False,
            exit_code=2,
            output="invalid flow script",
            snapshot="",
        )

    last_read = ""
    assertion_ok = True
    for step in steps:
        if not isinstance(step, dict):
            assertion_ok = False
            break
        action = step.get("action")
        if action == "read_file":
            path = step.get("path")
            if not isinstance(path, str):
                assertion_ok = False
                break
            last_read = sandbox.read_files([path]).get(path) or ""
        elif action == "assert_equals":
            expected = step.get("value")
            if last_read.strip() != str(expected).strip():
                assertion_ok = False
        else:
            assertion_ok = False
            break

    snapshot = _snapshot_hash(last_read)
    expected_token = repro.assertion.split("=", 1)[-1]
    passed = assertion_ok and last_read.strip() == expected_token
    failed = (not passed) and snapshot == repro.baseline_snapshot
    return OracleObservation(
        failed=failed,
        passed=passed,
        exit_code=0 if passed else 1,
        output=last_read,
        snapshot=snapshot,
    )


def run_oracle(
    sandbox: Sandbox, repro: PytestNodeRepro | CommandTestRepro | BrowserFlowRepro
) -> OracleObservation:
    if isinstance(repro, PytestNodeRepro):
        return _run_pytest_oracle(sandbox, repro)
    if isinstance(repro, CommandTestRepro):
        return _run_command_oracle(sandbox, repro)
    return _run_browser_oracle(sandbox, repro)


def _stable_oracle(
    sandbox: Sandbox, repro: PytestNodeRepro | CommandTestRepro | BrowserFlowRepro
) -> tuple[OracleObservation | None, str | None]:
    first = run_oracle(sandbox, repro)
    second = run_oracle(sandbox, repro)
    if (
        first.failed != second.failed
        or first.passed != second.passed
        or first.exit_code != second.exit_code
        or first.snapshot != second.snapshot
    ):
        return None, "flaky_oracle"
    return first, None


def _checkpointed_writes(
    *,
    checkpoints: SandboxCheckpoints | None,
    sandbox: Sandbox,
    step: str,
    base_commit: str,
    writes: Mapping[str, str],
    apply: Callable[[Sandbox, Mapping[str, str]], None],
) -> tuple[str, str | None]:
    def perform() -> tuple[dict[str, Any], str]:
        apply(sandbox, writes)
        patch = sandbox.git_diff()
        return {"files": list(sandbox.changed_files()), "patch": patch}, patch

    if checkpoints is None:
        _result, patch = perform()
        return patch, None
    recorded = checkpoints.run_action(
        step,
        base_commit=base_commit,
        inputs={"writes": dict(writes)},
        run=perform,
    )
    patch = checkpoints.restore(recorded["checkpoint"], base_commit)
    sandbox.restore_to(patch)
    return patch, recorded["checkpoint"]


def run_maintenance_task(
    task: TaskRequest,
    *,
    sandbox_factory: SandboxFactory,
    roles: ScriptedRoleDriver,
    checkpoint_root: str | Path | None = None,
    resume: bool = False,
) -> TaskRunResult:
    computed = repro_oracle_hash(task.repro)
    if computed != task.oracle_hash:
        return _failed_result(task, "oracle_hash_changed")

    declared = task.declared_protected_paths()
    checkpoints = (
        SandboxCheckpoints(checkpoint_root, task.task_id)
        if checkpoint_root is not None
        else None
    )
    sandbox = sandbox_factory(task.base_commit)
    checkpoint = None
    try:
        try:
            sandbox.start()
        except (RuntimeError, SandboxLost, OSError, ValueError):
            return _failed_result(task, "unbuildable_base")

        if task.prepare_argv:
            prepared = sandbox.run_argv(task.prepare_argv, timeout_s=60.0)
            if prepared.exit_code != 0:
                return _failed_result(task, "unbuildable_base")

        if isinstance(task.repro, BrowserFlowRepro) and not _browser_hashes_match(
            sandbox, task.repro
        ):
            return _failed_result(task, "oracle_hash_changed")

        history = checkpoints.history() if checkpoints is not None and resume else []
        completed = {item["step"] for item in history}

        if roles.repro_writes and f"{task.task_id}/repro" not in completed:
            _, checkpoint = _checkpointed_writes(
                checkpoints=checkpoints,
                sandbox=sandbox,
                step=f"{task.task_id}/repro",
                base_commit=task.base_commit,
                writes=roles.repro_writes,
                apply=roles.apply_repro,
            )
        elif (
            resume and checkpoints is not None and f"{task.task_id}/repro" in completed
        ):
            repro_checkpoint = next(
                item["checkpoint"]
                for item in history
                if item["step"] == f"{task.task_id}/repro"
            )
            sandbox.restore_to(checkpoints.restore(repro_checkpoint, task.base_commit))
            checkpoint = repro_checkpoint

        before, flake = _stable_oracle(sandbox, task.repro)
        if flake:
            return _failed_result(task, flake, checkpoint=checkpoint)
        assert before is not None
        if not before.failed:
            return _failed_result(task, "repro_not_established", checkpoint=checkpoint)

        protected_fix = _protected_hits(list(roles.fix_writes), declared)
        if protected_fix:
            return _failed_result(task, "protected_path", checkpoint=checkpoint)

        if f"{task.task_id}/fix" not in completed:
            fix_patch, checkpoint = _checkpointed_writes(
                checkpoints=checkpoints,
                sandbox=sandbox,
                step=f"{task.task_id}/fix",
                base_commit=task.base_commit,
                writes=roles.fix_writes,
                apply=roles.apply_fix,
            )
        else:
            latest = next(
                item["checkpoint"]
                for item in history
                if item["step"] == f"{task.task_id}/fix"
            )
            fix_patch = (
                checkpoints.restore(latest, task.base_commit) if checkpoints else ""
            )
            sandbox.restore_to(fix_patch)
            checkpoint = latest

        if _protected_hits(sandbox.changed_files(), declared) and any(
            path in roles.fix_writes
            for path in _protected_hits(sandbox.changed_files(), declared)
        ):
            return _failed_result(task, "protected_path", checkpoint=checkpoint)

        sandbox.restore_to("")
        if roles.repro_writes:
            roles.apply_repro(sandbox, roles.repro_writes)
        clean_before, flake = _stable_oracle(sandbox, task.repro)
        if flake:
            return _failed_result(task, flake, checkpoint=checkpoint)
        assert clean_before is not None

        if isinstance(task.repro, BrowserFlowRepro) and not _browser_hashes_match(
            sandbox, task.repro
        ):
            return _failed_result(task, "oracle_hash_changed", checkpoint=checkpoint)

        roles.apply_fix(sandbox, roles.fix_writes)
        if _protected_hits(sandbox.changed_files(), declared) and any(
            is_declared_protected_path(path, declared) for path in roles.fix_writes
        ):
            return _failed_result(task, "protected_path", checkpoint=checkpoint)

        if repro_oracle_hash(task.repro) != task.oracle_hash:
            return _failed_result(task, "oracle_hash_changed", checkpoint=checkpoint)

        clean_after, flake = _stable_oracle(sandbox, task.repro)
        if flake:
            return _failed_result(task, flake, checkpoint=checkpoint)
        assert clean_after is not None

        check = TaskCleanCheck(
            repro_failed_before=clean_before.failed,
            repro_passed_after=clean_after.passed,
            before_exit_code=clean_before.exit_code,
            after_exit_code=clean_after.exit_code,
            before_output=clean_before.output,
            after_output=clean_after.output,
            oracle_hash=task.oracle_hash,
        )
        if not (check.repro_failed_before and check.repro_passed_after):
            return _failed_result(
                task,
                "clean_verification_failed",
                clean_check=check,
                checkpoint=checkpoint,
            )
        if roles.review(check) != "approve":
            return _failed_result(
                task,
                "review_changes_requested",
                clean_check=check,
                checkpoint=checkpoint,
            )
        return TaskRunResult(
            task_id=task.task_id,
            status="repaired",
            verdict="success",
            repro_failed_before=True,
            repro_passed_after=True,
            clean_check=check,
            fix_files=sorted(roles.fix_writes),
            checkpoint=checkpoint,
        )
    except SandboxLost as error:
        raise TaskEngineError("sandbox lost during maintenance task") from error
    except CheckpointError:
        raise
    finally:
        sandbox.close()
