from agentteam_common.runtime_capability import (
    CapabilityEvidence,
    classify_capability,
)


def test_http_200_cannot_override_secret_or_auth_blocks():
    secret = classify_capability(
        CapabilityEvidence(
            missing_secrets=("API_TOKEN",),
            probe_ok=True,
            http_status=200,
            checked=("http:/",),
        )
    )
    auth = classify_capability(
        CapabilityEvidence(
            auth_wall=True,
            probe_ok=True,
            http_status=200,
            checked=("http:/",),
        )
    )
    assert secret["label"] == "needs-secret"
    assert auth["label"] == "auth-wall"
    assert secret["label"] != "ready"
    assert auth["label"] != "ready"


def test_capability_precedence_covers_all_six_labels():
    cases = [
        (
            CapabilityEvidence(unsupported_reason="compose is unsupported"),
            "unsupported",
        ),
        (
            CapabilityEvidence(build_failed=True, build_reason="docker build failed"),
            "unbuildable",
        ),
        (CapabilityEvidence(missing_secrets=("DB_PASSWORD",), probe_ok=True), "needs-secret"),
        (CapabilityEvidence(auth_wall=True, probe_ok=True), "auth-wall"),
        (
            CapabilityEvidence(
                degraded_externals=("bookmark-fetch",),
                probe_ok=True,
                http_status=200,
            ),
            "degraded-externals",
        ),
        (
            CapabilityEvidence(probe_ok=True, http_status=200, checked=("http:/",)),
            "ready",
        ),
    ]
    labels = []
    for evidence, expected in cases:
        result = classify_capability(evidence)
        assert result["label"] == expected
        labels.append(result["label"])
    assert labels == [
        "unsupported",
        "unbuildable",
        "needs-secret",
        "auth-wall",
        "degraded-externals",
        "ready",
    ]


def test_unsupported_outranks_a_failed_build_and_missing_secret():
    result = classify_capability(
        CapabilityEvidence(
            unsupported_reason="windows desktop target",
            build_failed=True,
            missing_secrets=("TOKEN",),
            probe_ok=True,
            http_status=200,
        )
    )
    assert result["label"] == "unsupported"
