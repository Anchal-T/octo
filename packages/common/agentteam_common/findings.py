from __future__ import annotations

import json
import re
from hashlib import sha256

from agentteam_contracts import AppScope, FindingSignal, TriageResult

MAX_NEW_TASKS_PER_APP_PER_DAY = 3

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
)
_HEX_ID_RE = re.compile(r"\b[0-9a-fA-F]{16,64}\b")
_NUMERIC_SEGMENT_RE = re.compile(r"^\d+$")
_LINE_SUFFIX_RE = re.compile(r":\d+$")
_EXCLUDED = {
    "external_blocked": "expected_external_denial",
    "auth_wall": "auth_wall",
    "flaky": "flaky_check",
}


def normalize_text(value: str) -> str:
    text = value.strip()
    text = _UUID_RE.sub("{id}", text)
    text = _TIMESTAMP_RE.sub("{ts}", text)
    text = _HEX_ID_RE.sub("{id}", text)
    return text


def normalize_route(route: str) -> str:
    if not route:
        return ""
    parts = []
    for segment in route.split("/"):
        if not segment:
            parts.append(segment)
            continue
        if (
            _NUMERIC_SEGMENT_RE.fullmatch(segment)
            or _UUID_RE.fullmatch(segment)
            or _HEX_ID_RE.fullmatch(segment)
        ):
            parts.append("{id}")
        else:
            parts.append(normalize_text(segment))
    return "/".join(parts)


def normalize_frame(frame: str) -> str:
    parts = []
    for raw in frame.split("|"):
        item = raw.strip()
        if not item:
            continue
        item = _LINE_SUFFIX_RE.sub("", item)
        parts.append(normalize_text(item))
    return "|".join(parts)


def fingerprint_signal(
    scope: AppScope,
    signal: FindingSignal,
    *,
    environment_digest: str,
    source_sha: str,
) -> str:
    # source_sha is occurrence metadata only; recurrence across commits must link.
    del source_sha
    material = json.dumps(
        [
            scope.repo_id,
            scope.app_id,
            signal.kind,
            normalize_route(signal.route),
            normalize_text(signal.flow_id),
            normalize_text(signal.assertion),
            normalize_text(signal.error_code),
            signal.status_code,
            normalize_frame(signal.top_frame),
            normalize_frame(signal.stack_signature),
            normalize_text(signal.fixture_id),
            environment_digest,
        ],
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return sha256(material.encode()).hexdigest()


def classify_signal(signal: FindingSignal) -> tuple[str, bool, str | None]:
    excluded = _EXCLUDED.get(signal.kind)
    if excluded is not None:
        return excluded, False, excluded
    if signal.status_code in {401, 403}:
        return "auth_wall", False, "auth_wall"
    if signal.kind == "assertion" and not signal.reproduced:
        return "app_defect", False, "unreproduced_assertion"
    return "app_defect", True, None


def deterministic_triage(signal: FindingSignal) -> TriageResult:
    high = signal.kind in {"process", "health", "exception"} or (
        signal.status_code is not None and signal.status_code >= 500
    )
    summary = (
        f"{signal.kind} {signal.assertion or signal.route or signal.flow_id or signal.error_code}"
    ).strip()[:300] or signal.kind
    return TriageResult(
        kind="bug",
        priority="high" if high else "medium",
        summary=summary,
        area="unknown",
    )
