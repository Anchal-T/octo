from datetime import UTC, datetime

import pytest

from services.memory.app.dag import Commit, Dag

COMMITTED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def _commit(
    sha,
    parents=(),
    *,
    branch="main",
    changed_symbols=(),
    merge_side_symbols=(),
):
    return Commit(
        sha=sha,
        parents=parents,
        committed_at=COMMITTED_AT,
        branch=branch,
        author=None,
        changed_symbols=changed_symbols,
        merge_side_symbols=merge_side_symbols,
    )


def test_dag_tracks_branch_ancestry_descendants_and_parent_symbol_diffs():
    root = _commit("a")
    main = _commit("b", ("a",), changed_symbols=("sym-main",))
    branch = _commit("c", ("a",), branch="feature", changed_symbols=("sym-branch",))
    merge = _commit(
        "d",
        ("b", "c"),
        changed_symbols=("sym-main",),
        merge_side_symbols=(("c", ("sym-branch", "sym-merge")),),
    )
    dag = Dag((root, main, branch, merge))

    assert dag.ancestors("d") == frozenset({"a", "b", "c", "d"})
    assert dag.is_ancestor("c", "d")
    assert not dag.is_ancestor("c", "b")
    assert dag.descendants("a") == frozenset({"b", "c", "d"})
    assert merge.symbols_vs("b") == ("sym-main",)
    assert merge.symbols_vs("c") == ("sym-branch", "sym-merge")

    dag.add(_commit("e", ("d",)))
    assert dag.ancestors("e") == frozenset({"a", "b", "c", "d", "e"})
    assert "e" in dag.descendants("a")
    assert dag.first_parent_path("e") == ["a", "b", "d", "e"]
    assert dag.topological_descendants("a") == ["b", "c", "d", "e"]


def test_dag_can_load_commit_rows_in_any_order():
    root = _commit("a")
    main = _commit("b", (root.sha,))
    side = _commit("c", (root.sha,))
    merge = _commit("d", (main.sha, side.sha))

    dag = Dag.from_commits((merge, side, root, main))

    assert dag.ancestors(merge.sha) == frozenset({"a", "b", "c", "d"})


def test_new_ancestors_returns_only_nodes_not_reached_from_previous():
    root = _commit("a")
    main = _commit("b", (root.sha,))
    side = _commit("c", (root.sha,))
    merge = _commit("d", (main.sha, side.sha))
    dag = Dag((root, main, side, merge))

    assert dag.new_ancestors(merge.sha, main.sha) == frozenset({side.sha, merge.sha})
    assert dag.new_ancestors(merge.sha, side.sha) == frozenset({main.sha, merge.sha})
    assert dag.new_ancestors(main.sha, None) == frozenset({root.sha, main.sha})


def test_commit_rejects_naive_committed_at():
    with pytest.raises(ValueError, match="committed_at must be timezone-aware"):
        Commit(
            sha="a",
            parents=(),
            committed_at=datetime(2026, 1, 1),
            branch="main",
            author=None,
            changed_symbols=(),
        )


def test_dag_rejects_unknown_bases_and_parents():
    dag = Dag((_commit("a"),))

    with pytest.raises(KeyError):
        dag.ancestors("missing")
    with pytest.raises(KeyError):
        dag.add(_commit("b", ("missing",)))


def test_ancestor_check_does_not_materialize_the_full_ancestor_set(monkeypatch):
    root = _commit("a")
    child = _commit("b", (root.sha,))
    dag = Dag((root, child))

    def fail_if_materialized(_base):
        pytest.fail("is_ancestor should use the reachability index")

    monkeypatch.setattr(dag, "ancestors", fail_if_materialized)

    assert dag.is_ancestor(root.sha, child.sha)
    assert not dag.is_ancestor(child.sha, root.sha)


def test_ancestor_cache_stays_bounded_when_querying_a_long_history():
    commits = [_commit("0")]
    commits.extend(_commit(str(index), (str(index - 1),)) for index in range(1, 300))
    dag = Dag(commits)

    for commit in commits:
        dag.ancestors(commit.sha)

    assert len(dag._ancestors_cache) <= 128
    assert dag.ancestors("299") == frozenset(str(index) for index in range(300))


def test_descendants_cache_stays_bounded_and_correct_after_eviction():
    commits = [_commit("0")]
    commits.extend(_commit(str(index), (str(index - 1),)) for index in range(1, 400))
    dag = Dag(commits)

    for commit in commits:
        dag.descendants(commit.sha)

    assert len(dag._descendants_cache) <= Dag._DESCENDANTS_CACHE_LIMIT
    # Evicted entries are recomputed, not lost.
    assert dag.descendants("0") == frozenset(str(index) for index in range(1, 400))
    assert dag.descendants("398") == frozenset({"399"})
    assert dag.descendants("399") == frozenset()


def test_descendants_cache_evicts_the_least_recently_used_entry():
    commits = [_commit("0")]
    commits.extend(_commit(str(index), (str(index - 1),)) for index in range(1, 200))
    dag = Dag(commits)
    limit = Dag._DESCENDANTS_CACHE_LIMIT

    for index in range(limit):
        dag.descendants(str(index))
    dag.descendants("0")  # touch the oldest entry so "1" is now the oldest
    dag.descendants(str(limit))  # one past the limit evicts exactly one entry

    assert "0" in dag._descendants_cache
    assert "1" not in dag._descendants_cache
    assert len(dag._descendants_cache) == limit
