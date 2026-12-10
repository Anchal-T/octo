from __future__ import annotations

import fcntl
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .atomic_write import publish_bytes_atomically
from .manifest import Manifest, manifest_digest, validate_manifest

_APP_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


class ApprovalError(ValueError):
    pass


class ApprovalStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def stage(self, manifest: Manifest) -> str:
        validate_manifest(manifest)
        digest = manifest_digest(manifest)
        folder = self._folder(manifest.scope.app_id)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        pending = folder / "pending.json"
        approved = folder / "approved.json"
        with self._locked(folder, exclusive=True) as directory_fd:
            # Revoke before publication so an interrupted stage cannot revive
            # an old approval when its digest becomes pending again.
            if (
                self._read_digest(pending) != digest
                or self._read_digest(approved) != digest
            ):
                approved.unlink(missing_ok=True)
                os.fsync(directory_fd)
            publish_bytes_atomically(
                pending,
                _json_bytes(
                    {
                        "digest": digest,
                        "manifest": manifest.model_dump(mode="json"),
                    }
                ),
            )
            os.fsync(directory_fd)
        return digest

    def pending_digest(self, app_id: str) -> str | None:
        return self._read_digest(self._folder(app_id) / "pending.json")

    def approve(self, app_id: str, digest: str) -> None:
        folder = self._folder(app_id)
        if not folder.is_dir():
            raise ApprovalError("digest does not match the pending revision")
        with self._locked(folder, exclusive=True) as directory_fd:
            pending = self._read_digest(folder / "pending.json")
            if pending is None or pending != digest:
                raise ApprovalError("digest does not match the pending revision")
            publish_bytes_atomically(
                folder / "approved.json",
                _json_bytes({"digest": digest}),
            )
            os.fsync(directory_fd)

    def allows(self, app_id: str, digest: str) -> bool:
        folder = self._folder(app_id)
        if not folder.is_dir():
            return False
        with self._locked(folder, exclusive=False):
            pending = self._read_digest(folder / "pending.json")
            return (
                pending is not None
                and pending == digest
                and self._read_digest(folder / "approved.json") == digest
            )

    def _folder(self, app_id: str) -> Path:
        if not isinstance(app_id, str) or _APP_ID_PATTERN.fullmatch(app_id) is None:
            raise ApprovalError("invalid app id")
        return self.root / app_id

    @contextmanager
    def _locked(self, folder: Path, *, exclusive: bool) -> Iterator[int]:
        fd = os.open(folder, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _read_digest(path: Path) -> str | None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        digest = payload.get("digest")
        return digest if isinstance(digest, str) and digest else None


def _json_bytes(payload: dict[str, object]) -> bytes:
    return (json.dumps(payload, sort_keys=True) + "\n").encode()
