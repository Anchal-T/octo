"""Runtime lesson validity scoped to commit ancestry and environment digests.

D11 recommendation, not an owner decision: additive file/flow/environment
anchors; conservative file/blob fallback when TypeScript SCIP is unavailable.
A reverted fix does not revive an ancestor-closed lesson.

Closures are stored separately from the lesson. A commit closure hides the
lesson only where the closing commit is the queried commit or an ancestor of
it. An environment closure hides the lesson when the queried digests match
the environment that closed it, or when the query is the branch/commit
context where that closure was recorded.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

RUNTIME_KINDS = frozenset({"incident", "flow_check", "env_quirk"})
CLOSURE_KINDS = frozenset({"commit", "environment"})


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


@dataclass(frozen=True)
class LessonClosure:
    kind: str
    closing_id: str
    closing_commit: str | None = None
    recorded_commit: str | None = None
    recorded_branch: str | None = None
    source_digest: str | None = None
    manifest_digest: str | None = None
    fixture_digest: str | None = None
    flow_digest: str | None = None
    blob_hash: str | None = None


def _environment_matches(
    closure: LessonClosure,
    *,
    source_digest: str,
    manifest_digest: str,
    fixture_digest: str,
    flow_digest: str,
    blob_hash: str,
) -> bool:
    return (
        closure.source_digest == source_digest
        and closure.manifest_digest == manifest_digest
        and closure.fixture_digest == fixture_digest
        and closure.flow_digest == flow_digest
        and closure.blob_hash == blob_hash
    )


def closure_applies(
    closure: LessonClosure,
    *,
    commit: str,
    ancestors: set[str],
    branch: str | None,
    source_digest: str,
    manifest_digest: str,
    fixture_digest: str,
    flow_digest: str,
    blob_hash: str,
) -> bool:
    if closure.kind == "commit":
        closing = closure.closing_commit
        return closing is not None and (closing == commit or closing in ancestors)
    if closure.kind != "environment":
        return False
    if _environment_matches(
        closure,
        source_digest=source_digest,
        manifest_digest=manifest_digest,
        fixture_digest=fixture_digest,
        flow_digest=flow_digest,
        blob_hash=blob_hash,
    ):
        return True
    if closure.recorded_commit != commit:
        return False
    return not (
        closure.recorded_branch is not None
        and branch is not None
        and closure.recorded_branch != branch
    )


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
    closures: Sequence[LessonClosure] = (),
    branch: str | None = None,
) -> bool:
    if lesson.kind not in RUNTIME_KINDS:
        return False
    if lesson.repo_id != repo_id or lesson.app_id != app_id:
        return False
    if lesson.valid_from_commit != commit and lesson.valid_from_commit not in ancestors:
        return False
    if any(
        closure_applies(
            closure,
            commit=commit,
            ancestors=ancestors,
            branch=branch,
            source_digest=source_digest,
            manifest_digest=manifest_digest,
            fixture_digest=fixture_digest,
            flow_digest=flow_digest,
            blob_hash=blob_hash,
        )
        for closure in closures
    ):
        return False
    return (
        lesson.source_digest == source_digest
        and lesson.manifest_digest == manifest_digest
        and lesson.fixture_digest == fixture_digest
        and lesson.flow_digest == flow_digest
        and lesson.blob_hash == blob_hash
    )


def close_at_commit(
    lesson: RuntimeLesson,
    *,
    closing_commit: str,
    closing_id: str,
    recorded_branch: str | None = None,
) -> LessonClosure:
    del lesson
    return LessonClosure(
        kind="commit",
        closing_id=closing_id,
        closing_commit=closing_commit,
        recorded_commit=closing_commit,
        recorded_branch=recorded_branch,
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
    recorded_commit: str,
    recorded_branch: str | None = None,
) -> LessonClosure | None:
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
    if current == incoming:
        return None
    return LessonClosure(
        kind="environment",
        closing_id=closing_id,
        recorded_commit=recorded_commit,
        recorded_branch=recorded_branch,
        source_digest=source_digest,
        manifest_digest=manifest_digest,
        fixture_digest=fixture_digest,
        flow_digest=flow_digest,
        blob_hash=blob_hash,
    )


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
