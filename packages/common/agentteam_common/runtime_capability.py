from __future__ import annotations

from dataclasses import dataclass, field

CAPABILITY_LABELS = (
    "unsupported",
    "unbuildable",
    "needs-secret",
    "auth-wall",
    "degraded-externals",
    "ready",
)


@dataclass(frozen=True)
class CapabilityEvidence:
    unsupported_reason: str | None = None
    build_failed: bool = False
    build_reason: str | None = None
    missing_secrets: tuple[str, ...] = ()
    auth_wall: bool = False
    degraded_externals: tuple[str, ...] = ()
    probe_ok: bool = False
    http_status: int | None = None
    checked: tuple[str, ...] = ()
    extra_reasons: tuple[str, ...] = field(default_factory=tuple)


def classify_capability(evidence: CapabilityEvidence) -> dict[str, object]:
    """Return an honest capability label from structured evidence.

    A successful HTTP probe alone cannot produce ``ready`` when a required
    secret, auth wall, unsupported capability, or failed build is present.
    """
    reasons: list[str] = []
    if evidence.unsupported_reason:
        reasons.append(evidence.unsupported_reason)
        label = "unsupported"
    elif evidence.build_failed:
        reasons.append(evidence.build_reason or "supported source build failed")
        label = "unbuildable"
    elif evidence.missing_secrets:
        reasons.append(
            "missing secret references: " + ", ".join(evidence.missing_secrets)
        )
        label = "needs-secret"
    elif evidence.auth_wall:
        reasons.append("required journeys need authentication octo cannot bootstrap")
        label = "auth-wall"
    elif evidence.degraded_externals:
        reasons.append(
            "local flows ran with stubbed or disabled externals: "
            + ", ".join(evidence.degraded_externals)
        )
        label = "degraded-externals"
    elif evidence.probe_ok:
        reasons.append("approved source built and declared baseline checks passed")
        label = "ready"
    else:
        reasons.append("baseline probe did not succeed")
        label = "unbuildable"
    reasons.extend(evidence.extra_reasons)
    if evidence.http_status is not None:
        reasons.append(f"http_status={evidence.http_status}")
    return {
        "label": label,
        "reasons": reasons,
        "checked": list(evidence.checked),
        "http_status": evidence.http_status,
        "probe_ok": evidence.probe_ok,
    }
