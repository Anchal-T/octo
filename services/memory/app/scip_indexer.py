import os
import re
import subprocess
import tempfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from shutil import copyfileobj

from agentteam_contracts import AppScope

from .namespace import index_cache_file
from .scip import ScipIndex


class IndexNotCached(FileNotFoundError):
    """A `cache_only` indexer was asked for a commit nobody has indexed yet.

    A FileNotFoundError, so the handlers that already turn a missing index into a
    503 (`index_unavailable`) keep working. Build it with
    `python -m services.memory.app.prewarm`.
    """

    def __init__(self, sha: str) -> None:
        super().__init__(f"SCIP index for {sha} is not cached")
        self.sha = sha


class ScipIndexer:
    def __init__(
        self,
        repo_path: str | Path,
        cache_dir: str | Path,
        project_name: str,
        scip_python_command: Sequence[str] = ("scip-python",),
        scip_command: Sequence[str] = ("scip",),
        namespace: AppScope | None = None,
        node_max_old_space_mb: int | None = None,
        node_semi_space_mb: int | None = None,
        cache_only: bool = False,
    ) -> None:
        if not project_name:
            raise ValueError("project_name is required")
        if node_max_old_space_mb is not None and node_max_old_space_mb < 64:
            raise ValueError("node_max_old_space_mb must be at least 64")
        self.node_max_old_space_mb = node_max_old_space_mb
        if node_semi_space_mb is not None and not 1 <= node_semi_space_mb <= 128:
            raise ValueError("node_semi_space_mb must be between 1 and 128")
        self.node_semi_space_mb = node_semi_space_mb
        self.cache_only = cache_only
        if not scip_python_command or not scip_command:
            raise ValueError("SCIP commands cannot be empty")
        self.repo_path = Path(repo_path).resolve()
        self.cache_dir = Path(cache_dir).resolve()
        self.project_name = project_name
        self.scip_python_command = tuple(scip_python_command)
        self.scip_command = tuple(scip_command)
        self.namespace = namespace

    @classmethod
    def from_settings(
        cls, settings, namespace: AppScope | None = None
    ) -> "ScipIndexer":
        """The one place that turns SCIP_* settings into an indexer."""
        if not settings.scip_repo_path:
            raise ValueError("SCIP_REPO_PATH is required")
        if not settings.scip_project_name:
            raise ValueError("SCIP_PROJECT_NAME is required with SCIP_REPO_PATH")
        cache_dir = settings.scip_cache_dir or str(
            Path.home() / ".cache" / "agent-team" / "scip"
        )
        return cls(
            settings.scip_repo_path,
            cache_dir,
            settings.scip_project_name,
            namespace=namespace,
            node_max_old_space_mb=settings.scip_node_max_old_space_mb,
            node_semi_space_mb=settings.scip_node_semi_space_mb,
            cache_only=settings.scip_index_mode == "cache_only",
        )

    def _indexer_env(self) -> dict[str, str] | None:
        """Cap Node's heap for scip-python only; V8 sizes it from host RAM otherwise."""
        flags = []
        if self.node_max_old_space_mb is not None:
            flags.append(f"--max-old-space-size={self.node_max_old_space_mb}")
        if self.node_semi_space_mb is not None:
            # A 1 MiB young generation cut scip-python's peak by about 45 MiB on
            # sqlparse for about a second per index, with identical output.
            flags.append(f"--max-semi-space-size={self.node_semi_space_mb}")
        if not flags:
            return None
        existing = os.environ.get("NODE_OPTIONS", "").strip()
        return {**os.environ, "NODE_OPTIONS": " ".join(filter(None, [existing, *flags]))}

    def cache_path(self, resolved_sha: str) -> Path:
        return index_cache_file(self.cache_dir, resolved_sha, self.namespace)

    def index(self, sha: str) -> Path:
        resolved_sha = self._resolve_sha(sha)
        cached = self.cache_path(resolved_sha)
        if cached.is_file():
            return cached
        if self.cache_only:
            raise IndexNotCached(resolved_sha)

        cached.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="agentteam-scip-") as temporary:
            worktree = Path(temporary) / "repo"
            subprocess.run(
                ["git", "worktree", "add", "--detach", str(worktree), resolved_sha],
                cwd=self.repo_path,
                check=True,
                capture_output=True,
                text=True,
            )
            try:
                index_file = worktree / "index.scip"
                subprocess.run(
                    [
                        *self.scip_python_command,
                        "index",
                        "--cwd",
                        str(worktree),
                        "--project-name",
                        self.project_name,
                        "--project-version",
                        "0",
                        "--output",
                        str(index_file),
                        "--quiet",
                    ],
                    cwd=worktree,
                    check=True,
                    capture_output=True,
                    text=True,
                    env=self._indexer_env(),
                )
                fd, temporary_json = tempfile.mkstemp(dir=cached.parent, suffix=".json")
                try:
                    with os.fdopen(fd, "wb") as output:
                        subprocess.run(
                            [
                                *self.scip_command,
                                "print",
                                "--json",
                                str(index_file),
                            ],
                            cwd=worktree,
                            check=True,
                            stdout=output,
                            stderr=subprocess.PIPE,
                        )
                    os.replace(temporary_json, cached)
                finally:
                    if os.path.exists(temporary_json):
                        os.unlink(temporary_json)
            finally:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(worktree)],
                    cwd=self.repo_path,
                    check=True,
                    capture_output=True,
                    text=True,
                )
        return cached

    def load(self, sha: str) -> ScipIndex:
        path = self.index(sha)
        return ScipIndex.load(path, sha=path.parent.name)

    def reuse(self, source_sha: str, target_sha: str) -> ScipIndex:
        source = self.index(source_sha)
        target = self.cache_path(self._resolve_sha(target_sha))
        if not target.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=target.parent, suffix=".json")
            try:
                with os.fdopen(fd, "wb") as output, source.open("rb") as input_file:
                    copyfileobj(input_file, output)
                os.replace(temporary, target)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return ScipIndex.load(target, sha=target.parent.name)

    def committer_date(self, sha: str) -> datetime:
        resolved_sha = self._resolve_sha(sha)
        result = subprocess.run(
            ["git", "show", "-s", "--format=%cI", resolved_sha],
            cwd=self.repo_path,
            check=True,
            capture_output=True,
            text=True,
        )
        return datetime.fromisoformat(result.stdout.strip())

    def _resolve_sha(self, sha: str) -> str:
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha):
            raise ValueError("base commit must be a hexadecimal Git SHA")
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{sha}^{{commit}}"],
            cwd=self.repo_path,
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip().lower()
