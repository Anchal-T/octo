from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
)

from .models import AppScope, TriageResult

_SafeIdentifier = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,95}$",
        min_length=1,
        max_length=96,
    ),
]
_Sha = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Fingerprint = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

FindingSignalKind = Literal[
    "assertion",
    "http",
    "health",
    "process",
    "exception",
    "external_blocked",
    "auth_wall",
    "flaky",
]
FindingClassification = Literal[
    "app_defect",
    "expected_external_denial",
    "auth_wall",
    "flaky_check",
]
FindingAdmission = Literal[
    "queued",
    "updated",
    "deferred",
    "excluded",
    "regression",
]
TaskStatus = Literal["queued", "deferred", "running", "resolved"]
RuntimeProfile = Literal[
    "ready",
    "degraded-externals",
    "needs-secret",
    "auth-wall",
    "unbuildable",
    "unsupported",
]


class _FindingModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    try:
        return value.astimezone(UTC)
    except OverflowError as error:
        raise ValueError("timestamp is out of range") from error


class FindingSignal(_FindingModel):
    kind: FindingSignalKind
    occurrence_key: _SafeIdentifier
    route: str = Field(default="", max_length=500)
    flow_id: str = Field(default="", max_length=96)
    assertion: str = Field(default="", max_length=500)
    error_code: str = Field(default="", max_length=96)
    status_code: StrictInt | None = Field(default=None, ge=100, le=599)
    top_frame: str = Field(default="", max_length=300)
    stack_signature: str = Field(default="", max_length=1000)
    reproduced: StrictBool = False
    fixture_id: str = Field(default="", max_length=96)


class FindingIngestRequest(_FindingModel):
    schema_version: Literal[1] = 1
    scope: AppScope
    source_sha: _Sha
    manifest_digest: _Digest
    environment_digest: _Digest
    run_id: _SafeIdentifier
    cycle_id: _SafeIdentifier
    producer: _SafeIdentifier
    collection_id: _SafeIdentifier
    seen_at: datetime
    profile: RuntimeProfile = "ready"
    signals: list[FindingSignal] = Field(min_length=1, max_length=64)

    @field_validator("seen_at", mode="after")
    @classmethod
    def normalize_seen_at(cls, value: datetime) -> datetime:
        return _aware_utc(value)


class FindingOccurrenceWrite(_FindingModel):
    schema_version: Literal[1] = 1
    scope: AppScope
    source_sha: _Sha
    manifest_digest: _Digest
    environment_digest: _Digest
    run_id: _SafeIdentifier
    cycle_id: _SafeIdentifier
    producer: _SafeIdentifier
    collection_id: _SafeIdentifier
    seen_at: datetime
    profile: RuntimeProfile = "ready"
    fingerprint: _Fingerprint
    classification: FindingClassification
    admission_eligible: StrictBool
    triage: TriageResult
    signal: FindingSignal

    @field_validator("seen_at", mode="after")
    @classmethod
    def normalize_seen_at(cls, value: datetime) -> datetime:
        return _aware_utc(value)


class FindingUpsertResult(_FindingModel):
    occurrence_id: str = Field(pattern=r"^occ-[0-9a-f]{64}$")
    finding_id: str = Field(pattern=r"^fnd-[0-9a-f]{64}$")
    fingerprint: _Fingerprint
    task_id: str | None = Field(default=None, pattern=r"^tsk-[0-9a-f]{64}$")
    admission: FindingAdmission
    reason: str | None = None
    regression_of: str | None = Field(default=None, pattern=r"^tsk-[0-9a-f]{64}$")
    occurrence_count: StrictInt = Field(ge=1)
    model_calls: Literal[0] = 0


class FindingIngestResult(_FindingModel):
    items: list[FindingUpsertResult]
    issue_writes: Literal[0] = 0
    model_calls: Literal[0] = 0


class MaintenanceTask(_FindingModel):
    task_id: str = Field(pattern=r"^tsk-[0-9a-f]{64}$")
    finding_id: str = Field(pattern=r"^fnd-[0-9a-f]{64}$")
    fingerprint: _Fingerprint
    status: TaskStatus
    attempt: StrictInt = Field(ge=1, le=99)
    occurrence_count: StrictInt = Field(ge=1)
    deferred_reason: str | None = None
    regression_of: str | None = Field(default=None, pattern=r"^tsk-[0-9a-f]{64}$")
    triage: TriageResult
    issue_id: None = None


class MaintenanceQueue(_FindingModel):
    tasks: list[MaintenanceTask]
    issue_writes: Literal[0] = 0


class TaskActionRequest(_FindingModel):
    scope: AppScope
    task_id: str = Field(pattern=r"^tsk-[0-9a-f]{64}$")


class TaskLaunchResult(_FindingModel):
    task_id: str = Field(pattern=r"^tsk-[0-9a-f]{64}$")
    launch_id: str = Field(pattern=r"^lnch-[0-9a-f]{64}$")
    launch_count: StrictInt = Field(ge=1)
    status: TaskStatus


class TaskResolveResult(_FindingModel):
    task_id: str = Field(pattern=r"^tsk-[0-9a-f]{64}$")
    finding_id: str = Field(pattern=r"^fnd-[0-9a-f]{64}$")
    status: Literal["resolved"] = "resolved"
