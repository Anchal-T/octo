from __future__ import annotations

import base64
import binascii
import json
import os
import re
from hashlib import sha256
from pathlib import Path

from agentteam_common import stable_id
from agentteam_common.atomic_write import (
    canonical_json_bytes,
    directory_lock,
    publish_bytes_atomically,
)
from agentteam_contracts import (
    AppScope,
    ObservationBatch,
    ScopedRecord,
    StoredObservationBatch,
)
from pydantic import ValidationError


class NamespaceError(ValueError):
    pass


class NamespaceMiss(NamespaceError):
    pass


class NamespaceConflict(NamespaceError):
    pass


class NamespaceUnreadable(NamespaceError):
    pass


UNREADABLE_MESSAGE = "stored observation is unreadable"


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


def _read_observation(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise NamespaceUnreadable(UNREADABLE_MESSAGE) from error


def _parse_observation(data: bytes) -> StoredObservationBatch:
    try:
        return StoredObservationBatch.model_validate_json(data)
    except ValidationError as error:
        raise NamespaceUnreadable(UNREADABLE_MESSAGE) from error


class NamespaceStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def write_record(self, scope: AppScope, key: str, claim: str, commit: str) -> str:
        admit_new_app(scope, "retrieval")
        record_id = stable_id("ev", f"{scope.repo_id}|{scope.app_id}|{key}")
        path = self._app_dir(scope) / "records" / f"{record_id}.json"
        payload: dict[str, object] = {
            "id": record_id,
            "claim": claim,
            "commit": commit,
            "key": key,
        }
        self._reject_conflict(path, payload)
        self._write_json(path, payload)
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
        payload: dict[str, object] = {
            "id": proposal_id,
            "op": op,
            "claim": claim,
            "commit": commit,
            "key": key,
        }
        self._reject_conflict(path, payload)
        self._write_json(path, payload)
        return proposal_id

    def write_artifact(self, scope: AppScope, content: bytes) -> str:
        admit_new_app(scope, "execution")
        digest = sha256(content).hexdigest()
        publish_bytes_atomically(self._app_dir(scope) / "artifacts" / digest, content)
        return digest

    def read_artifact(self, scope: AppScope, digest: str) -> bytes:
        admit_new_app(scope, "execution")
        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise NamespaceError("invalid artifact digest")
        path = self._app_dir(scope) / "artifacts" / digest
        if not path.is_file():
            raise NamespaceMiss("artifact not found")
        return path.read_bytes()

    def write_observation(self, batch: ObservationBatch) -> str:
        # Identity excludes source/environment/timestamp/items, so a changed
        # safe payload for this collection is a conflict, never an overwrite.
        # The workflow layer collapses raw log text to line counts first, so
        # collected_at/items here are already the safe stored payload: a raw
        # text change with equal counts yields an identical batch and replays.
        scope = admit_new_app(batch.scope, "observations")
        observation_id = stable_id(
            "obs",
            f"{scope.repo_id}|{scope.app_id}|{batch.run_id}|"
            f"{batch.producer}|{batch.collection_id}",
        )
        payload: dict[str, object] = {
            "id": observation_id,
            **batch.model_dump(mode="json"),
        }
        expected = canonical_json_bytes(payload)
        folder = self._app_dir(scope) / "observations"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / f"{observation_id}.json"
        with directory_lock(folder) as directory_fd:
            if path.is_file():
                # Identical bytes came from a validated batch; skip revalidation.
                current = _read_observation(path)
                if (
                    current != expected
                    and _parse_observation(current).model_dump(mode="json") != payload
                ):
                    raise NamespaceConflict(
                        "observation collection already exists with a different payload"
                    )
            else:
                publish_bytes_atomically(path, expected)
            os.fsync(directory_fd)
        return observation_id

    def read_observation(
        self, scope: AppScope, observation_id: str
    ) -> StoredObservationBatch:
        admit_new_app(scope, "observations")
        if re.fullmatch(r"obs-[0-9a-f]{64}", observation_id) is None:
            raise NamespaceError("invalid observation id")
        path = self._app_dir(scope) / "observations" / f"{observation_id}.json"
        if not path.is_file():
            raise NamespaceMiss("observation not found")
        stored = _parse_observation(_read_observation(path))
        if stored.id != observation_id or stored.scope != scope:
            raise NamespaceMiss("observation not found")
        return stored

    def _reject_conflict(self, path: Path, payload: dict[str, object]) -> None:
        if not path.is_file():
            return
        current = json.loads(path.read_text(encoding="utf-8"))
        if any(
            current.get(field) != value
            for field, value in payload.items()
            if field != "id"
        ):
            raise NamespaceConflict("idempotency key reused with a different record")

    def _app_dir(self, scope: AppScope) -> Path:
        return self.root / "apps" / str(scope.repo_id) / scope.app_id

    @staticmethod
    def _write_json(path: Path, payload: dict[str, object]) -> None:
        publish_bytes_atomically(path, canonical_json_bytes(payload))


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
