"""V8a generalized maintenance contracts.

D5/D11 here are recommendations, not owner decisions: generic approved
command runners, and an additive ReproSpec that leaves IssueRunV2 unchanged.
"""

from datetime import UTC, datetime
from hashlib import sha256

import pytest
from agentteam_contracts import IssueRunRequestV2
from pydantic import ValidationError

SHA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
NOW = datetime(2026, 12, 23, 6, tzinfo=UTC)


def _pytest_repro(**overrides):
    payload = {
        "kind": "pytest_node",
        "node_id": "tests/test_calc.py::test_safe_divide_positive",
        "protected_paths": ["tests/test_calc.py"],
    }
    payload.update(overrides)
    return payload


def _command_repro(**overrides):
    payload = {
        "kind": "command_test",
        "argv": ["node", "tests/sum.command.js"],
        "cwd": ".",
        "timeout_s": 15,
        "result": {
            "fail_exit_code": 1,
            "pass_exit_code": 0,
            "fail_stdout_contains": "FAIL",
            "pass_stdout_contains": "PASS",
        },
        "protected_paths": ["tests/sum.command.js"],
    }
    payload.update(overrides)
    return payload


def _browser_repro(**overrides):
    payload = {
        "kind": "browser_flow",
        "script_path": "flows/checkout.flow.json",
        "script_hash": "a" * 64,
        "assertion": "status=ready",
        "step": "assert-ready",
        "fixture_path": "fixtures/checkout.json",
        "fixture_hash": "b" * 64,
        "environment_path": "env/browser.json",
        "environment_hash": "c" * 64,
        "baseline_snapshot": "d" * 64,
        "protected_paths": [
            "flows/checkout.flow.json",
            "fixtures/checkout.json",
            "env/browser.json",
        ],
    }
    payload.update(overrides)
    return payload


def _task(**overrides):
    from agentteam_contracts import TaskRequest

    payload = {
        "task_id": "task-command-1",
        "repo": "example/webapp",
        "title": "sum(2, 3) returns 5",
        "body": "Generic command reproduction.",
        "base_commit": SHA,
        "repro": _command_repro(),
        "protected": {
            "tests": ["tests/sum.command.js"],
            "flows": [],
            "stubs": ["stubs/api.json"],
            "seeds": ["seeds/users.json"],
        },
        "approved_runners": ["node", "python"],
        "oracle_hash": "e" * 64,
    }
    payload.update(overrides)
    return TaskRequest.model_validate(payload)


def test_issue_run_request_v2_still_accepts_the_existing_pytest_payload():
    request = IssueRunRequestV2(
        issue_id="gh-1-7",
        repo="Anchal-T/sqlparse",
        title="Empty word crashes tokenize_word",
        body="Calling tokenize_word('') raises ValueError.",
        read_basis=NOW,
        base_commit=SHA,
    )
    dumped = request.model_dump(mode="json")
    assert dumped["issue_id"] == "gh-1-7"
    assert "repro" not in dumped
    assert "task_id" not in dumped
    assert IssueRunRequestV2.model_validate(dumped).issue_id == "gh-1-7"


def test_task_request_accepts_tagged_pytest_command_and_browser_repros():
    from agentteam_contracts import BrowserFlowRepro, CommandTestRepro, PytestNodeRepro

    pytest_task = _task(task_id="task-pytest-1", repro=_pytest_repro())
    command_task = _task()
    browser_task = _task(task_id="task-browser-1", repro=_browser_repro())

    assert isinstance(pytest_task.repro, PytestNodeRepro)
    assert isinstance(command_task.repro, CommandTestRepro)
    assert isinstance(browser_task.repro, BrowserFlowRepro)
    assert command_task.repro.argv == ["node", "tests/sum.command.js"]
    assert command_task.repro.cwd == "."
    assert command_task.repro.timeout_s == 15
    assert browser_task.repro.assertion == "status=ready"
    assert browser_task.repro.step == "assert-ready"
    assert browser_task.repro.baseline_snapshot == "d" * 64


def test_task_request_does_not_require_or_invent_a_github_issue_id():
    task = _task()
    dumped = task.model_dump(mode="json")
    assert dumped["task_id"] == "task-command-1"
    assert "issue_id" not in dumped
    with pytest.raises(ValidationError):
        _task(issue_id="gh-1-7")


@pytest.mark.parametrize(
    "repro",
    [
        _pytest_repro(kind="shell"),
        _command_repro(argv=[]),
        _command_repro(argv=["node", "tests/sum.command.js"], cwd="../etc"),
        _command_repro(timeout_s=0),
        _browser_repro(script_hash="not-a-hash"),
        _browser_repro(baseline_snapshot="short"),
    ],
)
def test_repro_spec_rejects_unknown_or_unsafe_variants(repro):
    with pytest.raises(ValidationError):
        _task(repro=repro)


def test_command_test_argv0_must_be_an_approved_runner():
    with pytest.raises(ValidationError):
        _task(repro=_command_repro(argv=["bash", "-lc", "npm test"]))
    with pytest.raises(ValidationError):
        _task(approved_runners=["python"])


def test_protected_paths_cover_declared_tests_flows_stubs_and_seeds():
    from agentteam_contracts.tasks import is_declared_protected_path

    task = _task(
        repro=_browser_repro(),
        protected={
            "tests": ["tests/sum.command.js"],
            "flows": ["flows/checkout.flow.json"],
            "stubs": ["stubs/api.json"],
            "seeds": ["seeds/users.json"],
        },
    )
    declared = task.declared_protected_paths()
    assert "tests/sum.command.js" in declared
    assert "flows/checkout.flow.json" in declared
    assert "stubs/api.json" in declared
    assert "seeds/users.json" in declared
    assert is_declared_protected_path("stubs/api.json", declared)
    assert is_declared_protected_path("src/app.js", declared) is False
    assert is_declared_protected_path("tests/test_calc.py", declared) is False


def test_oracle_hash_is_stable_for_the_same_repro_spec():
    from agentteam_contracts.tasks import repro_oracle_hash

    first = repro_oracle_hash(_task().repro)
    second = repro_oracle_hash(_task().repro)
    changed = repro_oracle_hash(
        _task(repro=_command_repro(argv=["node", "tests/other.command.js"])).repro
    )
    assert first == second
    assert first != changed
    assert len(first) == 64
    assert sha256(b"probe").hexdigest() != first
