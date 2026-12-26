"""The GitHub Actions workflow that runs scip-index.sh in the sqlparse fork.

A workflow cannot be run from here, so these tests pin down the properties that matter
and that a careless edit would break: a pull request never gets a write token, every
action is pinned to a commit, nothing untrusted is spliced into a shell command, and the
tool versions match the service image.
"""

import re
from pathlib import Path

import pytest
import yaml

CI = Path(__file__).resolve().parents[1] / "ci" / "scip-index"
WORKFLOW = CI / "scip-index.yml"
SCRIPT_IN_FORK = ".github/scripts/scip-index.sh"
WORKFLOW_IN_FORK = ".github/workflows/scip-index.yml"


@pytest.fixture(scope="module")
def doc():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps(doc):
    for name, job in doc["jobs"].items():
        for step in job["steps"]:
            yield name, step


def _on(doc):
    # PyYAML reads the bare key `on` as the boolean True (YAML 1.1).
    return doc.get("on", doc.get(True))


def test_the_triggers_are_a_push_to_master_a_manual_run_and_a_dry_run_on_changes(doc):
    triggers = _on(doc)

    assert triggers["push"] == {"branches": ["master"]}
    assert set(triggers["workflow_dispatch"]["inputs"]) == {
        "ref",
        "recent",
        "max_commits",
    }
    assert set(triggers["pull_request"]["paths"]) == {
        WORKFLOW_IN_FORK,
        SCRIPT_IN_FORK,
    }


def test_nothing_has_permissions_by_default_and_each_job_asks_for_the_least(doc):
    assert doc["permissions"] == {}
    assert doc["jobs"]["dry-run"]["permissions"] == {"contents": "read"}
    assert doc["jobs"]["publish"]["permissions"] == {"contents": "write"}


def test_a_pull_request_only_ever_runs_the_dry_run_and_never_publishes(doc):
    dry, publish = doc["jobs"]["dry-run"], doc["jobs"]["publish"]

    assert dry["if"] == "github.event_name == 'pull_request'"
    assert publish["if"] == "github.event_name != 'pull_request'"
    env = {k: v for _, s in _steps(doc) for k, v in (s.get("env") or {}).items()}
    dry_env = {k: v for s in dry["steps"] for k, v in (s.get("env") or {}).items()}
    assert dry_env["DRY_RUN"] == "1"
    assert "GH_TOKEN" not in dry_env, "the dry run must not even be handed a token"
    assert "GH_TOKEN" in env


def test_the_publish_job_hands_the_token_to_the_script_and_nothing_else(doc):
    publish_env = {
        k: v for s in doc["jobs"]["publish"]["steps"] for k, v in (s.get("env") or {}).items()
    }

    assert publish_env["GH_TOKEN"] == "${{ github.token }}"
    assert publish_env.get("DRY_RUN", "0") == "0"


def test_every_action_is_pinned_to_a_full_commit(doc):
    uses = [s["uses"] for _, s in _steps(doc) if "uses" in s]

    assert uses
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref
    raw = WORKFLOW.read_text(encoding="utf-8")
    for line in raw.splitlines():
        if "uses:" in line:
            assert re.search(r"#\s*v\d", line), f"say which version the pin is: {line}"


def test_no_shell_command_contains_a_github_expression(doc):
    """`${{ }}` inside `run:` is how untrusted text (branch names, inputs) becomes code."""
    for job, step in _steps(doc):
        if "run" in step:
            assert "${{" not in step["run"], (job, step["run"])


def test_dynamic_values_reach_the_script_only_through_environment_variables(doc):
    for _, step in _steps(doc):
        if "run" in step and SCRIPT_IN_FORK in step["run"]:
            assert step["run"].strip().startswith(f"bash {SCRIPT_IN_FORK} ")


def test_the_checkout_has_full_history_and_does_not_keep_credentials(doc):
    for _, step in _steps(doc):
        if step.get("uses", "").startswith("actions/checkout@"):
            assert step["with"]["fetch-depth"] == 0, "parents of each commit are needed"
            assert step["with"]["persist-credentials"] is False


def test_the_pull_request_dry_run_checks_out_the_pull_requests_own_commit(doc):
    checkout = next(
        s for s in doc["jobs"]["dry-run"]["steps"] if "checkout" in s.get("uses", "")
    )

    assert checkout["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"


def test_both_jobs_have_a_timeout(doc):
    for name in ("dry-run", "publish"):
        assert 5 <= doc["jobs"][name]["timeout-minutes"] <= 90


def test_the_runner_image_is_pinned_not_latest(doc):
    for job in doc["jobs"].values():
        assert job["runs-on"] == "ubuntu-24.04"


def test_node_and_python_match_the_service_image(doc):
    with_ = {
        s["uses"].split("@")[0]: s["with"]
        for _, s in _steps(doc)
        if s.get("uses", "").startswith(("actions/setup-node@", "actions/setup-python@"))
    }

    assert with_["actions/setup-node"]["node-version"].startswith("18."), (
        "the service image runs Node 18"
    )
    assert with_["actions/setup-python"]["python-version"] == "3.12"


def test_runs_that_publish_cannot_overlap(doc):
    concurrency = doc["concurrency"]

    assert "publish" in concurrency["group"]
    assert concurrency["cancel-in-progress"] is False


def test_a_push_looks_back_over_a_window_so_a_replaced_run_leaves_no_gap(doc):
    """GitHub keeps one pending run per concurrency group, so a run can be replaced.

    The script skips what is already published, so every run just looks back over the
    last few commits instead of trusting the push's `before` commit.
    """
    publish_env = {
        k: v for s in doc["jobs"]["publish"]["steps"] for k, v in (s.get("env") or {}).items()
    }

    assert "BEFORE" not in publish_env
    assert re.search(r"\|\|\s*'(\d+)'", publish_env["RECENT"])
    window = int(re.search(r"\|\|\s*'(\d+)'", publish_env["RECENT"]).group(1))
    assert 5 <= window <= 25


def test_the_workflow_only_calls_the_script_it_ships_with(doc):
    calls = {
        m
        for _, s in _steps(doc)
        for m in re.findall(r"\.github/scripts/[\w.-]+", s.get("run", ""))
    }

    assert calls == {SCRIPT_IN_FORK}
    assert (CI / Path(SCRIPT_IN_FORK).name).is_file()


def test_the_workflow_tells_the_reader_where_the_source_of_truth_is():
    head = WORKFLOW.read_text(encoding="utf-8").splitlines()[:6]

    assert any("deploy/ci/scip-index" in line for line in head)
