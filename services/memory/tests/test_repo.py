import subprocess
import weakref
from dataclasses import replace

from services.memory.app.git_repo import GitRepo
from services.memory.app.repo import Repo
from services.memory.app.scip import ScipDefinition, ScipIndex


class FakeStore:
    def __init__(self, facts):
        self.commits = {}
        self.get_commits_calls = 0
        self.facts = facts
        self.closures = []
        self.ended = []

    def get_commits(self):
        self.get_commits_calls += 1
        return list(self.commits.values())

    def record_commit_metadata(self, commits):
        for commit in commits:
            self.commits.setdefault(commit.sha, commit)

    def record_commit(self, commit):
        self.commits[commit.sha] = commit

    def facts_for_symbols(self, symbols):
        return [
            fact
            for fact in self.facts
            if any(anchor["symbol"] in symbols for anchor in fact["anchors"])
        ]

    def closures_for_facts(self, fact_ids):
        return [closure for closure in self.closures if closure["fact_id"] in fact_ids]

    def record_fact_closure(self, **closure):
        key = (closure["fact_id"], closure["closing_commit"])
        if not any(
            (row["fact_id"], row["closing_commit"]) == key for row in self.closures
        ):
            self.closures.append(closure)
        return f"{key[0]}@{key[1]}"

    def all_fact_closures(self):
        return self.closures

    def end_fact_valid_time(self, fact_ids, committed_at):
        self.ended.append((tuple(fact_ids), committed_at))


class FakeIndexer:
    def __init__(self, indexes):
        self.indexes = indexes
        self.calls = []
        self.reuses = []

    def load(self, sha):
        self.calls.append(sha)
        return self.indexes[sha]

    def reuse(self, source_sha, target_sha):
        self.reuses.append((source_sha, target_sha))
        return replace(self.indexes[source_sha], sha=target_sha)


def _git(path, *args):
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


def _definition(symbol, relative_path, start, end):
    return ScipDefinition(
        symbol=symbol,
        relative_path=relative_path,
        range=(start, 0, start, 5),
        enclosing_range=(start, 0, end, 0),
    )


def _index(sha, f_symbol, g_symbol):
    return ScipIndex(
        {
            f_symbol: (_definition(f_symbol, "module.py", 0, 2),),
            g_symbol: (_definition(g_symbol, "module.py", 2, 4),),
        },
        sha=sha,
    )


def test_on_push_records_parent_specific_symbols_and_closes_facts(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "--quiet")
    _git(path, "branch", "-M", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")
    (path / "module.py").write_text(
        "def f():\n    return 1\ndef g():\n    return 1\n", encoding="utf-8"
    )

    _git(path, "add", "module.py")
    _git(path, "commit", "--quiet", "-m", "root")
    root = _git(path, "rev-parse", "HEAD")

    (path / "module.py").write_text(
        "def f():\n    return 2\ndef g():\n    return 1\n", encoding="utf-8"
    )
    _git(path, "commit", "--quiet", "-am", "main change")
    main = _git(path, "rev-parse", "HEAD")
    (path / "README.md").write_text("docs\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "--quiet", "-m", "docs")
    docs = _git(path, "rev-parse", "HEAD")

    _git(path, "switch", "--quiet", "-c", "feature", root)
    (path / "module.py").write_text(
        "def f():\n    return 1\ndef g():\n    return 2\n", encoding="utf-8"
    )
    _git(path, "commit", "--quiet", "-am", "feature change")
    side = _git(path, "rev-parse", "HEAD")

    _git(path, "switch", "--quiet", "main")
    _git(path, "merge", "--quiet", "--no-ff", "feature", "-m", "merge")
    merge = _git(path, "rev-parse", "HEAD")

    f_symbol, g_symbol = "module.f().", "module.g()."
    indexer = FakeIndexer(
        {sha: _index(sha, f_symbol, g_symbol) for sha in (root, main, side, merge)}
    )

    store = FakeStore(
        [
            {
                "_id": "fact-f",
                "valid_from_commit": root,
                "anchors": [{"symbol": f_symbol, "sha": root}],
                "evidence_test": None,
            }
        ]
    )
    shas = list(GitRepo(path).rev_list_parents(merge))

    processor = Repo(store, GitRepo(path), indexer)
    processor.replay(shas, main_head=merge)
    processor.on_push(shas, branch="main")

    assert store.commits[side].branch == "history"
    assert store.commits[main].changed_symbols == (f_symbol,)
    assert store.commits[docs].changed_symbols == ()
    assert store.commits[side].changed_symbols == (g_symbol,)
    assert store.commits[merge].changed_symbols == (g_symbol,)
    assert dict(store.commits[merge].merge_side_symbols)[side] == (f_symbol,)
    assert {(row["fact_id"], row["closing_commit"]) for row in store.closures} == {
        ("fact-f", main),
        ("fact-f", merge),
    }
    assert set(store.ended) == {(("fact-f",), store.commits[main].committed_at)}
    assert indexer.calls == [root, main, side, merge]
    assert docs not in indexer.calls
    assert (main, docs) in indexer.reuses
    assert store.get_commits_calls == 1


def test_on_push_orders_a_shuffled_commit_batch_parents_first(tmp_path):
    path = tmp_path / "example-repo"
    path.mkdir()
    _git(path, "init", "--quiet")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")
    (path / "module.py").write_text("def f():\n    return 1\ndef g():\n    return 1\n")
    _git(path, "add", ".")
    _git(path, "commit", "--quiet", "-m", "example root")
    root = _git(path, "rev-parse", "HEAD")
    (path / "module.py").write_text("def f():\n    return 2\ndef g():\n    return 1\n")
    _git(path, "commit", "--quiet", "-am", "example child")
    child = _git(path, "rev-parse", "HEAD")
    store = FakeStore([])
    indexer = FakeIndexer(
        {sha: _index(sha, "module.f().", "module.g().") for sha in (root, child)}
    )
    assert Repo(store, GitRepo(path), indexer).on_push([child, root], "main") == [
        root,
        child,
    ]
    assert list(store.commits) == [root, child]


def test_bootstrap_indexes_only_base_then_new_pushes(tmp_path):
    path = tmp_path / "bounded-repo"
    path.mkdir()
    _git(path, "init", "--quiet")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")
    shas = []
    for value in (1, 2, 3, 4):
        (path / "module.py").write_text(
            f"def f():\n    return {value}\ndef g():\n    return 1\n"
        )
        _git(path, "add", ".")
        _git(path, "commit", "--quiet", "-m", f"example revision {value}")
        shas.append(_git(path, "rev-parse", "HEAD"))
    root, parent, base, child = shas
    store = FakeStore([])
    indexer = FakeIndexer(
        {
            sha: _index(sha, "module.f().", "module.g().")
            for sha in (parent, base, child)
        }
    )
    processor = Repo(store, GitRepo(path), indexer)
    processor.bootstrap(base)
    assert set(store.commits) == {root, parent, base}
    assert not store.commits[root].symbols_indexed
    assert store.commits[base].symbols_indexed
    assert indexer.calls == [parent, base]
    processor.bootstrap(base)
    assert indexer.calls == [parent, base]
    store.facts.append(
        {
            "_id": "fact-example",
            "valid_from_commit": base,
            "anchors": [{"symbol": "module.f().", "sha": base}],
            "evidence_test": None,
        }
    )
    processor.on_push([child], "main")
    assert store.commits[child].changed_symbols == ("module.f().",)
    assert {(row["fact_id"], row["closing_commit"]) for row in store.closures} == {
        ("fact-example", child)
    }
    assert root not in indexer.calls
    indexer.indexes[root] = _index(root, "module.f().", "module.g().")
    processor.replay(shas, main_head=child)
    assert all(commit.symbols_indexed for commit in store.commits.values())


class CountingIndexer:
    """Builds a fresh ScipIndex per load and tracks how many are alive at once."""

    def __init__(self):
        self.calls = []
        self.reuses = []
        self._refs = []
        self.max_live = 0

    def _fresh(self, sha):
        index = ScipIndex({}, sha=sha)
        self._refs.append(weakref.ref(index))
        alive = sum(ref() is not None for ref in self._refs)
        self.max_live = max(self.max_live, alive)
        return index

    def load(self, sha):
        self.calls.append(sha)
        return self._fresh(sha)

    def reuse(self, source_sha, target_sha):
        self.reuses.append((source_sha, target_sha))
        return self._fresh(target_sha)


def _commit_file(path, name, text, message):
    (path / name).write_text(text)
    _git(path, "add", ".")
    _git(path, "commit", "--quiet", "-m", message)
    return _git(path, "rev-parse", "HEAD")


def _init_repo(path):
    path.mkdir()
    _git(path, "init", "--quiet")
    _git(path, "branch", "-M", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")


def test_a_long_push_keeps_only_the_frontier_of_scip_indexes_alive(tmp_path):
    path = tmp_path / "chain"
    _init_repo(path)
    shas = [
        _commit_file(path, "module.py", f"def f():\n    return {n}\n", f"revision {n}")
        for n in range(40)
    ]
    store = FakeStore([])
    indexer = CountingIndexer()

    Repo(store, GitRepo(path), indexer).on_push(shas, "main")

    assert set(store.commits) == set(shas)
    # Every commit is indexed once; the first parent is loaded as a side effect.
    assert len(indexer.calls) == len(set(indexer.calls))
    # Parent and child: never the whole history.
    assert indexer.max_live <= 3, indexer.max_live


def test_merge_parents_stay_loaded_until_the_merge_is_processed(tmp_path):
    path = tmp_path / "merge"
    _init_repo(path)
    root = _commit_file(path, "module.py", "def f():\n    return 0\n", "root")
    main = _commit_file(path, "module.py", "def f():\n    return 1\n", "main change")
    _git(path, "switch", "--quiet", "-c", "feature", root)
    side = _commit_file(path, "other.py", "def g():\n    return 1\n", "side change")
    _git(path, "switch", "--quiet", "main")
    _git(path, "merge", "--quiet", "--no-ff", "feature", "-m", "merge")
    merge = _git(path, "rev-parse", "HEAD")
    store = FakeStore([])
    indexer = CountingIndexer()

    Repo(store, GitRepo(path), indexer).replay([root, main, side, merge], main_head=merge)

    assert set(store.commits) == {root, main, side, merge}
    assert dict(store.commits[merge].merge_side_symbols).keys() == {side}
    # A parent released too early would be loaded a second time for the merge.
    assert len(indexer.calls) == len(set(indexer.calls)), indexer.calls
    assert sorted(indexer.calls) == sorted([root, main, side, merge])
