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

from .models import AppScope

_MAX_DURATION_MS = 3_600_000
_MAX_LOG_CHARS = 4096
_MAX_OBSERVATIONS = 64

_SafeIdentifier = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,95}$",
        min_length=1,
        max_length=96,
    ),
]


# Closed and fully typed: extra fields are forbidden, and Pydantic's own
# str/int/datetime checks reject lone surrogates and non-finite numbers in
# every field, so V4 models must not re-walk payloads via Contract. Extra
# or mis-shaped values are rejected by the field checks themselves.
class _ObservationModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HealthObservation(_ObservationModel):
    kind: Literal["health"] = "health"
    probe_id: _SafeIdentifier
    healthy: StrictBool


class ProcessObservation(_ObservationModel):
    kind: Literal["process"] = "process"
    component_id: _SafeIdentifier
    event: Literal["started", "exited", "restarted"]
    exit_code: StrictInt | None = Field(
        default=None,
        ge=0,
        le=255,
        description="None means unavailable or not applicable.",
    )


class HttpObservation(_ObservationModel):
    kind: Literal["http"] = "http"
    probe_id: _SafeIdentifier
    status_code: StrictInt | None = Field(
        default=None,
        ge=100,
        le=599,
        description="None means no response was received.",
    )
    duration_ms: StrictInt = Field(ge=0, le=_MAX_DURATION_MS)
    phase: Literal["cold", "warm"]


class ExternalBlockedObservation(_ObservationModel):
    kind: Literal["external_blocked"] = "external_blocked"
    probe_id: _SafeIdentifier


class LogSample(_ObservationModel):
    kind: Literal["log"] = "log"
    text: str = Field(max_length=_MAX_LOG_CHARS, repr=False)


class LogObservation(_ObservationModel):
    kind: Literal["log"] = "log"
    line_count: StrictInt = Field(ge=0, le=_MAX_LOG_CHARS)
    taint: Literal[2] = 2


RawObservation = Annotated[
    HealthObservation
    | ProcessObservation
    | HttpObservation
    | ExternalBlockedObservation
    | LogSample,
    Field(discriminator="kind"),
]

SafeObservation = Annotated[
    HealthObservation
    | ProcessObservation
    | HttpObservation
    | ExternalBlockedObservation
    | LogObservation,
    Field(discriminator="kind"),
]


class _ObservationBatchBase(_ObservationModel):
    schema_version: Literal[1] = 1
    scope: AppScope
    source_sha: str = Field(
        pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
        description="Full source SHA (40 or 64 lowercase hex).",
    )
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    environment_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_id: _SafeIdentifier
    producer: _SafeIdentifier
    collection_id: _SafeIdentifier
    collected_at: datetime

    @field_validator("collected_at", mode="after")
    @classmethod
    def normalize_collected_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("collected_at must be timezone-aware")
        try:
            return value.astimezone(UTC)
        except OverflowError as error:
            # e.g. 0001-01-01T00:00:00+05:30 underflows UTC; reject as a
            # validation error (422) instead of leaking a 500.
            raise ValueError("collected_at is out of range") from error


class ObservationCollectRequest(_ObservationBatchBase):
    observations: list[RawObservation] = Field(
        min_length=1, max_length=_MAX_OBSERVATIONS
    )


class ObservationBatch(_ObservationBatchBase):
    observations: list[SafeObservation] = Field(
        min_length=1, max_length=_MAX_OBSERVATIONS
    )


class StoredObservationBatch(ObservationBatch):
    id: str = Field(pattern=r"^obs-[0-9a-f]{64}$")


class ObservationReceipt(_ObservationModel):
    id: str = Field(pattern=r"^obs-[0-9a-f]{64}$")
