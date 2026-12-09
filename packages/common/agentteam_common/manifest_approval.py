from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from agentteam_contracts import AppScope

from .manifest import Manifest, manifest_digest, validate_manifest


class ApprovalError(ValueError):
    pass


class ApprovalStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def stage(self, manifest: Manifest) -> str:
        validate_manifest(manifest)
        AppScope(app_id=manifest.app_id, repo_id=manifest.repo_id)
        digest = manifest_digest(manifest)
        folder = self._folder(manifest.app_id)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        approved = folder / "approved.json"
        if approved.is_file():
            current = json.loads(approved.read_text(encoding="utf-8"))
            if current.get("digest") != digest:
                approved.unlink()
        _publish(
            folder / "pending.json",
            {
                "digest": digest,
                "manifest": manifest.model_dump(mode="json"),
            },
        )
        return digest

    def pending_digest(self, app_id: str) -> str | None:
        path = self._folder(app_id) / "pending.json"
        if not path.is_file():
            return None
        return str(json.loads(path.read_text(encoding="utf-8"))["digest"])

    def approve(self, app_id: str, digest: str) -> None:
        if self.pending_digest(app_id) != digest:
            raise ApprovalError("digest does not match the pending revision")
        _publish(self._folder(app_id) / "approved.json", {"digest": digest})

    def allows(self, app_id: str, digest: str) -> bool:
        path = self._folder(app_id) / "approved.json"
        if not path.is_file():
            return False
        return json.loads(path.read_text(encoding="utf-8")).get("digest") == digest

    def _folder(self, app_id: str) -> Path:
        AppScope(app_id=app_id, repo_id=1)
        return self.root / app_id


def _publish(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = (json.dumps(payload, sort_keys=True) + "\n").encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)
