"""Runtime lesson validity scoped to commit ancestry and environment digests.

D11 recommendation, not an owner decision: additive file/flow/environment
anchors; conservative file/blob fallback when TypeScript SCIP is unavailable.
A reverted fix does not revive an ancestor-closed lesson.
"""

from __future__ import annotations

from dataclasses import dataclass

RUNTIME_KINDS = frozenset({"incident", "flow_check", "env_quirk"})


@dataclass(frozen=True)
class RuntimeLesson:
    kind: str
    repo_id: int
    app_id: str
    claim: str
    valid_from_commit: str
    source_digest: str
    manifest_digest: str
    fixture_digest: str
    flow_digest: str
    file_path: str
    blob_hash: str
    closed_by: str | None = None


def lesson_visible(
    lesson: RuntimeLesson,
    *,
    repo_id: int,
    app_id: str,
    commit: str,
    ancestors: set[str],
    source_digest: str,
    manifest_digest: str,
    fixture_digest: str,
    flow_digest: str,
    blob_hash: str,
) -> bool:
    if lesson.kind not in RUNTIME_KINDS:
        return False
    if lesson.repo_id != repo_id or lesson.app_id != app_id:
        return False
    if lesson.closed_by is not None:
        return False
    if lesson.valid_from_commit != commit and lesson.valid_from_commit not in ancestors:
        return False
    return (
        lesson.source_digest == source_digest
        and lesson.manifest_digest == manifest_digest
        and lesson.fixture_digest == fixture_digest
        and lesson.flow_digest == flow_digest
        and lesson.blob_hash == blob_hash
    )


def close_if_environment_changed(
    lesson: RuntimeLesson,
    *,
    source_digest: str,
    manifest_digest: str,
    fixture_digest: str,
    flow_digest: str,
    blob_hash: str,
    closing_id: str,
) -> RuntimeLesson:
    current = (
        lesson.source_digest,
        lesson.manifest_digest,
        lesson.fixture_digest,
        lesson.flow_digest,
        lesson.blob_hash,
    )
    incoming = (
        source_digest,
        manifest_digest,
        fixture_digest,
        flow_digest,
        blob_hash,
    )
    if current == incoming or lesson.closed_by is not None:
        return lesson
    return RuntimeLesson(**{**lesson.__dict__, "closed_by": closing_id})


def reassert_after_revert(
    old: RuntimeLesson,
    *,
    new_commit: str,
    evidence_passed: bool,
) -> RuntimeLesson | None:
    if not evidence_passed:
        return None
    return RuntimeLesson(
        kind=old.kind,
        repo_id=old.repo_id,
        app_id=old.app_id,
        claim=old.claim,
        valid_from_commit=new_commit,
        source_digest=old.source_digest,
        manifest_digest=old.manifest_digest,
        fixture_digest=old.fixture_digest,
        flow_digest=old.flow_digest,
        file_path=old.file_path,
        blob_hash=old.blob_hash,
        closed_by=None,
    )
