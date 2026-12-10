from __future__ import annotations

import json
import re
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
        scope = manifest.scope
        digest = manifest_digest(manifest)
        folder = self._folder(scope.app_id)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        approved = folder / "approved.json"
        if approved.is_file():
            current = json.loads(approved.read_text(encoding="utf-8"))
            if current.get("digest") != digest:
                approved.unlink()
        publish_bytes_atomically(
            folder / "pending.json",
            _json_bytes(
                {
                    "digest": digest,
                    "manifest": manifest.model_dump(mode="json"),
                }
            ),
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
        publish_bytes_atomically(
            self._folder(app_id) / "approved.json",
            _json_bytes({"digest": digest}),
        )

    def allows(self, app_id: str, digest: str) -> bool:
        path = self._folder(app_id) / "approved.json"
        if not path.is_file():
            return False
        return json.loads(path.read_text(encoding="utf-8")).get("digest") == digest

    def _folder(self, app_id: str) -> Path:
        if not isinstance(app_id, str) or _APP_ID_PATTERN.fullmatch(app_id) is None:
            raise ApprovalError("invalid app id")
        return self.root / app_id


def _json_bytes(payload: dict[str, object]) -> bytes:
    return (json.dumps(payload, sort_keys=True) + "\n").encode()
