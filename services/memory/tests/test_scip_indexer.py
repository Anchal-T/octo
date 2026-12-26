import subprocess
import sys
from datetime import datetime

import pytest

from services.memory.app.scip_indexer import ScipIndexer


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _indexer(tmp_path, scip_script):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "module.py").write_text("def example():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "module.py")
    _git(repo, "commit", "--quiet", "-m", "initial")
    sha = _git(repo, "rev-parse", "HEAD")

    calls = tmp_path / "calls.txt"
    indexer_script = tmp_path / "fake_scip_python.py"
    indexer_script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(calls)!r}).open('a').write('index\\n')\n"
        "args = sys.argv\n"
        "assert args[1] == 'index'\n"
        "assert args[args.index('--project-version') + 1] == '0'\n"
        "Path(args[args.index('--output') + 1]).write_bytes(b'fake-index')\n",
        encoding="utf-8",
    )
    printer_script = tmp_path / "fake_scip.py"
    printer_script.write_text(scip_script, encoding="utf-8")
    indexer = ScipIndexer(
        repo_path=repo,
        cache_dir=tmp_path / "cache",
        project_name="demo",
        scip_python_command=(sys.executable, str(indexer_script)),
        scip_command=(sys.executable, str(printer_script)),
    )
    return indexer, repo, sha, calls


def test_indexes_a_commit_once_and_loads_the_cached_definition(tmp_path):
    symbol = "scip-python python demo 0 `module`/example()."
    printer = (
        "import json\n"
        "print(json.dumps({'documents': [{'relative_path': 'module.py', 'occurrences': ["
        f"{{'range': [0, 4, 11], 'symbol': {symbol!r}, 'symbol_roles': 1}}"
        "]}]}))\n"
    )
    indexer, repo, sha, calls = _indexer(tmp_path, printer)

    first = indexer.load(sha)
    second = indexer.load(sha)

    assert first.sha == sha
    assert second.definitions_for(symbol) == first.definitions_for(symbol)
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1
    worktrees = [
        line.removeprefix("worktree ")
        for line in _git(repo, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]
    assert worktrees == [str(repo.resolve())]


def test_reuses_a_cached_index_for_a_commit_without_python_changes(tmp_path):
    symbol = "scip-python python demo 0 `module`/example()."
    printer = (
        "import json\n"
        "print(json.dumps({'documents': [{'relative_path': 'module.py', 'occurrences': ["
        f"{{'range': [0, 4, 11], 'symbol': {symbol!r}, 'symbol_roles': 1}}"
        "]}]}))\n"
    )
    indexer, repo, parent, calls = _indexer(tmp_path, printer)
    parent_index = indexer.load(parent)
    (repo / "README.md").write_text("docs\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "--quiet", "-m", "docs")
    child = _git(repo, "rev-parse", "HEAD")

    reused = indexer.reuse(parent, child)

    assert reused.sha == child
    assert reused.definitions_for(symbol) == parent_index.definitions_for(symbol)
    assert indexer.load(child) == reused
    assert len(calls.read_text(encoding="utf-8").splitlines()) == 1


def test_returns_git_committer_date_for_a_commit(tmp_path):
    indexer, repo, sha, _ = _indexer(tmp_path, "print('{}')\n")

    assert indexer.committer_date(sha) == datetime.fromisoformat(
        _git(repo, "show", "-s", "--format=%cI", sha)
    )


def test_removes_temporary_worktree_when_scip_print_fails(tmp_path):
    indexer, repo, sha, _ = _indexer(tmp_path, "import sys\nsys.exit(1)\n")

    with pytest.raises(subprocess.CalledProcessError):
        indexer.index(sha)

    worktrees = [
        line.removeprefix("worktree ")
        for line in _git(repo, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    ]
    assert worktrees == [str(repo.resolve())]


def _recording_indexer(tmp_path, **kwargs):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "module.py").write_text("def example():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "module.py")
    _git(repo, "commit", "--quiet", "-m", "initial")
    sha = _git(repo, "rev-parse", "HEAD")
    seen = tmp_path / "node_options.txt"
    indexer_script = tmp_path / "env_scip_python.py"
    indexer_script.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(seen)!r}).write_text(os.environ.get('NODE_OPTIONS', '<unset>'))\n"
        "Path(sys.argv[sys.argv.index('--output') + 1]).write_bytes(b'fake-index')\n",
        encoding="utf-8",
    )
    printer_script = tmp_path / "fake_scip.py"
    printer_script.write_text("print('{\"documents\": []}')\n", encoding="utf-8")
    indexer = ScipIndexer(
        repo_path=repo,
        cache_dir=tmp_path / "cache",
        project_name="demo",
        scip_python_command=(sys.executable, str(indexer_script)),
        scip_command=(sys.executable, str(printer_script)),
        **kwargs,
    )
    return indexer, sha, seen


def test_node_heap_is_unlimited_unless_configured(tmp_path, monkeypatch):
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    indexer, sha, seen = _recording_indexer(tmp_path)

    indexer.index(sha)

    assert seen.read_text() == "<unset>"


def test_node_heap_cap_is_passed_to_scip_python_only(tmp_path, monkeypatch):
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    indexer, sha, seen = _recording_indexer(tmp_path, node_max_old_space_mb=320)

    indexer.index(sha)

    assert seen.read_text() == "--max-old-space-size=320"
    import os

    assert "NODE_OPTIONS" not in os.environ  # the parent process is untouched


def test_node_heap_cap_is_appended_to_existing_node_options(tmp_path, monkeypatch):
    monkeypatch.setenv("NODE_OPTIONS", "--no-warnings")
    indexer, sha, seen = _recording_indexer(tmp_path, node_max_old_space_mb=256)

    indexer.index(sha)

    assert seen.read_text() == "--no-warnings --max-old-space-size=256"


@pytest.mark.parametrize("bad", [0, -1, 63])
def test_node_heap_cap_must_leave_room_to_work(tmp_path, bad):
    with pytest.raises(ValueError, match="node_max_old_space_mb"):
        ScipIndexer(tmp_path, tmp_path / "cache", "demo", node_max_old_space_mb=bad)


def test_the_store_builds_its_indexer_with_the_configured_node_cap(tmp_path, monkeypatch):
    from services.memory.app.store import MemoryStore

    monkeypatch.setenv("SCIP_REPO_PATH", str(tmp_path))
    monkeypatch.setenv("SCIP_PROJECT_NAME", "demo")
    monkeypatch.setenv("SCIP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("SCIP_NODE_MAX_OLD_SPACE_MB", "384")

    assert MemoryStore().scip_indexer.node_max_old_space_mb == 384


def test_node_semi_space_cap_is_passed_with_the_heap_cap(tmp_path, monkeypatch):
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    indexer, sha, seen = _recording_indexer(
        tmp_path, node_max_old_space_mb=384, node_semi_space_mb=1
    )

    indexer.index(sha)

    assert seen.read_text() == "--max-old-space-size=384 --max-semi-space-size=1"


def test_node_semi_space_cap_works_without_a_heap_cap(tmp_path, monkeypatch):
    monkeypatch.delenv("NODE_OPTIONS", raising=False)
    indexer, sha, seen = _recording_indexer(tmp_path, node_semi_space_mb=2)

    indexer.index(sha)

    assert seen.read_text() == "--max-semi-space-size=2"


@pytest.mark.parametrize("bad", [0, -1, 129])
def test_node_semi_space_cap_must_be_sensible(tmp_path, bad):
    with pytest.raises(ValueError, match="node_semi_space_mb"):
        ScipIndexer(tmp_path, tmp_path / "cache", "demo", node_semi_space_mb=bad)


def test_the_store_passes_the_semi_space_setting_on(tmp_path, monkeypatch):
    from services.memory.app.store import MemoryStore

    monkeypatch.setenv("SCIP_REPO_PATH", str(tmp_path))
    monkeypatch.setenv("SCIP_PROJECT_NAME", "demo")
    monkeypatch.setenv("SCIP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("SCIP_NODE_SEMI_SPACE_MB", "1")

    assert MemoryStore().scip_indexer.node_semi_space_mb == 1


# --- cache_only: the running service reads cached indexes and never starts Node ---


def _cache_only_pair(tmp_path):
    """One warmed cache, plus a cache_only indexer over the same directory."""
    indexer, repo, sha, calls = _indexer(tmp_path, "print('{\"documents\": []}')\n")
    return indexer, repo, sha, calls


def _read_only_twin(indexer):
    return ScipIndexer(
        indexer.repo_path,
        indexer.cache_dir,
        indexer.project_name,
        scip_python_command=("/definitely/not/installed/scip-python",),
        scip_command=("/definitely/not/installed/scip",),
        cache_only=True,
    )


def test_cache_only_raises_on_a_miss_and_never_runs_scip_python(tmp_path):
    from services.memory.app.scip_indexer import IndexNotCached

    indexer, _repo, sha, calls = _cache_only_pair(tmp_path)

    with pytest.raises(IndexNotCached) as raised:
        _read_only_twin(indexer).index(sha)

    assert raised.value.sha == sha
    assert sha in str(raised.value)
    assert not calls.exists(), "scip-python must not have been started"
    assert not indexer.cache_path(sha).exists()


def test_a_cache_miss_is_a_file_not_found_so_existing_handlers_return_503(tmp_path):
    from services.memory.app.scip_indexer import IndexNotCached

    indexer, _repo, sha, _calls = _cache_only_pair(tmp_path)

    with pytest.raises(FileNotFoundError):
        _read_only_twin(indexer).load(sha)
    assert issubclass(IndexNotCached, FileNotFoundError)


def test_cache_only_serves_a_warm_cache_without_running_anything(tmp_path):
    indexer, _repo, sha, calls = _cache_only_pair(tmp_path)
    warmed = indexer.load(sha)
    assert len(calls.read_text().splitlines()) == 1

    served = _read_only_twin(indexer).load(sha)

    assert served.sha == warmed.sha
    assert len(calls.read_text().splitlines()) == 1


def test_cache_only_reuse_copies_a_cached_index_without_node(tmp_path):
    indexer, repo, sha, calls = _cache_only_pair(tmp_path)
    indexer.index(sha)
    (repo / "README.md").write_text("docs\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "--quiet", "-m", "docs")
    child = _git(repo, "rev-parse", "HEAD")

    reused = _read_only_twin(indexer).reuse(sha, child)

    assert reused.sha == child
    assert indexer.cache_path(child).is_file()
    assert len(calls.read_text().splitlines()) == 1


def test_cache_only_reuse_from_an_uncached_source_is_a_miss(tmp_path):
    from services.memory.app.scip_indexer import IndexNotCached

    indexer, repo, sha, calls = _cache_only_pair(tmp_path)
    (repo / "README.md").write_text("docs\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "--quiet", "-m", "docs")
    child = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(IndexNotCached):
        _read_only_twin(indexer).reuse(sha, child)

    assert not calls.exists()


def test_the_default_indexer_still_indexes_on_demand(tmp_path):
    indexer, _repo, sha, calls = _cache_only_pair(tmp_path)

    indexer.index(sha)

    assert len(calls.read_text().splitlines()) == 1


def test_the_store_builds_a_cache_only_indexer_from_the_setting(tmp_path, monkeypatch):
    from services.memory.app.store import MemoryStore

    monkeypatch.setenv("SCIP_REPO_PATH", str(tmp_path))
    monkeypatch.setenv("SCIP_PROJECT_NAME", "demo")
    monkeypatch.setenv("SCIP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("SCIP_INDEX_MODE", "cache_only")

    assert MemoryStore().scip_indexer.cache_only is True
    monkeypatch.delenv("SCIP_INDEX_MODE")
    assert MemoryStore().scip_indexer.cache_only is False


def test_from_settings_matches_what_the_store_builds(tmp_path, monkeypatch):
    from agentteam_common import Settings

    monkeypatch.setenv("SCIP_REPO_PATH", str(tmp_path))
    monkeypatch.setenv("SCIP_PROJECT_NAME", "demo")
    monkeypatch.setenv("SCIP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("SCIP_NODE_MAX_OLD_SPACE_MB", "384")
    monkeypatch.setenv("SCIP_NODE_SEMI_SPACE_MB", "1")

    built = ScipIndexer.from_settings(Settings.from_env())

    assert (built.node_max_old_space_mb, built.node_semi_space_mb) == (384, 1)
    assert built.cache_dir == (tmp_path / "cache").resolve()
    assert built.cache_only is False


def test_from_settings_requires_the_repo_and_project(tmp_path, monkeypatch):
    from agentteam_common import Settings

    for name in ("SCIP_REPO_PATH", "SCIP_PROJECT_NAME", "SCIP_CACHE_DIR"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError, match="SCIP_REPO_PATH"):
        ScipIndexer.from_settings(Settings.from_env())
    monkeypatch.setenv("SCIP_REPO_PATH", str(tmp_path))
    with pytest.raises(ValueError, match="SCIP_PROJECT_NAME"):
        ScipIndexer.from_settings(Settings.from_env())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("https://example.com/idx", "https://example.com/idx"),
        ("  https://example.com/idx  ", "https://example.com/idx"),
    ],
)
def test_the_index_source_url_setting_is_blank_or_a_trimmed_string(
    monkeypatch, raw, expected
):
    from agentteam_common import Settings

    if raw is None:
        monkeypatch.delenv("SCIP_INDEX_SOURCE_URL", raising=False)
    else:
        monkeypatch.setenv("SCIP_INDEX_SOURCE_URL", raw)

    assert Settings.from_env().scip_index_source_url == expected
