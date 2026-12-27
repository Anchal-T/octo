"""Runtime lesson records stored through Memory's namespaced catalog.

XTDB fact kinds remain the existing P1 set. These lessons use the same
Memory service and app-namespace isolation as observations and findings.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .models import AppScope

_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Sha = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
_Safe = Annotated[
    str,
    Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,95}$", min_length=1, max_length=96),
]


class _LessonModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RuntimeLessonWrite(_LessonModel):
    scope: AppScope
    kind: Literal["incident", "flow_check", "env_quirk"]
    claim: str = Field(min_length=1, max_length=500)
    valid_from_commit: _Sha
    source_digest: _Digest
    manifest_digest: _Digest
    fixture_digest: _Digest
    flow_digest: _Digest
    file_path: str = Field(min_length=1, max_length=300)
    blob_hash: _Safe
    evidence_passed: bool = False


class RuntimeLessonRecord(RuntimeLessonWrite):
    id: str = Field(pattern=r"^les-[0-9a-f]{64}$")
    closed_by: str | None = None


class RuntimeLessonQuery(_LessonModel):
    scope: AppScope
    commit: _Sha
    ancestors: list[_Sha] = Field(default_factory=list, max_length=500)
    source_digest: _Digest
    manifest_digest: _Digest
    fixture_digest: _Digest
    flow_digest: _Digest
    blob_hash: _Safe
    branch: str | None = Field(default=None, min_length=1, max_length=200)


class RuntimeLessonQueryResult(_LessonModel):
    lessons: list[RuntimeLessonRecord]


class RuntimeLessonClose(_LessonModel):
    scope: AppScope
    lesson_id: str = Field(pattern=r"^les-[0-9a-f]{64}$")
    kind: Literal["commit", "environment"]
    closing_id: _Safe
    commit: _Sha
    branch: str | None = Field(default=None, min_length=1, max_length=200)
    source_digest: _Digest | None = None
    manifest_digest: _Digest | None = None
    fixture_digest: _Digest | None = None
    flow_digest: _Digest | None = None
    blob_hash: _Safe | None = None


class RuntimeLessonClosureRecord(RuntimeLessonClose):
    id: str = Field(pattern=r"^lcl-[0-9a-f]{64}$")
