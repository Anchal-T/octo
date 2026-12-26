"""Build the SCIP index cache ahead of time, without XTDB.

Indexing a commit with scip-python is the biggest short memory event in the
system (about 285 MiB of Node for about 9 s on sqlparse). The index depends only
on the commit and is cached by SHA, so it can be built before the stack runs, in a
one-shot container, or on another machine, and the running service can then be
started with SCIP_INDEX_MODE=cache_only so that it never starts Node itself.

    python -m services.memory.app.prewarm                 # HEAD
    python -m services.memory.app.prewarm --fetch main    # fetch origin, then main
    python -m services.memory.app.prewarm --recent 25     # the last 25 first-parent commits
    python -m services.memory.app.prewarm <sha> <sha>
    python -m services.memory.app.prewarm --from URL --download-only   # never run Node

Each target is indexed together with the parents a push would diff it against, and
a commit that changes no Python file copies its parent's index instead of running
Node, exactly as `Repo` does when it processes a push. Reads the same SCIP_*
settings as the memory service.

With --from URL (or SCIP_INDEX_SOURCE_URL) an index that CI already published as
`<sha>.json.gz` is downloaded instead of built; see `index_fetch`. A commit with no
published index is built locally unless --download-only is given, in which case it is
reported as failed and Node is never started. For each commit the order is: already
cached, reuse the parent's index (no Python changed), download, build.

Exit codes: 0 done, 1 a commit could not be indexed or downloaded, 2 not configured.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field

from agentteam_common import Settings

from .git_repo import GitRepo
from .index_fetch import IndexFetchError, IndexSource
from .scip_indexer import ScipIndexer


@dataclass
class PrewarmResult:
    indexed: list[str] = field(default_factory=list)
    downloaded: list[str] = field(default_factory=list)
    reused: list[str] = field(default_factory=list)
    already_cached: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    # A download that was refused but did not stop the commit from being built locally.
    warnings: dict[str, str] = field(default_factory=dict)


def _resolve(indexer: ScipIndexer, ref: str) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
            cwd=indexer.repo_path,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError:
        raise ValueError(
            f"cannot resolve {ref!r} to a commit in {indexer.repo_path}"
        ) from None
    return result.stdout.strip().lower()


def _targets(
    git: GitRepo, indexer: ScipIndexer, refs: Sequence[str], recent: int
) -> list[str]:
    """The commits to warm, oldest first, with the parents a push would load first.

    Parents that are not targets themselves go before every target, so a commit
    that reuses its parent's index always finds that index already built.
    """
    targets: list[str] = []
    for ref in refs:
        head = _resolve(indexer, ref)
        history = git.rev_list(head)  # whole ancestry, oldest first
        for sha in history[-recent:] if recent > 0 else [head]:
            if sha not in targets:
                targets.append(sha)
    parent_map = git.rev_list_parents(targets)
    outside_parents: list[str] = []
    for sha in targets:
        for parent in parent_map.get(sha, ()):
            if parent not in targets and parent not in outside_parents:
                outside_parents.append(parent)
    return [*outside_parents, *targets]


def _download(
    source: IndexSource | None,
    sha: str,
    indexer: ScipIndexer,
    result: PrewarmResult,
    download_only: bool,
) -> bool:
    """True when the published index was stored. Records why, when it was not.

    A missing or refused download lets the caller build locally. With `download_only`
    it is a failure instead, so Node is never started.
    """
    if source is None:
        return False
    try:
        if source.fetch(sha, indexer.cache_path(sha)):
            return True
        reason = "not published"
    except IndexFetchError as error:
        reason = str(error)
    if download_only:
        result.failed[sha] = reason[:200]
    elif reason != "not published":
        result.warnings[sha] = reason[:200]
    return False


def prewarm(
    git: GitRepo,
    indexer: ScipIndexer,
    refs: Sequence[str],
    *,
    recent: int = 0,
    source: IndexSource | None = None,
    download_only: bool = False,
) -> PrewarmResult:
    if indexer.cache_only:
        raise ValueError(
            "prewarm builds the cache, so it cannot use a cache_only indexer"
        )
    if download_only and source is None:
        raise ValueError("download_only needs an index source (--from)")
    result = PrewarmResult()
    for sha in _targets(git, indexer, refs, recent):
        if indexer.cache_path(sha).is_file():
            result.already_cached.append(sha)
            continue
        try:
            parents = git.rev_list_parents(sha)[sha]
            first_parent = parents[0] if parents else None
            if (
                first_parent is not None
                and indexer.cache_path(first_parent).is_file()
                and not git.changed_py(first_parent, sha)
            ):
                indexer.reuse(first_parent, sha)
                result.reused.append(sha)
            elif _download(source, sha, indexer, result, download_only):
                result.downloaded.append(sha)
            elif sha in result.failed:
                continue
            else:
                indexer.index(sha)
                result.indexed.append(sha)
        except (subprocess.SubprocessError, OSError, ValueError) as error:
            result.failed[sha] = f"{type(error).__name__}: {error}"[:200]
    return result


def _summary(result: PrewarmResult) -> str:
    parts = [
        f"indexed {len(result.indexed)}",
        *([f"downloaded {len(result.downloaded)}"] if result.downloaded else []),
        f"reused {len(result.reused)}",
        f"already cached {len(result.already_cached)}",
        f"failed {len(result.failed)}",
    ]
    lines = [", ".join(parts)]
    for sha in [*result.indexed, *result.downloaded, *result.reused]:
        lines.append(f"  {sha[:12]}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "refs", nargs="*", default=["HEAD"], help="commit, branch or tag (default HEAD)"
    )
    parser.add_argument(
        "--recent",
        type=int,
        default=0,
        metavar="N",
        help="also the previous N-1 first-parent commits of each ref",
    )
    parser.add_argument("--fetch", action="store_true", help="git fetch origin first")
    parser.add_argument(
        "--from",
        dest="source_url",
        metavar="URL",
        help="download indexes CI published as <sha>.json.gz under this URL "
        "(default: SCIP_INDEX_SOURCE_URL)",
    )
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="never start scip-python: a commit with no published index is a failure",
    )
    args = parser.parse_args(argv)

    try:
        settings = Settings.from_env()
        indexer = ScipIndexer.from_settings(settings)
    except ValueError as error:
        print(f"prewarm: not configured: {error}", file=sys.stderr)
        return 2
    source = None
    url = args.source_url or settings.scip_index_source_url
    if url:
        try:
            source = IndexSource(url)
        except ValueError as error:
            print(
                f"prewarm: not configured: SCIP_INDEX_SOURCE_URL / --from: {error}",
                file=sys.stderr,
            )
            return 2
    if args.download_only and source is None:
        print(
            "prewarm: not configured: --download-only needs --from URL "
            "or SCIP_INDEX_SOURCE_URL",
            file=sys.stderr,
        )
        return 2
    git = GitRepo(indexer.repo_path)
    try:
        if args.fetch:
            git.fetch()
        result = prewarm(
            git,
            indexer,
            args.refs,
            recent=args.recent,
            source=source,
            download_only=args.download_only,
        )
    except (ValueError, subprocess.SubprocessError, OSError) as error:
        print(f"prewarm: {error}", file=sys.stderr)
        return 1
    print(_summary(result))
    for sha, reason in result.warnings.items():
        print(
            f"prewarm: {sha[:12]} download refused, built locally: {reason}",
            file=sys.stderr,
        )
    for sha, reason in result.failed.items():
        print(f"prewarm: {sha[:12]} failed: {reason}", file=sys.stderr)
    return 1 if result.failed else 0


if __name__ == "__main__":
    sys.exit(main())
