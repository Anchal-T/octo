import pytest

from services.workflow.app.maintain_loop import MaintainLoopError, run_fixture_maintain
from services.workflow.tests.test_v8a_maintenance_engine import (
    _init_pytest_repo,
    _pytest_roles,
    _pytest_task,
    _sandbox_factory,
)


def test_fixture_maintain_emits_local_draft_receipt_without_github_or_groq(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_pytest_repo(repo)
    receipt = run_fixture_maintain(
        _pytest_task(sha),
        sandbox_factory=_sandbox_factory(repo, tmp_path / "sb"),
        roles=_pytest_roles(),
        checkpoint_root=tmp_path / "ckpt",
        recorded_model={"source": "fixture", "live_groq": False, "pin": "none"},
    )
    assert receipt["verdict"] == "success"
    assert receipt["model_calls"] == 0
    assert receipt["github_writes"] == 0
    assert receipt["issue_id"] is None
    assert receipt["draft_pr"]["draft"] is True
    assert receipt["recorded_fixture"]["live_groq"] is False


def test_fixture_maintain_rejects_foreign_owner_before_any_write(tmp_path):
    repo = tmp_path / "repo"
    sha = _init_pytest_repo(repo)
    with pytest.raises(MaintainLoopError, match="allowlisted"):
        run_fixture_maintain(
            _pytest_task(sha),
            sandbox_factory=_sandbox_factory(repo, tmp_path / "sb"),
            roles=_pytest_roles(),
            checkpoint_root=tmp_path / "ckpt",
            write_owner="sissbruecker",
            write_repo="linkding",
        )
