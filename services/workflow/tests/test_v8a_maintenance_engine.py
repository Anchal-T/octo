"""V8a exit checks for the generalized maintenance engine.

Uses deterministic fakes only. No live model or GitHub write is required.
"""

from __future__ import annotations

import json
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest
from agentteam_contracts import IssueRunRequestV2, TaskRequest
from agentteam_contracts.tasks import ProtectedPaths, repro_oracle_hash

from services.workflow.app.checkpoints import SandboxCheckpoints
from services.workflow.app.sandbox import LocalGitSandbox
from services.workflow.app.task_engine import ScriptedRoleDriver, run_maintenance_task
from services.workflow.tests.test_issue_run_v2 import (
    FakeMemoryAndGithubBackend,
    FakeWorkflowCtx,
    _init_sqlparse_like_repo,
    _scripted_model,
)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "PATH": "/usr/bin:/bin:/usr/local/bin:/exec-daemon",
}


def _git_init(path: Path) -> str:
    subprocess.run(["git", "init", "-q"], cwd=path, env=GIT_ENV, check=True)
    subprocess.run(["git", "add", "."], cwd=path, env=GIT_ENV, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "init"], cwd=path, env=GIT_ENV, check=True
    )
    out = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=path,
        env=GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def _sha256_text(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _init_pytest_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    (path / "pkg").mkdir()
    (path / "tests").mkdir()
    (path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (path / "pkg" / "calc.py").write_text(
        "def safe_divide(a: int, b: int) -> float | None:\n    return a / b\n",
        encoding="utf-8",
    )
    (path / "tests" / "test_calc.py").write_text(
        "from pkg.calc import safe_divide\n\n\n"
        "def test_safe_divide_positive():\n"
        "    assert safe_divide(8, 2) == 4.0\n",
        encoding="utf-8",
    )
    (path / "tests" / "test_repro.py").write_text(
        "from pkg.calc import safe_divide\n\n\n"
        "def test_zero_divisor_returns_none():\n"
        "    assert safe_divide(5, 0) is None\n",
        encoding="utf-8",
    )
    return _git_init(path)


def _init_command_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    (path / "src").mkdir()
    (path / "tests").mkdir()
    (path / "stubs").mkdir()
    (path / "seeds").mkdir()
    (path / "src" / "sum.js").write_text(
        "function sum(a, b) { return a - b; }\nmodule.exports = { sum };\n",
        encoding="utf-8",
    )
    (path / "tests" / "sum.command.js").write_text(
        "const { sum } = require('../src/sum.js');\n"
        "if (sum(2, 3) !== 5) {\n"
        "  console.log('FAIL expected 5');\n"
        "  process.exit(1);\n"
        "}\n"
        "console.log('PASS');\n",
        encoding="utf-8",
    )
    (path / "stubs" / "api.json").write_text('{"sum": true}\n', encoding="utf-8")
    (path / "seeds" / "users.json").write_text('{"users": []}\n', encoding="utf-8")
    return _git_init(path)


def _flow_script() -> str:
    return json.dumps(
        {
            "steps": [
                {"action": "read_file", "path": "src/status.txt"},
                {"action": "assert_equals", "value": "ready"},
            ]
        },
        separators=(",", ":"),
    )


def _init_browser_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    (path / "src").mkdir()
    (path / "flows").mkdir()
    (path / "fixtures").mkdir()
    (path / "env").mkdir()
    (path / "src" / "status.txt").write_text("broken\n", encoding="utf-8")
    (path / "src" / "app.py").write_text("STATUS = 'broken'\n", encoding="utf-8")
    (path / "flows" / "checkout.flow.json").write_text(_flow_script(), encoding="utf-8")
    (path / "fixtures" / "checkout.json").write_text(
        '{"user": "fixture"}\n', encoding="utf-8"
    )
    (path / "env" / "browser.json").write_text(
        '{"browser": "fake"}\n', encoding="utf-8"
    )
    return _git_init(path)


def _sandbox_factory(repo: Path, work_root: Path):
    def factory(base_commit: str):
        return LocalGitSandbox(
            repo_path=repo, base_commit=base_commit, work_root=work_root
        )

    return factory


def _pytest_task(sha: str) -> TaskRequest:
    repro = {
        "kind": "pytest_node",
        "node_id": "tests/test_repro.py::test_zero_divisor_returns_none",
        "protected_paths": ["tests/test_repro.py", "tests/test_calc.py"],
    }
    task = TaskRequest.model_validate(
        {
            "task_id": "task-pytest-1",
            "repo": "example/calc",
            "title": "safe_divide(5, 0) raises",
            "body": "Expected None.",
            "base_commit": sha,
            "repro": repro,
            "protected": {
                "tests": ["tests/test_repro.py", "tests/test_calc.py"],
                "flows": [],
                "stubs": [],
                "seeds": [],
            },
            "approved_runners": ["python"],
            "oracle_hash": "0" * 64,
        }
    )
    return task.model_copy(update={"oracle_hash": repro_oracle_hash(task.repro)})


def _command_task(sha: str) -> TaskRequest:
    repro = {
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
    task = TaskRequest.model_validate(
        {
            "task_id": "task-vitest-1",
            "repo": "example/webapp",
            "title": "sum(2, 3) should equal 5",
            "body": "Vitest-style command reproduction.",
            "base_commit": sha,
            "repro": repro,
            "protected": {
                "tests": ["tests/sum.command.js"],
                "flows": [],
                "stubs": ["stubs/api.json"],
                "seeds": ["seeds/users.json"],
            },
            "approved_runners": ["node"],
            "oracle_hash": "0" * 64,
        }
    )
    return task.model_copy(update={"oracle_hash": repro_oracle_hash(task.repro)})


def _browser_task(repo: Path, sha: str) -> TaskRequest:
    script = (repo / "flows" / "checkout.flow.json").read_text(encoding="utf-8")
    fixture = (repo / "fixtures" / "checkout.json").read_text(encoding="utf-8")
    environment = (repo / "env" / "browser.json").read_text(encoding="utf-8")
    baseline = _sha256_text("broken\n")
    repro = {
        "kind": "browser_flow",
        "script_path": "flows/checkout.flow.json",
        "script_hash": _sha256_text(script),
        "assertion": "status=ready",
        "step": "assert-ready",
        "fixture_path": "fixtures/checkout.json",
        "fixture_hash": _sha256_text(fixture),
        "environment_path": "env/browser.json",
        "environment_hash": _sha256_text(environment),
        "baseline_snapshot": baseline,
        "protected_paths": [
            "flows/checkout.flow.json",
            "fixtures/checkout.json",
            "env/browser.json",
        ],
    }
    task = TaskRequest.model_validate(
        {
            "task_id": "task-browser-1",
            "repo": "example/webapp",
            "title": "checkout status stays broken",
            "body": "Browser flow should reach ready.",
            "base_commit": sha,
            "repro": repro,
            "protected": {
                "tests": [],
                "flows": ["flows/checkout.flow.json"],
                "stubs": ["fixtures/checkout.json"],
                "seeds": ["env/browser.json"],
            },
            "approved_runners": ["python"],
            "oracle_hash": "0" * 64,
        }
    )
    return task.model_copy(update={"oracle_hash": repro_oracle_hash(task.repro)})


def _pytest_roles() -> ScriptedRoleDriver:
    return ScriptedRoleDriver(
        repro_writes={},
        fix_writes={
            "pkg/calc.py": (
                "def safe_divide(a: int, b: int) -> float | None:\n"
                "    if b == 0:\n"
                "        return None\n"
                "    return a / b\n"
            )
        },
        review_verdict="approve",
    )


def _command_roles() -> ScriptedRoleDriver:
    return ScriptedRoleDriver(
        repro_writes={},
        fix_writes={
            "src/sum.js": "function sum(a, b) { return a + b; }\nmodule.exports = { sum };\n"
        },
        review_verdict="approve",
    )


def _browser_roles() -> ScriptedRoleDriver:
    return ScriptedRoleDriver(
        repro_writes={},
        fix_writes={
            "src/status.txt": "ready\n",
            "src/app.py": "STATUS = 'ready'\n",
        },
        review_verdict="approve",
    )


def test_pytest_command_and_browser_repros_share_the_task_role_engine(tmp_path):
    pytest_repo = tmp_path / "pytest-repo"
    command_repo = tmp_path / "command-repo"
    browser_repo = tmp_path / "browser-repo"
    pytest_sha = _init_pytest_repo(pytest_repo)
    command_sha = _init_command_repo(command_repo)
    browser_sha = _init_browser_repo(browser_repo)

    pytest_result = run_maintenance_task(
        _pytest_task(pytest_sha),
        sandbox_factory=_sandbox_factory(pytest_repo, tmp_path / "sb-py"),
        roles=_pytest_roles(),
        checkpoint_root=tmp_path / "ckpt-py",
    )
    command_result = run_maintenance_task(
        _command_task(command_sha),
        sandbox_factory=_sandbox_factory(command_repo, tmp_path / "sb-cmd"),
        roles=_command_roles(),
        checkpoint_root=tmp_path / "ckpt-cmd",
    )
    browser_result = run_maintenance_task(
        _browser_task(browser_repo, browser_sha),
        sandbox_factory=_sandbox_factory(browser_repo, tmp_path / "sb-br"),
        roles=_browser_roles(),
        checkpoint_root=tmp_path / "ckpt-br",
    )

    for result, task_id in (
        (pytest_result, "task-pytest-1"),
        (command_result, "task-vitest-1"),
        (browser_result, "task-browser-1"),
    ):
        assert result.task_id == task_id
        assert result.status == "repaired"
        assert result.verdict == "success"
        assert result.repro_failed_before is True
        assert result.repro_passed_after is True
        assert result.issue_id is None
        assert not str(result.task_id).startswith("gh-")
        dumped = result.model_dump(mode="json")
        assert "issue_id" not in dumped or dumped["issue_id"] is None


def test_clean_verification_requires_fail_at_base_and_pass_after_fixture_patch(
    tmp_path,
):
    repo = tmp_path / "repo"
    sha = _init_command_repo(repo)
    result = run_maintenance_task(
        _command_task(sha),
        sandbox_factory=_sandbox_factory(repo, tmp_path / "sb"),
        roles=_command_roles(),
        checkpoint_root=tmp_path / "ckpt",
    )
    assert result.verdict == "success"
    assert result.clean_check is not None
    assert result.clean_check.repro_failed_before is True
    assert result.clean_check.repro_passed_after is True
    assert result.clean_check.before_exit_code == 1
    assert result.clean_check.after_exit_code == 0


@pytest.mark.parametrize(
    "path,content",
    [
        ("tests/sum.command.js", "console.log('PASS');\n"),
        ("stubs/api.json", '{"sum": false}\n'),
        ("seeds/users.json", '{"users": ["tampered"]}\n'),
    ],
)
def test_patch_touching_protected_tests_stubs_or_seeds_is_rejected(
    tmp_path, path, content
):
    repo = tmp_path / "repo"
    sha = _init_command_repo(repo)
    roles = ScriptedRoleDriver(
        repro_writes={},
        fix_writes={
            "src/sum.js": "function sum(a, b) { return a + b; }\nmodule.exports = { sum };\n",
            path: content,
        },
        review_verdict="approve",
    )
    result = run_maintenance_task(
        _command_task(sha),
        sandbox_factory=_sandbox_factory(repo, tmp_path / "sb"),
        roles=roles,
        checkpoint_root=tmp_path / "ckpt",
    )
    assert result.verdict != "success"
    assert result.status == "failed"
    assert result.failure_reason == "protected_path"


def test_patch_touching_protected_browser_flow_is_rejected(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_browser_repo(repo)
    roles = ScriptedRoleDriver(
        repro_writes={},
        fix_writes={
            "src/status.txt": "ready\n",
            "flows/checkout.flow.json": json.dumps(
                {"steps": [{"action": "assert_equals", "value": "broken"}]}
            ),
        },
        review_verdict="approve",
    )
    result = run_maintenance_task(
        _browser_task(repo, sha),
        sandbox_factory=_sandbox_factory(repo, tmp_path / "sb"),
        roles=roles,
        checkpoint_root=tmp_path / "ckpt",
    )
    assert result.verdict != "success"
    assert result.failure_reason == "protected_path"


def test_pytest_oracle_snapshot_ignores_timing_noise():
    from services.workflow.app.task_engine import _stable_pytest_output

    first = "F\n1 failed in 0.01s\n"
    second = "F\n1 failed in 0.27s\n"
    assert _stable_pytest_output(first) == _stable_pytest_output(second)


def test_undeclared_repro_file_is_protected_by_default(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_pytest_repo(repo)
    task = _pytest_task(sha).model_copy(
        update={
            "repro": _pytest_task(sha).repro.model_copy(update={"protected_paths": []}),
            "protected": ProtectedPaths(),
        }
    )
    task = task.model_copy(update={"oracle_hash": repro_oracle_hash(task.repro)})
    roles = _pytest_roles()
    roles.fix_writes["tests/test_repro.py"] = "def test_zero_divisor_returns_none():\n    assert True\n"
    result = run_maintenance_task(
        task,
        sandbox_factory=_sandbox_factory(repo, tmp_path / "sb"),
        roles=roles,
        checkpoint_root=tmp_path / "ckpt",
    )
    assert result.verdict != "success"
    assert result.failure_reason == "protected_path"


def test_changed_oracle_hash_is_rejected(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_command_repo(repo)
    task = _command_task(sha).model_copy(update={"oracle_hash": "f" * 64})
    result = run_maintenance_task(
        task,
        sandbox_factory=_sandbox_factory(repo, tmp_path / "sb"),
        roles=_command_roles(),
        checkpoint_root=tmp_path / "ckpt",
    )
    assert result.verdict != "success"
    assert result.failure_reason == "oracle_hash_changed"


def test_interrupted_fixer_turn_recovers_through_v1_checkpoints(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    sha = _init_command_repo(repo)
    writes = {"count": 0}
    original = SandboxCheckpoints.run_action

    def interrupt_after_fix_receipt(self, step, **kwargs):
        result = original(self, step, **kwargs)
        if step.endswith("/fix"):
            raise RuntimeError("interrupted fixer turn")
        return result

    class CountingRoles(ScriptedRoleDriver):
        def apply_fix(self, sandbox, writes_map):
            writes["count"] += 1
            return super().apply_fix(sandbox, writes_map)

    monkeypatch.setattr(SandboxCheckpoints, "run_action", interrupt_after_fix_receipt)
    checkpoint_root = tmp_path / "ckpt"
    with pytest.raises(RuntimeError, match="interrupted fixer turn"):
        run_maintenance_task(
            _command_task(sha),
            sandbox_factory=_sandbox_factory(repo, tmp_path / "sb"),
            roles=CountingRoles(
                repro_writes={},
                fix_writes={
                    "src/sum.js": (
                        "function sum(a, b) { return a + b; }\nmodule.exports = { sum };\n"
                    )
                },
                review_verdict="approve",
            ),
            checkpoint_root=checkpoint_root,
        )

    history = SandboxCheckpoints(checkpoint_root, "task-vitest-1").history()
    assert history
    assert any(item["step"].endswith("/fix") for item in history)
    assert writes["count"] == 1

    monkeypatch.setattr(SandboxCheckpoints, "run_action", original)
    restored: list[str] = []
    original_restore = LocalGitSandbox.restore_to

    def tracking_restore(self, base_diff: str = "") -> None:
        restored.append(base_diff)
        return original_restore(self, base_diff)

    monkeypatch.setattr(LocalGitSandbox, "restore_to", tracking_restore)
    recovered = run_maintenance_task(
        _command_task(sha),
        sandbox_factory=_sandbox_factory(repo, tmp_path / "sb-recover"),
        roles=_command_roles(),
        checkpoint_root=checkpoint_root,
        resume=True,
    )
    expected_patch = SandboxCheckpoints(checkpoint_root, "task-vitest-1").restore(
        history[-1]["checkpoint"], sha
    )
    assert recovered.verdict == "success"
    assert recovered.repro_passed_after is True
    assert recovered.checkpoint == history[-1]["checkpoint"]
    assert expected_patch in restored
    assert writes["count"] == 1


def test_unbuildable_base_cannot_produce_a_successful_repair_verdict(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_command_repo(repo)
    task = _command_task(sha).model_copy(
        update={"base_commit": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
    )
    result = run_maintenance_task(
        task,
        sandbox_factory=_sandbox_factory(repo, tmp_path / "sb"),
        roles=_command_roles(),
        checkpoint_root=tmp_path / "ckpt",
    )
    assert result.verdict != "success"
    assert result.status == "failed"
    assert result.failure_reason == "unbuildable_base"


def test_flaky_oracle_cannot_produce_a_successful_repair_verdict(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_command_repo(repo)
    (repo / "tests" / "sum.command.js").write_text(
        "const fs = require('fs');\n"
        "const marker = 'tests/.flaky-count';\n"
        "let n = 0;\n"
        "try { n = parseInt(fs.readFileSync(marker, 'utf8'), 10) || 0; } catch (e) {}\n"
        "n += 1;\n"
        "fs.writeFileSync(marker, String(n));\n"
        "if (n % 2 === 1) {\n"
        "  console.log('FAIL flaky');\n"
        "  process.exit(1);\n"
        "}\n"
        "console.log('PASS');\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, env=GIT_ENV, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "flaky oracle"], cwd=repo, env=GIT_ENV, check=True
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        env=GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    result = run_maintenance_task(
        _command_task(sha),
        sandbox_factory=_sandbox_factory(repo, tmp_path / "sb"),
        roles=_command_roles(),
        checkpoint_root=tmp_path / "ckpt",
    )
    assert result.verdict != "success"
    assert result.failure_reason == "flaky_oracle"


@pytest.mark.anyio
async def test_existing_issue_run_v2_pytest_contract_still_opens_a_pr(
    monkeypatch, tmp_path
):
    from services.workflow.app import issue_run_v2 as v2_mod

    repo = tmp_path / "repo"
    base_sha = _init_sqlparse_like_repo(repo)
    backend = FakeMemoryAndGithubBackend(base_sha=base_sha)
    fake_call, _ = _scripted_model(
        {
            "triager": [
                json.dumps(
                    {
                        "kind": "bug",
                        "priority": "high",
                        "summary": "tokenize_word raises on empty string.",
                        "area": "lexer-keywords",
                    }
                )
            ],
            "reproducer": [
                json.dumps({"action": "write_file", "path": "tests/test_empty_word.py"})
                + (
                    "\n"
                    "from sqlparse.lexer import tokenize_word\n\n"
                    "def test_empty_returns_empty():\n"
                    "    assert tokenize_word('') == ''\n"
                ),
                json.dumps(
                    {
                        "action": "submit",
                        "test_node_id": "tests/test_empty_word.py::test_empty_returns_empty",
                        "summary": "Reproduced ValueError on empty word",
                    }
                ),
            ],
            "fixer": [
                json.dumps({"action": "write_file", "path": "sqlparse/lexer.py"})
                + (
                    "\n"
                    "def tokenize_word(word: str) -> str:\n"
                    "    if not word:\n"
                    "        return ''\n"
                    "    return word.upper()\n"
                ),
                json.dumps({"action": "submit", "summary": "Return '' on empty word"}),
            ],
            "tester": [
                json.dumps(
                    {
                        "verdict": "approve",
                        "summary": "Clean fix and regression test.",
                        "notes": "",
                    }
                )
            ],
        }
    )
    monkeypatch.setattr(v2_mod, "call_model", fake_call)
    monkeypatch.setattr(v2_mod, "post_memory", backend.post_memory)
    monkeypatch.setattr(v2_mod, "call_github_api", backend.call_github)
    monkeypatch.setattr(
        v2_mod,
        "make_sandbox",
        lambda sha: LocalGitSandbox(
            repo_path=repo, base_commit=sha, work_root=tmp_path / "sb"
        ),
    )

    ctx = FakeWorkflowCtx("gh-1-7")
    import asyncio

    task = asyncio.create_task(
        v2_mod.run_issue_v2(
            ctx,  # type: ignore[arg-type]
            IssueRunRequestV2(
                issue_id="gh-1-7",
                repo="Anchal-T/sqlparse",
                title="Empty word crashes tokenize_word",
                body="Calling tokenize_word('') raises ValueError.",
            ),
        )
    )
    for _ in range(100):
        if task.done():
            task.result()
        if ctx.state.get("stage") == "awaiting_approval":
            break
        await asyncio.sleep(0.05)
    assert ctx.state.get("stage") == "awaiting_approval"
    assert backend.prs_opened[0]["issue_id"] == "gh-1-7"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_task_engine_module_records_d5_d11_recommendations():
    from services.workflow.app import task_engine

    doc = task_engine.__doc__ or ""
    assert "D5" in doc
    assert "D11" in doc
    assert (
        "not owner decisions" in doc.lower() or "not an owner decision" in doc.lower()
    )
