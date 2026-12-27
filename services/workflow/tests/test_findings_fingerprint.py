"""V7 fingerprinting is deterministic and runs with zero model calls."""

from agentteam_common.findings import fingerprint_signal, normalize_text
from agentteam_contracts import AppScope, FindingSignal

ALPHA = AppScope(app_id="demo-app", repo_id=11)
BETA = AppScope(app_id="other-app", repo_id=22)
ENV = "c" * 64


def signal(**overrides):
    payload = {
        "kind": "assertion",
        "occurrence_key": "occ-1",
        "route": "/items/42/edit",
        "flow_id": "edit-item",
        "assertion": "saved title is visible",
        "error_code": "AssertionError",
        "status_code": 500,
        "top_frame": "app/views.py:save_item:42",
        "stack_signature": "app/views.py:save_item:42|app/main.py:handle:10",
        "reproduced": True,
        "fixture_id": "seed-v1",
    }
    payload.update(overrides)
    return FindingSignal.model_validate(payload)


def test_normalize_text_strips_variable_ids_and_timestamps():
    raw = (
        "user 123e4567-e89b-12d3-a456-426614174000 failed at "
        "2026-12-23T06:42:00Z on /items/99"
    )
    normalized = normalize_text(raw)
    assert "123e4567-e89b-12d3-a456-426614174000" not in normalized
    assert "2026-12-23T06:42:00Z" not in normalized
    assert "{id}" in normalized
    assert "{ts}" in normalized


def test_fingerprint_ignores_commit_sha_and_dynamic_ids():
    first = fingerprint_signal(
        ALPHA,
        signal(route="/items/42/edit", occurrence_key="a"),
        environment_digest=ENV,
        source_sha="a" * 40,
    )
    second = fingerprint_signal(
        ALPHA,
        signal(
            route="/items/99/edit",
            occurrence_key="b",
            top_frame="app/views.py:save_item:88",
            stack_signature="app/views.py:save_item:88|app/main.py:handle:77",
        ),
        environment_digest=ENV,
        source_sha="b" * 40,
    )
    assert first == second
    assert len(first) == 64


def test_fingerprint_keeps_distinct_assertion_frame_and_status():
    base = fingerprint_signal(ALPHA, signal(), environment_digest=ENV, source_sha="a" * 40)
    other_assertion = fingerprint_signal(
        ALPHA,
        signal(assertion="deleted row is gone"),
        environment_digest=ENV,
        source_sha="a" * 40,
    )
    other_frame = fingerprint_signal(
        ALPHA,
        signal(
            top_frame="app/views.py:delete_item:42",
            stack_signature="app/views.py:delete_item:42|app/main.py:handle:10",
        ),
        environment_digest=ENV,
        source_sha="a" * 40,
    )
    other_status = fingerprint_signal(
        ALPHA,
        signal(status_code=503),
        environment_digest=ENV,
        source_sha="a" * 40,
    )
    assert len({base, other_assertion, other_frame, other_status}) == 4


def test_fingerprint_does_not_collide_when_fields_contain_separators():
    left = fingerprint_signal(
        ALPHA,
        signal(assertion="foo", error_code="bar|baz"),
        environment_digest=ENV,
        source_sha="a" * 40,
    )
    right = fingerprint_signal(
        ALPHA,
        signal(assertion="foo|bar", error_code="baz"),
        environment_digest=ENV,
        source_sha="a" * 40,
    )
    stack_left = fingerprint_signal(
        ALPHA,
        signal(stack_signature="save|handle", fixture_id="seed-v1"),
        environment_digest=ENV,
        source_sha="a" * 40,
    )
    stack_right = fingerprint_signal(
        ALPHA,
        signal(stack_signature="save", fixture_id="handle|seed-v1"),
        environment_digest=ENV,
        source_sha="a" * 40,
    )
    assert left != right
    assert stack_left != stack_right


def test_fingerprint_is_scoped_to_app_and_repo():
    alpha = fingerprint_signal(
        ALPHA, signal(), environment_digest=ENV, source_sha="a" * 40
    )
    beta = fingerprint_signal(
        BETA, signal(), environment_digest=ENV, source_sha="a" * 40
    )
    assert alpha != beta
