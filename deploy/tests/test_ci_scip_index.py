"""deploy/ci/scip-index/scip-index.sh builds SCIP indexes on GitHub and publishes them.

The script runs in the fork's GitHub Actions. It cannot be run on GitHub from here, so
these tests run the real script, in a real git repository, against stand-in `gh`,
`scip-python` and `scip` programs that record what they are asked to do. What this does
not prove: GitHub's side (permissions, the runner image, the real release API). That is
covered by the pull request's dry run and the first manual run, see the vault note.
"""

import gzip
import json
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "scip-index" / "scip-index.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(
    BASH is None or shutil.which("git") is None or shutil.which("jq") is None,
    reason="needs bash, git and jq",
)

ZERO = "0" * 40


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo, name, text, message):
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


FAKE_SCIP_PYTHON = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
log = Path(os.environ["FAKE_LOG"])
args = sys.argv[1:]
cwd = Path(args[args.index("--cwd") + 1])
out = Path(args[args.index("--output") + 1])
# what the tool would see: the files of the commit that is checked out there
with log.open("a") as f:
    f.write(json.dumps({"tool": "scip-python", "args": args,
        "has_module": (cwd / "module.py").exists(),
        "module": (cwd / "module.py").read_text() if (cwd / "module.py").exists() else None}) + "\n")
if os.environ.get("FAKE_FAIL_ON") and (cwd / "module.py").exists() and os.environ["FAKE_FAIL_ON"] in (cwd / "module.py").read_text():
    sys.stderr.write("scip-python crashed\n"); sys.exit(3)
out.write_text((cwd / "module.py").read_text() if (cwd / "module.py").exists() else "")
"""

FAKE_SCIP = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
src = Path(args[-1]).read_text()
if os.environ.get("FAKE_SCIP_BAD_JSON"):
    sys.stdout.write("{not json"); sys.exit(0)
sys.stdout.write(json.dumps({"metadata": {"project_root": "file:///runner/work"},
                             "documents": [{"relative_path": "module.py", "occurrences": [],
                                            "source": src}]}))
"""

# Records every call. Release assets live in $FAKE_STATE/assets.json, a list of
# {id, name, created_at}. A release exists when $FAKE_STATE/release exists.
FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state = Path(os.environ["FAKE_STATE"]); log = Path(os.environ["FAKE_LOG"])
args = sys.argv[1:]
with log.open("a") as f:
    f.write(json.dumps({"tool": "gh", "args": args}) + "\n")
assets_file = state / "assets.json"
assets = json.loads(assets_file.read_text()) if assets_file.exists() else []
def save(): assets_file.write_text(json.dumps(assets))
fail_on = os.environ.get("FAKE_GH_FAIL")
if fail_on and fail_on in " ".join(args):
    sys.stderr.write("gh: HTTP 502\n"); sys.exit(1)
if args[:1] == ["api"] and any("releases/tags/" in a for a in args):
    if not (state / "release").exists():
        sys.stderr.write("gh: Not Found (HTTP 404)\n"); sys.exit(1)
    print("4242"); sys.exit(0)
if args[:1] == ["api"] and any(a.startswith("repos/") and "/assets" in a for a in args):
    for a in sorted(assets, key=lambda x: x["created_at"]):
        print("\t".join([str(a["id"]), a["name"], a["created_at"]]))
    sys.exit(0)
if args[:2] == ["release", "create"]:
    (state / "release").write_text(" ".join(args)); sys.exit(0)
if args[:2] == ["release", "upload"]:
    files = [a for a in args[3:] if not a.startswith("-") and Path(a).is_file()]
    if not files:
        sys.stderr.write("fake gh: upload without a file\n"); sys.exit(98)
    for path in files:
        n = 1000 + len(assets) + sum(1 for _ in (state / "uploaded").glob("*")) if (state / "uploaded").exists() else 1000 + len(assets)
        name = Path(path).name
        assets[:] = [a for a in assets if a["name"] != name]
        assets.append({"id": n, "name": name, "created_at": f"2026-01-01T00:{(n - 1000) // 60 % 60:02d}:{(n - 1000) % 60:02d}Z"})
        (state / "uploaded").mkdir(exist_ok=True)
        (state / "uploaded" / name).write_bytes(Path(path).read_bytes())
    save(); sys.exit(0)
if args[:2] == ["release", "delete-asset"]:
    assets[:] = [a for a in assets if a["name"] != args[3]]; save(); sys.exit(0)
sys.stderr.write("fake gh: unexpected call " + repr(args) + "\n"); sys.exit(99)
"""


@pytest.fixture
def world(tmp_path):
    """A git repo, fake tools on PATH, a clean state directory, and a runner."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _git(repo, "branch", "-M", "master")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("scip-python", FAKE_SCIP_PYTHON),
        ("scip", FAKE_SCIP),
        ("gh", FAKE_GH),
    ):
        path = bin_dir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    state = tmp_path / "state"
    state.mkdir()
    log = tmp_path / "calls.jsonl"
    out = tmp_path / "out"

    class World:
        pass

    w = World()
    w.repo, w.state, w.log, w.out, w.tmp = repo, state, log, out, tmp_path

    def run(*, env=None, args=("run",)):
        full = {
            "PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "FAKE_STATE": str(state),
            "FAKE_LOG": str(log),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "REPO": "Anchal-T/sqlparse",
            "OUT_DIR": str(out),
            "PROJECT": "demo",
            **(env or {}),
        }
        return subprocess.run(
            [BASH, str(SCRIPT), *args],
            cwd=repo,
            env=full,
            capture_output=True,
            text=True,
            check=False,
        )

    def calls(tool=None):
        if not log.exists():
            return []
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        return [r for r in rows if tool is None or r["tool"] == tool]

    def published():
        path = state / "assets.json"
        return (
            sorted(a["name"] for a in json.loads(path.read_text()))
            if path.exists()
            else []
        )

    def have_release():
        (state / "release").write_text("exists")

    w.run, w.calls, w.published, w.have_release = run, calls, published, have_release
    return w


def _history(repo, n=3):
    shas = []
    for i in range(n):
        shas.append(_commit(repo, "module.py", f"def f():\n    return {i}\n", f"c{i}"))
    return shas


def test_the_script_exists_and_is_executable_bash():
    assert SCRIPT.is_file()
    assert SCRIPT.read_text().startswith("#!/usr/bin/env bash")
    assert SCRIPT.stat().st_mode & stat.S_IXUSR


def test_it_builds_and_publishes_each_new_commit_with_the_same_flags_as_the_service(
    world,
):
    a, b, c = _history(world.repo)

    result = world.run(env={"BEFORE": a, "AFTER": c})

    assert result.returncode == 0, result.stderr
    assert world.published() == sorted(f"{s}.json.gz" for s in (a, b, c))
    flags = world.calls("scip-python")[0]["args"]
    assert flags[0] == "index"
    assert flags[flags.index("--project-name") + 1] == "demo"
    assert flags[flags.index("--project-version") + 1] == "0"
    assert "--quiet" in flags


def test_the_index_of_each_commit_is_built_from_that_commits_files(world):
    a, b, c = _history(world.repo)

    world.run(env={"BEFORE": a, "AFTER": c})

    seen = {
        call["module"].split("return ")[1].strip()
        for call in world.calls("scip-python")
    }
    assert seen == {"0", "1", "2"}, "a worktree of every commit, not just the tip"
    uploaded = world.state / "uploaded"
    body = json.loads(gzip.decompress((uploaded / f"{b}.json.gz").read_bytes()))
    assert "return 1" in body["documents"][0]["source"]


def test_a_published_file_is_valid_gzip_json_with_documents(world):
    _a, b = _history(world.repo, 2)

    world.run(env={"AFTER": b, "RECENT": "1"})

    raw = (world.state / "uploaded" / f"{b}.json.gz").read_bytes()
    data = json.loads(gzip.decompress(raw))
    assert isinstance(data["documents"], list)


def test_the_parent_a_push_would_diff_against_is_published_too(world):
    _a, b, c = _history(world.repo)

    result = world.run(env={"BEFORE": b, "AFTER": c})

    assert result.returncode == 0, result.stderr
    assert world.published() == sorted(f"{s}.json.gz" for s in (b, c)), (
        "the commit plus its parent b, because the service loads both"
    )


def test_a_commit_that_is_already_published_is_not_built_again(world):
    a, b, c = _history(world.repo)
    world.run(env={"BEFORE": a, "AFTER": b})
    built_before = len(world.calls("scip-python"))

    world.run(env={"BEFORE": b, "AFTER": c})

    assert len(world.calls("scip-python")) == built_before + 1, "only c is new"
    assert world.published() == sorted(f"{s}.json.gz" for s in (a, b, c))


def test_a_second_identical_run_does_nothing(world):
    a, _b, c = _history(world.repo)
    world.run(env={"BEFORE": a, "AFTER": c})
    built = len(world.calls("scip-python"))
    uploads = [x for x in world.calls("gh") if x["args"][:2] == ["release", "upload"]]

    again = world.run(env={"BEFORE": a, "AFTER": c})

    assert again.returncode == 0
    assert len(world.calls("scip-python")) == built
    assert [
        x for x in world.calls("gh") if x["args"][:2] == ["release", "upload"]
    ] == uploads


def test_the_release_is_created_once_as_a_prerelease_that_is_not_latest(world):
    a, _b, c = _history(world.repo)

    world.run(env={"BEFORE": a, "AFTER": c})
    world.run(env={"BEFORE": c, "AFTER": c, "RECENT": "1"})

    creates = [
        x["args"] for x in world.calls("gh") if x["args"][:2] == ["release", "create"]
    ]
    assert len(creates) == 1
    create = creates[0]
    assert create[2] == "scip-indexes"
    assert "--prerelease" in create
    assert "--latest=false" in create
    assert create[create.index("--target") + 1] == c
    assert create[create.index("--repo") + 1] == "Anchal-T/sqlparse"


def test_an_existing_release_is_reused(world):
    a, _b, c = _history(world.repo)
    world.have_release()

    world.run(env={"BEFORE": a, "AFTER": c})

    assert not [x for x in world.calls("gh") if x["args"][:2] == ["release", "create"]]


def test_a_new_branch_or_manual_run_indexes_the_most_recent_commits(world):
    a, b, c = _history(world.repo)

    world.run(env={"BEFORE": ZERO, "AFTER": c, "RECENT": "2"})

    assert world.published() == sorted(f"{s}.json.gz" for s in (a, b, c)), (
        "the last 2 plus the parent of the oldest"
    )


def test_recent_defaults_to_one_commit_plus_its_parent(world):
    _a, b, c = _history(world.repo)

    world.run(env={"AFTER": c})

    assert world.published() == sorted(f"{s}.json.gz" for s in (b, c))


def test_a_before_commit_that_is_not_in_this_clone_falls_back_to_recent(world):
    _a, b, c = _history(world.repo)

    result = world.run(env={"BEFORE": "f" * 40, "AFTER": c, "RECENT": "1"})

    assert result.returncode == 0, result.stderr
    assert world.published() == sorted(f"{s}.json.gz" for s in (b, c))


def test_a_merge_publishes_both_of_its_parents(world):
    root = _commit(world.repo, "module.py", "def f():\n    return 0\n", "root")
    main = _commit(world.repo, "module.py", "def f():\n    return 1\n", "main")
    _git(world.repo, "switch", "--quiet", "-c", "feature", root)
    side = _commit(world.repo, "other.py", "x = 1\n", "side")
    _git(world.repo, "switch", "--quiet", "master")
    _git(world.repo, "merge", "--quiet", "--no-ff", "feature", "-m", "merge")
    merge = _git(world.repo, "rev-parse", "HEAD")

    world.run(env={"BEFORE": main, "AFTER": merge})

    published = world.published()
    for sha in (main, side, merge):
        assert f"{sha}.json.gz" in published, sha


def test_a_big_push_is_capped_and_the_newest_commits_win(world):
    shas = _history(world.repo, 6)

    result = world.run(
        env={"BEFORE": ZERO, "AFTER": shas[-1], "RECENT": "6", "MAX_COMMITS": "2"}
    )

    assert result.returncode == 0, result.stderr
    assert world.published() == sorted(f"{s}.json.gz" for s in shas[-2:])
    assert "::warning::" in result.stdout and "MAX_COMMITS" in result.stdout


def test_a_commit_that_fails_to_build_does_not_stop_the_others_but_fails_the_run(
    world,
):
    a = _commit(world.repo, "module.py", "def f():\n    return 'ok1'\n", "a")
    b = _commit(world.repo, "module.py", "def f():\n    return 'BOOM'\n", "b")
    c = _commit(world.repo, "module.py", "def f():\n    return 'ok2'\n", "c")

    result = world.run(env={"BEFORE": a, "AFTER": c, "FAKE_FAIL_ON": "BOOM"})

    assert result.returncode == 1
    assert world.published() == sorted(f"{s}.json.gz" for s in (a, c))
    assert "::error::" in result.stdout and b[:12] in result.stdout


def test_output_that_is_not_json_is_never_published(world):
    _a, b = _history(world.repo, 2)

    result = world.run(env={"AFTER": b, "RECENT": "1", "FAKE_SCIP_BAD_JSON": "1"})

    assert result.returncode == 1
    assert world.published() == []


def test_a_failed_upload_fails_the_run_and_is_reported(world):
    _a, b = _history(world.repo, 2)

    result = world.run(
        env={"AFTER": b, "RECENT": "1", "FAKE_GH_FAIL": "release upload"}
    )

    assert result.returncode == 1
    assert "::error::" in result.stdout
    assert world.published() == []


def test_worktrees_are_removed_even_when_a_build_fails(world):
    a = _commit(world.repo, "module.py", "def f():\n    return 'BOOM'\n", "a")

    world.run(env={"AFTER": a, "FAKE_FAIL_ON": "BOOM"})

    assert _git(world.repo, "worktree", "list").count("\n") == 0, (
        "only the main worktree"
    )


def test_dry_run_builds_and_validates_but_publishes_nothing_and_never_calls_gh(world):
    _a, b = _history(world.repo, 2)

    result = world.run(env={"AFTER": b, "RECENT": "1", "DRY_RUN": "1"})

    assert result.returncode == 0, result.stderr
    assert world.calls("gh") == []
    assert world.published() == []
    produced = sorted(p.name for p in world.out.glob("*.json.gz"))
    assert f"{b}.json.gz" in produced
    json.loads(gzip.decompress((world.out / f"{b}.json.gz").read_bytes()))


def test_dry_run_still_fails_when_a_build_fails(world):
    a = _commit(world.repo, "module.py", "def f():\n    return 'BOOM'\n", "a")

    result = world.run(env={"AFTER": a, "DRY_RUN": "1", "FAKE_FAIL_ON": "BOOM"})

    assert result.returncode == 1


def test_the_oldest_assets_are_pruned_to_stay_under_the_cap(world):
    shas = _history(world.repo, 3)
    world.have_release()
    old = [
        {
            "id": i,
            "name": f"{str(i) * 40}.json.gz",
            "created_at": f"2025-01-01T00:00:0{i}Z",
        }
        for i in range(1, 5)
    ]
    (world.state / "assets.json").write_text(json.dumps(old))

    result = world.run(env={"BEFORE": shas[1], "AFTER": shas[2], "MAX_ASSETS": "4"})

    assert result.returncode == 0, result.stderr
    names = world.published()
    assert len(names) == 4, names
    assert f"{shas[2]}.json.gz" in names and f"{shas[1]}.json.gz" in names
    assert f"{'1' * 40}.json.gz" not in names, "the oldest went first"
    deletes = [
        x["args"]
        for x in world.calls("gh")
        if x["args"][:2] == ["release", "delete-asset"]
    ]
    assert deletes and all("--yes" in d for d in deletes)


def test_assets_uploaded_in_this_run_are_never_pruned(world):
    shas = _history(world.repo, 3)
    world.have_release()

    result = world.run(
        env={"BEFORE": ZERO, "AFTER": shas[2], "RECENT": "3", "MAX_ASSETS": "1"}
    )

    assert result.returncode == 0, result.stderr
    assert len(world.published()) == 3, "never delete what was just published"
    assert "::warning::" in result.stdout


@pytest.mark.parametrize(
    "env",
    [
        {"RECENT": "0"},
        {"RECENT": "abc"},
        {"RECENT": "1; rm -rf /"},
        {"MAX_COMMITS": "0"},
        {"MAX_COMMITS": "9999"},
        {"MAX_ASSETS": "1000"},
        {"MAX_ASSETS": "x"},
        {"AFTER": "not-a-sha"},
        {"AFTER": "$(touch pwned)"},
        {"TAG": "../etc"},
        {"TAG": "a b"},
        {"REPO": "no-slash"},
        {"REPO": "a/b; touch pwned"},
        {"PROJECT": ""},
        {"DRY_RUN": "yes"},
    ],
)
def test_bad_input_is_refused_with_exit_2_before_anything_runs(world, env):
    _history(world.repo, 2)

    result = world.run(env=env)

    assert result.returncode == 2, (result.stdout, result.stderr)
    assert world.calls() == []
    assert not (world.repo / "pwned").exists()


def test_after_may_be_a_branch_name_but_is_resolved_to_a_full_sha(world):
    _a, b = _history(world.repo, 2)

    result = world.run(env={"AFTER": "master", "RECENT": "1"})

    assert result.returncode == 0, result.stderr
    assert f"{b}.json.gz" in world.published()


def test_a_summary_is_written_when_github_provides_one(world):
    _a, b = _history(world.repo, 2)
    summary = world.tmp / "summary.md"

    world.run(env={"AFTER": b, "RECENT": "1", "GITHUB_STEP_SUMMARY": str(summary)})

    text = summary.read_text()
    assert b[:12] in text and "published" in text.lower()


def test_unknown_commands_are_refused(world):
    result = world.run(args=("frobnicate",))

    assert result.returncode == 2
    assert re.search(r"usage", result.stderr, re.IGNORECASE)


def test_nothing_in_the_script_prints_the_token(world):
    _a, b = _history(world.repo, 2)

    result = world.run(
        env={"AFTER": b, "RECENT": "1", "GH_TOKEN": "ghs_SECRETSECRETSECRET1234567890"}
    )

    assert "SECRETSECRET" not in result.stdout + result.stderr
    assert "SECRETSECRET" not in world.log.read_text()


def test_an_upload_replaces_an_asset_of_the_same_name(world):
    _a, b = _history(world.repo, 2)

    world.run(env={"AFTER": b, "RECENT": "1"})

    uploads = [
        x["args"] for x in world.calls("gh") if x["args"][:2] == ["release", "upload"]
    ]
    assert uploads and all("--clobber" in u for u in uploads)


ROOT = Path(__file__).resolve().parents[2]


def _pinned(script_text, name):
    return re.search(rf'^{name}="([^"]+)"', script_text, re.MULTILINE).group(1)


@pytest.mark.parametrize(
    "dockerfile", ["services/memory/Dockerfile", "deploy/runner/Dockerfile"]
)
def test_the_tools_installed_in_ci_are_the_versions_the_service_image_uses(dockerfile):
    script = SCRIPT.read_text(encoding="utf-8")
    image = (ROOT / dockerfile).read_text(encoding="utf-8")

    assert f"@sourcegraph/scip-python@{_pinned(script, 'SCIP_PYTHON_VERSION')}" in image
    assert f"/releases/download/v{_pinned(script, 'SCIP_VERSION')}/" in image


def test_the_scip_download_is_checked_against_a_pinned_checksum():
    script = SCRIPT.read_text(encoding="utf-8")

    assert re.fullmatch(r"[0-9a-f]{64}", _pinned(script, "SCIP_SHA256_LINUX_AMD64"))
    assert "sha256sum --check --strict" in script


def test_a_push_and_the_recent_window_are_both_covered(world):
    """A replaced run leaves a gap that the next run's window must fill."""
    shas = _history(world.repo, 6)

    world.run(env={"BEFORE": shas[4], "AFTER": shas[5], "RECENT": "3"})

    assert world.published() == sorted(f"{s}.json.gz" for s in shas[2:])


def test_a_push_bigger_than_the_window_is_still_fully_covered(world):
    shas = _history(world.repo, 6)

    world.run(env={"BEFORE": shas[0], "AFTER": shas[5], "RECENT": "2"})

    assert world.published() == sorted(f"{s}.json.gz" for s in shas)


def test_the_tip_survives_the_cap_when_history_has_a_merge(world):
    root = _commit(world.repo, "module.py", "def f():\n    return 0\n", "root")
    _commit(world.repo, "module.py", "def f():\n    return 1\n", "main")
    _git(world.repo, "switch", "--quiet", "-c", "feature", root)
    _commit(world.repo, "other.py", "x = 1\n", "side")
    _git(world.repo, "switch", "--quiet", "master")
    _git(world.repo, "merge", "--quiet", "--no-ff", "feature", "-m", "merge")
    merge = _git(world.repo, "rev-parse", "HEAD")

    world.run(env={"BEFORE": ZERO, "AFTER": merge, "RECENT": "10", "MAX_COMMITS": "1"})

    assert world.published() == [f"{merge}.json.gz"]


def test_the_scratch_files_are_not_left_in_a_shared_directory(world):
    _a, b = _history(world.repo, 2)
    before = set(Path("/tmp").glob("scip-index*"))

    world.run(env={"AFTER": b, "RECENT": "1"})

    assert set(Path("/tmp").glob("scip-index*")) == before


def test_a_missing_tool_is_reported_before_anything_is_built(world, tmp_path):
    """The Docker check found the script failing late without jq; say so up front."""
    _a, b = _history(world.repo, 2)
    only_git_and_gzip = tmp_path / "no-jq"
    only_git_and_gzip.mkdir()
    for tool in ("git", "gzip"):
        (only_git_and_gzip / tool).symlink_to(shutil.which(tool))

    result = world.run(env={"AFTER": b, "PATH": str(only_git_and_gzip)})

    assert result.returncode == 1
    assert "missing tool: jq" in result.stderr
    assert world.calls() == []
