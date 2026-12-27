"""Additive V8a maintenance contracts.

D5 recommendation (not an owner decision): generic approved command runners.
D11 recommendation (not an owner decision): tagged ReproSpec added beside
IssueRunV2, without rewriting that workflow in place.
"""

from __future__ import annotations

import json
import re
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from .models import Contract, _is_safe_contract_path

_HASH_RE = r"^[0-9a-f]{64}$"
_RUNNER_RE = r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$"


def _require_safe_path(path: str, *, field: str) -> str:
    if not _is_safe_contract_path(path):
        raise ValueError(f"{field} must be a safe repository-relative path")
    return path


def _require_cwd(path: str) -> str:
    if path == ".":
        return path
    return _require_safe_path(path, field="cwd")


class CommandResultContract(Contract):
    fail_exit_code: int = Field(ge=1, le=255)
    pass_exit_code: int = Field(default=0, ge=0, le=255)
    fail_stdout_contains: str | None = Field(default=None, min_length=1, max_length=200)
    pass_stdout_contains: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def distinct_exit_codes(self) -> Self:
        if self.fail_exit_code == self.pass_exit_code:
            raise ValueError("fail and pass exit codes must differ")
        return self


class PytestNodeRepro(Contract):
    kind: Literal["pytest_node"] = "pytest_node"
    node_id: str = Field(min_length=1, max_length=500)
    protected_paths: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("node_id")
    @classmethod
    def safe_node(cls, value: str) -> str:
        if (
            value != value.strip()
            or value.startswith("-")
            or any(ch in value for ch in ("\x00", "\n", "\r"))
        ):
            raise ValueError("invalid pytest node id")
        file_part = value.split("::", 1)[0]
        _require_safe_path(file_part, field="node_id")
        return value

    @field_validator("protected_paths")
    @classmethod
    def safe_protected(cls, values: list[str]) -> list[str]:
        return [_require_safe_path(path, field="protected_paths") for path in values]


class CommandTestRepro(Contract):
    kind: Literal["command_test"] = "command_test"
    argv: list[str] = Field(min_length=1, max_length=32)
    cwd: str = Field(default=".", min_length=1, max_length=500)
    timeout_s: float = Field(gt=0, le=600)
    result: CommandResultContract
    protected_paths: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("argv")
    @classmethod
    def safe_argv(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for index, value in enumerate(values):
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError("argv entries must be non-empty trimmed strings")
            if any(ch in value for ch in ("\x00", "\n", "\r")):
                raise ValueError("argv entries must not contain control characters")
            if index == 0 and ("/" in value or "\\" in value or value in {".", ".."}):
                raise ValueError("argv[0] must be an approved runner name")
            cleaned.append(value)
        return cleaned

    @field_validator("cwd")
    @classmethod
    def safe_cwd(cls, value: str) -> str:
        return _require_cwd(value)

    @field_validator("protected_paths")
    @classmethod
    def safe_protected(cls, values: list[str]) -> list[str]:
        return [_require_safe_path(path, field="protected_paths") for path in values]


class BrowserFlowRepro(Contract):
    kind: Literal["browser_flow"] = "browser_flow"
    script_path: str = Field(min_length=1, max_length=500)
    script_hash: str = Field(pattern=_HASH_RE)
    assertion: str = Field(min_length=1, max_length=300)
    step: str = Field(min_length=1, max_length=128)
    fixture_path: str = Field(min_length=1, max_length=500)
    fixture_hash: str = Field(pattern=_HASH_RE)
    environment_path: str = Field(min_length=1, max_length=500)
    environment_hash: str = Field(pattern=_HASH_RE)
    baseline_snapshot: str = Field(pattern=_HASH_RE)
    protected_paths: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("script_path", "fixture_path", "environment_path")
    @classmethod
    def safe_paths(cls, value: str) -> str:
        return _require_safe_path(value, field="path")

    @field_validator("protected_paths")
    @classmethod
    def safe_protected(cls, values: list[str]) -> list[str]:
        return [_require_safe_path(path, field="protected_paths") for path in values]


ReproSpec = Annotated[
    PytestNodeRepro | CommandTestRepro | BrowserFlowRepro,
    Field(discriminator="kind"),
]


class ProtectedPaths(Contract):
    tests: list[str] = Field(default_factory=list, max_length=100)
    flows: list[str] = Field(default_factory=list, max_length=100)
    stubs: list[str] = Field(default_factory=list, max_length=100)
    seeds: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("tests", "flows", "stubs", "seeds")
    @classmethod
    def safe_paths(cls, values: list[str]) -> list[str]:
        return [_require_safe_path(path, field="protected") for path in values]


class TaskRequest(Contract):
    """Generic maintenance task. Does not carry or invent a GitHub issue id."""

    task_id: str = Field(min_length=1, max_length=200)
    repo: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=500)
    body: str = Field(default="", max_length=100_000)
    base_commit: str = Field(pattern=r"^[0-9a-fA-F]{7,64}$")
    repro: ReproSpec
    protected: ProtectedPaths = Field(default_factory=ProtectedPaths)
    approved_runners: list[str] = Field(min_length=1, max_length=32)
    oracle_hash: str = Field(pattern=_HASH_RE)
    prepare_argv: list[str] | None = Field(default=None, max_length=32)
    attempt: int = Field(default=1, ge=1, le=99)

    @field_validator("task_id")
    @classmethod
    def plain_task_id(cls, value: str) -> str:
        if value != value.strip() or any(ch in value for ch in ("\x00", "\n", "\r")):
            raise ValueError("task_id must be a trimmed identifier")
        return value

    @field_validator("approved_runners")
    @classmethod
    def safe_runners(cls, values: list[str]) -> list[str]:
        cleaned = []
        for value in values:
            if re.fullmatch(_RUNNER_RE, value) is None:
                raise ValueError("approved runners must be bare command names")
            cleaned.append(value)
        return list(dict.fromkeys(cleaned))

    @field_validator("prepare_argv")
    @classmethod
    def safe_prepare(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        if not values:
            raise ValueError("prepare_argv must not be empty")
        return CommandTestRepro.safe_argv(values)

    @model_validator(mode="after")
    def command_runner_must_be_approved(self) -> Self:
        if isinstance(self.repro, CommandTestRepro):
            runner = self.repro.argv[0]
            if runner not in self.approved_runners:
                raise ValueError("command_test argv[0] must be an approved runner")
        if self.prepare_argv and self.prepare_argv[0] not in self.approved_runners:
            raise ValueError("prepare_argv[0] must be an approved runner")
        return self

    def declared_protected_paths(self) -> tuple[str, ...]:
        declared = [
            *self.protected.tests,
            *self.protected.flows,
            *self.protected.stubs,
            *self.protected.seeds,
            *self.repro.protected_paths,
        ]
        if isinstance(self.repro, PytestNodeRepro):
            declared.append(self.repro.node_id.split("::", 1)[0])
        elif isinstance(self.repro, CommandTestRepro):
            declared.extend(
                item
                for item in self.repro.argv[1:]
                if "/" in item or item.endswith((".py", ".js", ".ts"))
            )
        elif isinstance(self.repro, BrowserFlowRepro):
            declared.extend(
                [
                    self.repro.script_path,
                    self.repro.fixture_path,
                    self.repro.environment_path,
                ]
            )
        return tuple(dict.fromkeys(declared))


class TaskCleanCheck(Contract):
    repro_failed_before: bool
    repro_passed_after: bool
    before_exit_code: int
    after_exit_code: int
    before_output: str = ""
    after_output: str = ""
    oracle_hash: str = Field(pattern=_HASH_RE)


class TaskRunResult(Contract):
    task_id: str
    status: Literal["repaired", "failed"]
    verdict: Literal["success", "rejected"]
    failure_reason: str | None = None
    repro_failed_before: bool = False
    repro_passed_after: bool = False
    issue_id: str | None = None
    clean_check: TaskCleanCheck | None = None
    fix_files: list[str] = Field(default_factory=list)
    checkpoint: str | None = None

    @model_validator(mode="after")
    def success_requires_clean_proof(self) -> Self:
        if self.verdict == "success":
            if self.status != "repaired":
                raise ValueError("successful verdict requires repaired status")
            if not (self.repro_failed_before and self.repro_passed_after):
                raise ValueError(
                    "successful verdict requires clean fail-then-pass proof"
                )
            if self.failure_reason is not None:
                raise ValueError("successful verdict cannot carry a failure reason")
        if self.issue_id is not None:
            raise ValueError("generic task results cannot carry a forged issue id")
        return self


def is_declared_protected_path(
    path: str, declared: tuple[str, ...] | list[str]
) -> bool:
    if not _is_safe_contract_path(path):
        return False
    for item in declared:
        if path == item or path.startswith(f"{item.rstrip('/')}/"):
            return True
    return False


def repro_oracle_hash(
    repro: PytestNodeRepro | CommandTestRepro | BrowserFlowRepro,
) -> str:
    payload = repro.model_dump(mode="json")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()
