from collections.abc import Iterable

from .dag import Commit, Dag
from .fact_closer import FactCloser
from .git_repo import GitRepo
from .scip import ScipIndex
from .scip_indexer import ScipIndexer
from .store import MemoryStore
from .symbol_differ import SymbolDiffer


class Repo:
    def __init__(
        self, store: MemoryStore, git_repo: GitRepo, scip_indexer: ScipIndexer
    ) -> None:
        self.store = store
        self.git_repo = git_repo
        self.scip_indexer = scip_indexer
        self._dag: Dag | None = None

    def on_push(self, shas: Iterable[str], branch: str) -> list[str]:
        shas = list(dict.fromkeys(shas))
        if not shas:
            return []
        git_commits = self.git_repo.rev_list_parents(shas)
        requested = set(shas)
        shas = [sha for sha in git_commits if sha in requested]
        branches = {sha: branch for sha in shas}
        main_head = shas[-1] if branch == "main" else None
        return self._process(shas, branches, git_commits, main_head)

    def bootstrap(self, base: str) -> dict:
        """Seed true ancestry, leaving historical symbol diffs explicitly unknown."""
        git_commits = self.git_repo.rev_list_parents(base)
        existing = {commit.sha: commit for commit in self.store.get_commits()}
        main_path = set()
        sha = base
        while True:
            main_path.add(sha)
            if not git_commits[sha]:
                break
            sha = git_commits[sha][0]
        metadata = [
            existing[sha]
            if sha in existing
            else Commit(
                sha=sha,
                parents=parents,
                committed_at=self.git_repo.committer_date(sha),
                branch="main" if sha in main_path else "history",
                author=self.git_repo.author(sha),
                changed_symbols=(),
                symbols_indexed=False,
            )
            for sha, parents in git_commits.items()
        ]
        self.store.record_commit_metadata(metadata)
        self._dag = None
        self._process([base], {base: "main"}, git_commits, base)
        return {
            "main_head": base,
            "ancestry_commits": len(metadata),
            "indexed_base": base,
        }

    def replay(self, shas_topo: Iterable[str], main_head: str) -> list[str]:
        shas = list(dict.fromkeys(shas_topo))
        if not shas:
            return []
        git_commits = self.git_repo.rev_list_parents()
        if main_head not in git_commits:
            raise KeyError(main_head)

        main_path = set()
        sha = main_head
        while True:
            main_path.add(sha)
            parents = git_commits[sha]
            if not parents:
                break
            sha = parents[0]
        branches = {sha: "main" if sha in main_path else "history" for sha in shas}
        return self._process(shas, branches, git_commits, main_head)

    def advance_main(self, head: str) -> list[str]:
        return FactCloser(self._get_dag(), self.store).advance_main(head)

    def _process(
        self,
        shas: list[str],
        branches: dict[str, str],
        git_commits: dict[str, tuple[str, ...]],
        main_head: str | None,
    ) -> list[str]:
        positions = {sha: index for index, sha in enumerate(shas)}
        for sha, index in positions.items():
            if sha not in git_commits:
                raise KeyError(sha)
            for parent in git_commits[sha]:
                if parent in positions and positions[parent] >= index:
                    raise ValueError("commits must be in topological order")

        dag = self._get_dag()
        for sha in shas:
            for parent in git_commits[sha]:
                if parent not in dag.commits and parent not in positions:
                    raise KeyError(parent)

        # An index is needed again only while a later commit in this batch names
        # its sha as a parent. Dropping it after that keeps a long push to the
        # frontier of indexes instead of holding the whole history in memory.
        last_use: dict[str, int] = {}
        for position, sha in enumerate(shas):
            for parent in git_commits[sha]:
                last_use[parent] = position

        indexes: dict[str, ScipIndex] = {}
        closer = FactCloser(dag, self.store)
        for position, sha in enumerate(shas):
            parents = git_commits[sha]
            commit = dag.commits.get(sha)
            if commit is None or not commit.symbols_indexed:
                child_index, changed_symbols, merge_side_symbols = self._diff(
                    sha, parents, indexes
                )
                commit = Commit(
                    sha=sha,
                    parents=parents,
                    committed_at=self.git_repo.committer_date(sha),
                    branch=commit.branch if commit else branches[sha],
                    author=self.git_repo.author(sha),
                    changed_symbols=tuple(sorted(changed_symbols)),
                    merge_side_symbols=tuple(
                        (parent, tuple(sorted(symbols)))
                        for parent, symbols in merge_side_symbols
                    ),
                )
                self.store.record_commit(commit)
                if sha in dag.commits:
                    dag.commits[sha] = (
                        commit  # Only symbol metadata changes; ancestry caches stay valid.
                    )
                else:
                    dag.add(commit)
                if sha in last_use:
                    indexes[sha] = child_index

            for parent in parents:
                if last_use.get(parent) == position:
                    indexes.pop(parent, None)

            closer.close_facts_for_commit(sha, commit.branch)

        if main_head is not None:
            closer.advance_main(main_head)
        return shas

    def _get_dag(self) -> Dag:
        if self._dag is None:
            self._dag = Dag.from_commits(self.store.get_commits())
        return self._dag

    def _diff(
        self, sha: str, parents: tuple[str, ...], indexes: dict[str, ScipIndex]
    ) -> tuple[ScipIndex, set[str], list[tuple[str, set[str]]]]:
        if not parents:
            return self._index_at(sha, indexes), set(), []

        first_parent = parents[0]
        parent_index = self._index_at(first_parent, indexes)
        if self.git_repo.changed_py(first_parent, sha):
            child_index = self.scip_indexer.load(sha)
            changed_symbols = SymbolDiffer.diff(
                parent_index,
                child_index,
                self.git_repo.diff_u0(first_parent, sha),
            )
        else:
            child_index = self.scip_indexer.reuse(first_parent, sha)
            changed_symbols = set()

        merge_side_symbols = []
        for parent in parents[1:]:
            if self.git_repo.changed_py(parent, sha):
                side_index = self._index_at(parent, indexes)
                symbols = SymbolDiffer.diff(
                    side_index, child_index, self.git_repo.diff_u0(parent, sha)
                )
            else:
                symbols = set()
            merge_side_symbols.append((parent, symbols))

        return child_index, changed_symbols, merge_side_symbols

    def _index_at(self, sha: str, indexes: dict[str, ScipIndex]) -> ScipIndex:
        if sha not in indexes:
            indexes[sha] = self.scip_indexer.load(sha)
        return indexes[sha]
