"""The commits behind the app, for finding the one that broke something.

The checkout may be shallow, and on GitHub's machines it belongs to another user.
Commit messages and diffs are written by anyone, so they are capped here and
treated as data by whoever reads them.
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from .bench import PatchError, git, git_bytes
from .explore import shorten

_SHA = re.compile(r"[0-9a-f]{40}")
_SAFE = ("-c", "safe.directory=*")
TITLE_LIMIT = 120
MESSAGE_LIMIT = 1500
DIFF_LIMIT = 6000
# Noise that would crowd out the change itself, and files that may hold secrets.
_NOT_SHOWN = (":!*lock*", ":!*.min.*", ":!*.map", ":!*.svg", ":!*.env*")


class History:
    def __init__(self, folder: Path) -> None:
        self.folder = folder.resolve()

    def between(self, old: str, new: str) -> list[str] | None:
        """The first-parent commits after `old` up to `new`, oldest first. None if `old`
        is not on that line here: a shallow clone, or a force push."""
        if not _SHA.fullmatch(old) or not _SHA.fullmatch(new):
            return None
        try:
            line = self._git("rev-list", "--first-parent", new).split()
        except PatchError:
            return None
        return line[: line.index(old)][::-1] if old in line else None

    def parent(self, sha: str) -> str | None:
        if not _SHA.fullmatch(sha):
            return None
        try:
            return self._git("rev-parse", "--verify", "--quiet", f"{sha}^1^{{commit}}").strip()
        except PatchError:
            return None

    def about(self, sha: str) -> dict[str, str]:
        self._check(sha)
        title, _, message = self._git("log", "-1", "--no-show-signature", "--format=%s%x00%B", sha).partition("\0")
        parent = self.parent(sha)
        # Without its parent, as at the edge of a shallow clone, the diff would be the whole app.
        diff = self._git(
            "diff", "--no-ext-diff", "--no-textconv", "--no-color", parent, sha, "--", ".", *_NOT_SHOWN
        ) if parent else ""
        return {
            "title": shorten(title, TITLE_LIMIT),
            "message": message.strip()[:MESSAGE_LIMIT],
            "diff": diff[:DIFF_LIMIT],
        }

    def export(self, sha: str, target: Path) -> None:
        """Write the files git tracks at this commit. Links are left out."""
        self._check(sha)
        files: list[tuple[str, str, Path]] = []
        for entry in git_bytes(self.folder, *_SAFE, "ls-tree", "-r", "-z", "--full-tree", sha).split(b"\0"):
            if not entry:
                continue
            about, _, name = entry.partition(b"\t")
            mode, kind, blob = about.decode().split()
            path = PurePosixPath(os.fsdecode(name))
            inside = not path.is_absolute() and not any(part == ".." or part.lower() == ".git" for part in path.parts)
            if kind == "blob" and mode != "120000" and inside:
                files.append((mode, blob, Path(target, path)))
        contents = git_bytes(
            self.folder, *_SAFE, "cat-file", "--batch", input_bytes="".join(f"{blob}\n" for _, blob, _ in files).encode()
        )
        at = 0
        for mode, _, path in files:
            # Each is "<id> blob <size>\n<contents>\n".
            end = contents.index(b"\n", at)
            size = int(contents[at:end].split()[2])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents[end + 1 : end + 1 + size])
            path.chmod(0o755 if mode == "100755" else 0o644)
            at = end + size + 2

    def _git(self, *arguments: str) -> str:
        return git(self.folder, *_SAFE, *arguments)

    def _check(self, sha: str) -> None:
        if not _SHA.fullmatch(sha):
            raise PatchError("not a commit id")
