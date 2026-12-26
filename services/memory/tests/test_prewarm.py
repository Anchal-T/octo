"""prewarm builds the SCIP cache without XTDB, so the running service can stay cache_only."""

import os
import subprocess
import sys

import pytest

from services.memory.app.git_repo import GitRepo
from services.memory.app.prewarm import main, prewarm
from services.memory.app.scip_indexer import IndexNotCached, ScipIndexer

PRINTER = "print('{\"documents\": []}')\n"


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo, name, text, message):
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _setup(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _git(repo, "branch", "-M", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    calls = tmp_path / "calls.txt"
    scip_python = tmp_path / "fake_scip_python.py"
    scip_python.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(calls)!r}).open('a').write('index\\n')\n"
        "Path(sys.argv[sys.argv.index('--output') + 1]).write_bytes(b'x')\n",
        encoding="utf-8",
    )
    printer = tmp_path / "fake_scip.py"
    printer.write_text(PRINTER, encoding="utf-8")
    indexer = ScipIndexer(
        repo,
        tmp_path / "cache",
        "demo",
        scip_python_command=(sys.executable, str(scip_python)),
        scip_command=(sys.executable, str(printer)),
    )
    return repo, indexer, calls


def _count(calls):
    return len(calls.read_text().splitlines()) if calls.exists() else 0


def test_it_indexes_a_commit_and_the_parent_a_push_would_diff_against(tmp_path):
    repo, indexer, calls = _setup(tmp_path)
    root = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    tip = _commit(repo, "module.py", "def f():\n    return 2\n", "change")

    result = prewarm(GitRepo(repo), indexer, [tip])

    assert indexer.cache_path(root).is_file() and indexer.cache_path(tip).is_file()
    assert sorted(result.indexed) == sorted([root, tip])
    assert result.reused == [] and result.already_cached == []
    assert _count(calls) == 2


def test_a_commit_that_changes_no_python_reuses_its_parent_without_running_node(
    tmp_path,
):
    repo, indexer, calls = _setup(tmp_path)
    _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    docs = _commit(repo, "README.md", "docs\n", "docs only")

    result = prewarm(GitRepo(repo), indexer, [docs])

    assert result.reused == [docs]
    assert _count(calls) == 1, "only the root needed scip-python"
    assert indexer.cache_path(docs).is_file()


def test_a_second_run_does_nothing(tmp_path):
    repo, indexer, calls = _setup(tmp_path)
    _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    tip = _commit(repo, "module.py", "def f():\n    return 2\n", "change")
    prewarm(GitRepo(repo), indexer, [tip])
    before = _count(calls)

    again = prewarm(GitRepo(repo), indexer, [tip])

    assert again.indexed == [] and again.reused == []
    assert len(again.already_cached) == 2
    assert _count(calls) == before


def test_a_merge_and_both_its_parents_are_warmed_and_that_is_all_a_push_loads(tmp_path):
    """Pushing a merge diffs it against each parent, so those three indexes are needed.

    The assertion compares with what the real `Repo` loads, so it cannot drift from the
    push path. The merge's grandparent is not needed and is not built.
    """
    from services.memory.app.repo import Repo
    from services.memory.app.scip import ScipIndex
    from services.memory.tests.test_repo import FakeStore

    repo, indexer, _ = _setup(tmp_path)
    root = _commit(repo, "module.py", "def f():\n    return 0\n", "root")
    main_tip = _commit(repo, "module.py", "def f():\n    return 1\n", "main")
    _git(repo, "switch", "--quiet", "-c", "feature", root)
    side = _commit(repo, "other.py", "def g():\n    return 1\n", "side")
    _git(repo, "switch", "--quiet", "main")
    _git(repo, "merge", "--quiet", "--no-ff", "feature", "-m", "merge")
    merge = _git(repo, "rev-parse", "HEAD")
    git = GitRepo(repo)

    class Recording:
        def __init__(self):
            self.needed = set()

        def load(self, sha):
            self.needed.add(sha)
            return ScipIndex({}, sha=sha)

        def reuse(self, source, target):
            self.needed.update((source, target))
            return ScipIndex({}, sha=target)

    store = FakeStore([])
    Repo(store, git, Recording()).on_push([root, main_tip, side], "main")
    recording = Recording()
    Repo(store, git, recording).on_push([merge], "main")

    prewarm(git, indexer, [merge])

    assert recording.needed == {main_tip, side, merge}
    for sha in recording.needed:
        assert indexer.cache_path(sha).is_file(), sha
    assert not indexer.cache_path(root).is_file()


def test_what_it_warms_is_enough_for_a_cache_only_service(tmp_path):
    repo, indexer, _ = _setup(tmp_path)
    _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    tip = _commit(repo, "module.py", "def f():\n    return 2\n", "change")
    cold = ScipIndexer(
        repo,
        tmp_path / "cache",
        "demo",
        cache_only=True,
        scip_python_command=("/not/installed",),
        scip_command=("/not/installed",),
    )
    with pytest.raises(IndexNotCached):
        cold.load(tip)

    prewarm(GitRepo(repo), indexer, [tip])

    assert cold.load(tip).sha == tip


def test_refs_may_be_names_not_only_shas(tmp_path):
    repo, indexer, _ = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")

    result = prewarm(GitRepo(repo), indexer, ["HEAD"])

    assert result.indexed == [tip]


def test_a_ref_that_does_not_exist_is_an_error_not_a_silent_skip(tmp_path):
    repo, indexer, _ = _setup(tmp_path)
    _commit(repo, "module.py", "def f():\n    return 1\n", "root")

    with pytest.raises(ValueError, match="nonexistent"):
        prewarm(GitRepo(repo), indexer, ["nonexistent"])


def test_recent_adds_the_previous_first_parent_commits(tmp_path):
    repo, indexer, _ = _setup(tmp_path)
    shas = [
        _commit(repo, "module.py", f"def f():\n    return {n}\n", f"rev {n}")
        for n in range(6)
    ]

    result = prewarm(GitRepo(repo), indexer, ["HEAD"], recent=3)

    assert set(result.indexed) == set(shas[-4:]), (
        "the last 3, plus the parent of the oldest"
    )


# --- downloading what CI already built (--from / --download-only) ---


def _published(sha, symbol="scip-python python demo 0 `demo.m`/f()."):
    import gzip
    import json

    doc = {
        "documents": [
            {
                "relative_path": "demo/m.py",
                "occurrences": [
                    {"range": [0, 4, 5], "symbol": symbol, "symbol_roles": 1}
                ],
            }
        ],
        "published_for": sha,
    }
    return gzip.compress(json.dumps(doc).encode("utf-8"))


@pytest.fixture
def server():
    from services.memory.tests.loopback_server import LoopbackServer

    srv = LoopbackServer()
    yield srv
    srv.close()


def _source(server, **kwargs):
    from services.memory.app.index_fetch import IndexSource

    return IndexSource(server.url, **kwargs)


def test_a_published_index_is_downloaded_and_node_never_runs(tmp_path, server):
    repo, indexer, calls = _setup(tmp_path)
    root = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    tip = _commit(repo, "module.py", "def f():\n    return 2\n", "change")
    for sha in (root, tip):
        server.routes[f"/{sha}.json.gz"] = (200, {}, _published(sha))

    result = prewarm(GitRepo(repo), indexer, [tip], source=_source(server))

    assert sorted(result.downloaded) == sorted([root, tip])
    assert result.indexed == [] and result.failed == {}
    assert _count(calls) == 0, "scip-python must not have been started"
    assert indexer.cache_path(tip).is_file()


def test_a_cached_commit_is_not_downloaded_again(tmp_path, server):
    repo, indexer, _ = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    server.routes[f"/{tip}.json.gz"] = (200, {}, _published(tip))
    prewarm(GitRepo(repo), indexer, [tip], source=_source(server))
    asked = len(server.seen)

    again = prewarm(GitRepo(repo), indexer, [tip], source=_source(server))

    assert again.already_cached == [tip] and again.downloaded == []
    assert len(server.seen) == asked, "no second request for a cached commit"


def test_a_commit_that_changes_no_python_is_reused_without_a_download(tmp_path, server):
    repo, indexer, calls = _setup(tmp_path)
    root = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    docs = _commit(repo, "README.md", "docs\n", "docs only")
    server.routes[f"/{root}.json.gz"] = (200, {}, _published(root))

    result = prewarm(
        GitRepo(repo), indexer, [docs], source=_source(server), download_only=True
    )

    assert result.downloaded == [root] and result.reused == [docs]
    assert [path for path, _ in server.seen] == [f"/{root}.json.gz"], (
        "the docs-only commit needed no request"
    )
    assert _count(calls) == 0


def test_an_unpublished_commit_falls_back_to_building_it_locally(tmp_path, server):
    repo, indexer, calls = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")

    result = prewarm(GitRepo(repo), indexer, [tip], source=_source(server))

    assert result.indexed == [tip] and result.downloaded == []
    assert _count(calls) == 1


def test_download_only_never_builds_and_reports_what_is_missing(tmp_path, server):
    repo, indexer, calls = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")

    result = prewarm(
        GitRepo(repo), indexer, [tip], source=_source(server), download_only=True
    )

    assert result.indexed == [] and result.downloaded == []
    assert "not published" in result.failed[tip]
    assert _count(calls) == 0
    assert not indexer.cache_path(tip).exists()


def test_a_broken_download_falls_back_to_a_local_build_and_says_so(tmp_path, server):
    repo, indexer, calls = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    server.routes[f"/{tip}.json.gz"] = (200, {}, b"this is not gzip")

    result = prewarm(GitRepo(repo), indexer, [tip], source=_source(server))

    assert result.indexed == [tip]
    assert "gzip" in result.warnings[tip]
    assert _count(calls) == 1


def test_a_broken_download_is_a_failure_when_building_is_not_allowed(tmp_path, server):
    repo, indexer, calls = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    server.routes[f"/{tip}.json.gz"] = (200, {}, b"this is not gzip")

    result = prewarm(
        GitRepo(repo), indexer, [tip], source=_source(server), download_only=True
    )

    assert "gzip" in result.failed[tip]
    assert _count(calls) == 0
    assert not indexer.cache_path(tip).exists(), "a refused download stores nothing"


def test_download_only_without_a_source_is_refused(tmp_path):
    repo, indexer, _ = _setup(tmp_path)
    _commit(repo, "module.py", "def f():\n    return 1\n", "root")

    with pytest.raises(ValueError, match="download_only"):
        prewarm(GitRepo(repo), indexer, ["HEAD"], download_only=True)


def test_without_a_source_nothing_changes(tmp_path):
    repo, indexer, _calls = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")

    result = prewarm(GitRepo(repo), indexer, [tip])

    assert result.indexed == [tip]
    assert result.downloaded == [] and result.warnings == {}


def test_the_command_line_downloads_with_from_and_reports_it(
    tmp_path, monkeypatch, capsys, server
):
    repo, indexer, _ = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    server.routes[f"/{tip}.json.gz"] = (200, {}, _published(tip))
    _env(monkeypatch, repo, tmp_path / "cache")
    cli_calls = _tools_on_path(tmp_path, monkeypatch)

    code = main(["HEAD", "--from", server.url, "--download-only"])

    out = capsys.readouterr().out
    assert code == 0
    assert "downloaded 1" in out and tip[:12] in out
    assert indexer.cache_path(tip).is_file()
    assert not cli_calls.exists(), "scip-python must not have been started"


def test_the_source_can_come_from_the_environment(
    tmp_path, monkeypatch, capsys, server
):
    repo, _, _ = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    server.routes[f"/{tip}.json.gz"] = (200, {}, _published(tip))
    _env(monkeypatch, repo, tmp_path / "cache")
    monkeypatch.setenv("SCIP_INDEX_SOURCE_URL", server.url)
    _tools_on_path(tmp_path, monkeypatch)

    assert main(["HEAD", "--download-only"]) == 0
    assert "downloaded 1" in capsys.readouterr().out


def test_the_command_line_exits_1_when_download_only_finds_nothing(
    tmp_path, monkeypatch, capsys, server
):
    repo, _, _ = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    _env(monkeypatch, repo, tmp_path / "cache")

    code = main(["HEAD", "--from", server.url, "--download-only"])

    assert code == 1
    assert tip[:12] in capsys.readouterr().err


def test_download_only_without_a_source_exits_2(tmp_path, monkeypatch, capsys):
    repo, _, _ = _setup(tmp_path)
    _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    _env(monkeypatch, repo, tmp_path / "cache")
    monkeypatch.delenv("SCIP_INDEX_SOURCE_URL", raising=False)

    assert main(["HEAD", "--download-only"]) == 2
    assert "--from" in capsys.readouterr().err


@pytest.mark.parametrize("url", ["http://example.com/x", "ftp://x", "https://u:p@x/y"])
def test_a_bad_source_url_exits_2_and_names_the_setting(
    tmp_path, monkeypatch, capsys, url
):
    repo, _, _ = _setup(tmp_path)
    _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    _env(monkeypatch, repo, tmp_path / "cache")

    assert main(["HEAD", "--from", url]) == 2
    assert "SCIP_INDEX_SOURCE_URL" in capsys.readouterr().err


def test_a_source_that_cannot_be_reached_is_reported_and_exits_1(
    tmp_path, monkeypatch, capsys
):
    repo, _, _ = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    _env(monkeypatch, repo, tmp_path / "cache")

    code = main(["HEAD", "--from", "http://127.0.0.1:1", "--download-only"])

    assert code == 1
    assert tip[:12] in capsys.readouterr().err


def _env(monkeypatch, repo, cache):
    monkeypatch.setenv("SCIP_REPO_PATH", str(repo))
    monkeypatch.setenv("SCIP_CACHE_DIR", str(cache))
    monkeypatch.setenv("SCIP_PROJECT_NAME", "demo")


def _tools_on_path(tmp_path, monkeypatch, *, scip_python_exit=0):
    """Fake `scip-python` and `scip` executables, found the way the container finds them."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "cli-calls.txt"
    (bin_dir / "scip-python").write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(calls)!r}).open('a').write('index\\n')\n"
        f"if {scip_python_exit}:\n    sys.exit({scip_python_exit})\n"
        "Path(sys.argv[sys.argv.index('--output') + 1]).write_bytes(b'x')\n",
        encoding="utf-8",
    )
    (bin_dir / "scip").write_text(
        f"#!{sys.executable}\nprint('{{\"documents\": []}}')\n", encoding="utf-8"
    )
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return calls


def test_the_command_line_reports_and_exits_0(tmp_path, monkeypatch, capsys):
    repo, indexer, _ = _setup(tmp_path)
    tip = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    _env(monkeypatch, repo, tmp_path / "cache")
    cli_calls = _tools_on_path(tmp_path, monkeypatch)

    code = main(["HEAD"])

    out = capsys.readouterr().out
    assert code == 0
    assert "indexed 1" in out and tip[:12] in out
    assert indexer.cache_path(tip).is_file()
    assert len(cli_calls.read_text().splitlines()) == 1


def test_the_command_line_exits_2_when_the_repo_is_not_configured(monkeypatch, capsys):
    for name in ("SCIP_REPO_PATH", "SCIP_PROJECT_NAME", "SCIP_CACHE_DIR"):
        monkeypatch.delenv(name, raising=False)

    assert main(["HEAD"]) == 2
    assert "SCIP_REPO_PATH" in capsys.readouterr().err


def test_the_command_line_exits_1_for_an_unknown_ref(tmp_path, monkeypatch, capsys):
    repo, _, _ = _setup(tmp_path)
    _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    _env(monkeypatch, repo, tmp_path / "cache")

    assert main(["nonexistent"]) == 1
    assert "nonexistent" in capsys.readouterr().err


def test_a_failing_index_is_reported_and_the_rest_still_run(
    tmp_path, monkeypatch, capsys
):
    repo, _, _ = _setup(tmp_path)
    first = _commit(repo, "module.py", "def f():\n    return 1\n", "root")
    _env(monkeypatch, repo, tmp_path / "cache")
    _tools_on_path(tmp_path, monkeypatch, scip_python_exit=3)

    code = main(["HEAD"])

    assert code == 1
    assert first[:12] in capsys.readouterr().err
