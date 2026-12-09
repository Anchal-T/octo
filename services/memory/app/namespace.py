from __future__ import annotations

import base64
import binascii
import json
import os
import re
import tempfile
from hashlib import sha256
from pathlib import Path

from agentteam_common import stable_id
from agentteam_contracts import AppScope, ScopedRecord


class NamespaceError(ValueError):
    pass


class NamespaceMiss(NamespaceError):
    pass


class NamespaceConflict(NamespaceError):
    pass


def admit_new_app(scope: AppScope | None, action: str) -> AppScope:
    if scope is None:
        raise NamespaceError(f"missing app namespace before {action}")
    return scope


def index_cache_file(cache_root: Path, sha: str, scope: AppScope | None) -> Path:
    if re.fullmatch(r"[0-9a-f]{7,64}", sha) is None:
        raise NamespaceError("invalid commit sha")
    if scope is None:
        return cache_root / sha / "index.json"
    return cache_root / "apps" / str(scope.repo_id) / scope.app_id / sha / "index.json"


class NamespaceStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def write_legacy(self, key: str, claim: str, commit: str) -> str:
        record_id = stable_id("ev", key)
        self._write_json(
            self._legacy_dir() / "records" / f"{record_id}.json",
            {"id": record_id, "claim": claim, "commit": commit, "key": key},
        )
        return record_id

    def query_legacy(self, claim: str, commit: str) -> list[ScopedRecord]:
        return _matching(self._legacy_dir() / "records", claim, commit)

    def write_record(self, scope: AppScope, key: str, claim: str, commit: str) -> str:
        admit_new_app(scope, "retrieval")
        record_id = stable_id("ev", f"{scope.repo_id}|{scope.app_id}|{key}")
        path = self._app_dir(scope) / "records" / f"{record_id}.json"
        self._reject_conflict(path, claim, commit)
        self._write_json(
            path,
            {"id": record_id, "claim": claim, "commit": commit, "key": key},
        )
        return record_id

    def query(self, scope: AppScope, claim: str, commit: str) -> list[ScopedRecord]:
        admit_new_app(scope, "retrieval")
        return _matching(self._app_dir(scope) / "records", claim, commit)

    def write_proposal(
        self, scope: AppScope, key: str, op: str, claim: str, commit: str
    ) -> str:
        admit_new_app(scope, "proposals")
        proposal_id = stable_id("prop", f"{scope.repo_id}|{scope.app_id}|{key}")
        path = self._app_dir(scope) / "proposals" / f"{proposal_id}.json"
        self._reject_conflict(path, claim, commit)
        self._write_json(
            path,
            {
                "id": proposal_id,
                "op": op,
                "claim": claim,
                "commit": commit,
                "key": key,
            },
        )
        return proposal_id

    def proposals(self, scope: AppScope) -> list[str]:
        admit_new_app(scope, "proposals")
        folder = self._app_dir(scope) / "proposals"
        if not folder.is_dir():
            return []
        return sorted(path.stem for path in folder.glob("*.json"))

    def write_artifact(self, scope: AppScope, content: bytes) -> str:
        admit_new_app(scope, "execution")
        digest = sha256(content).hexdigest()
        _write_bytes(self._app_dir(scope) / "artifacts" / digest, content)
        return digest

    def read_artifact(self, scope: AppScope, digest: str) -> bytes:
        admit_new_app(scope, "execution")
        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise NamespaceError("invalid artifact digest")
        path = self._app_dir(scope) / "artifacts" / digest
        if not path.is_file():
            raise NamespaceMiss("artifact not found")
        return path.read_bytes()

    def _reject_conflict(self, path: Path, claim: str, commit: str) -> None:
        if not path.is_file():
            return
        current = json.loads(path.read_text(encoding="utf-8"))
        if current.get("claim") != claim or current.get("commit") != commit:
            raise NamespaceConflict("idempotency key reused with a different record")

    def _legacy_dir(self) -> Path:
        return self.root / "legacy" / "sqlparse"

    def _app_dir(self, scope: AppScope) -> Path:
        return self.root / "apps" / str(scope.repo_id) / scope.app_id

    @staticmethod
    def _write_json(path: Path, payload: dict[str, object]) -> None:
        _write_bytes(path, (json.dumps(payload, sort_keys=True) + "\n").encode())


def decode_artifact(content_base64: str) -> bytes:
    try:
        content = base64.b64decode(content_base64, validate=True)
    except binascii.Error as error:
        raise NamespaceError("invalid artifact contents") from error
    if len(content) > 1_000_000:
        raise NamespaceError("artifact is too large")
    return content


def _matching(folder: Path, claim: str, commit: str) -> list[ScopedRecord]:
    if not folder.is_dir():
        return []
    records: list[ScopedRecord] = []
    for path in sorted(folder.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("claim") == claim and payload.get("commit") == commit:
            records.append(
                ScopedRecord(
                    id=str(payload["id"]),
                    claim=claim,
                    commit=commit,
                )
            )
    return records


def _write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)
