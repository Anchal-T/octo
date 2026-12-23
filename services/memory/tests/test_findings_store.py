"""Memory is the single writer for namespaced finding/task JSON records."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from agentteam_common.findings import fingerprint_signal
from agentteam_contracts import AppScope, FindingOccurrenceWrite, FindingSignal

from services.memory.app.namespace import NamespaceConflict, NamespaceStore

ALPHA = AppScope(app_id="alpha", repo_id=11)
BETA = AppScope(app_id="beta", repo_id=22)
ENV = "c" * 64


def occurrence(**overrides):
    signal = overrides.pop("signal", None) or {
        "kind": "assertion",
        "occurrence_key": "occ-1",
        "route": "/items/{id}/edit",
        "flow_id": "edit-item",
        "assertion": "saved title is visible",
        "error_code": "AssertionError",
        "status_code": 500,
        "top_frame": "app/views.py:save_item",
        "stack_signature": "app/views.py:save_item|app/main.py:handle",
        "reproduced": True,
        "fixture_id": "seed-v1",
    }
    scope = overrides.get("scope", ALPHA)
    payload = {
        "scope": scope,
        "source_sha": "a" * 40,
        "manifest_digest": "b" * 64,
        "environment_digest": ENV,
        "run_id": "run-1",
        "cycle_id": "cycle-1",
        "producer": "collector",
        "collection_id": "collection-1",
        "seen_at": "2026-12-23T10:00:00+00:00",
        "profile": "ready",
        "classification": "app_defect",
        "admission_eligible": True,
        "triage": {
            "kind": "bug",
            "priority": "high",
            "summary": "assertion failed on edit-item",
            "area": "unknown",
        },
        "signal": signal,
    }
    payload.update(overrides)
    parsed_signal = FindingSignal.model_validate(payload["signal"])
    scope_value = payload["scope"]
    scope = (
        scope_value
        if isinstance(scope_value, AppScope)
        else AppScope.model_validate(scope_value)
    )
    payload["fingerprint"] = fingerprint_signal(
        scope,
        parsed_signal,
        environment_digest=payload["environment_digest"],
        source_sha=payload["source_sha"],
    )
    return FindingOccurrenceWrite.model_validate(payload)


def test_repeated_occurrences_share_one_active_task(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    first = store.upsert_finding(occurrence())
    second = store.upsert_finding(
        occurrence(
            run_id="run-2",
            collection_id="collection-2",
            source_sha="b" * 40,
            signal={
                **occurrence().signal.model_dump(),
                "occurrence_key": "occ-2",
            },
        )
    )
    replay = store.upsert_finding(occurrence())

    assert first.occurrence_id != second.occurrence_id
    assert first.task_id == second.task_id
    assert replay.occurrence_id == first.occurrence_id
    queued = store.list_maintenance_queue(ALPHA)
    assert len(queued.tasks) == 1
    assert queued.tasks[0].occurrence_count == 2


def test_memory_recomputes_admission_and_ignores_caller_eligibility(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    result = store.upsert_finding(
        occurrence(
            classification="app_defect",
            admission_eligible=True,
            signal={
                **occurrence().signal.model_dump(),
                "kind": "auth_wall",
                "occurrence_key": "auth-1",
            },
        )
    )
    assert result.task_id is None
    assert result.admission == "excluded"
    assert store.list_maintenance_queue(ALPHA).tasks == []


def test_crash_before_occurrence_receipt_does_not_double_count(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    first = store.upsert_finding(occurrence())
    finding_path = next((tmp_path / "catalog").rglob("fnd-*.json"))
    occurrence_path = next((tmp_path / "catalog").rglob("occ-*.json"))
    occurrence_path.unlink()
    replay = store.upsert_finding(occurrence())
    finding = json.loads(finding_path.read_text())
    assert replay.occurrence_id == first.occurrence_id
    assert finding["occurrence_count"] == 1


def test_excluded_classification_creates_finding_without_task(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    result = store.upsert_finding(
        occurrence(
            classification="expected_external_denial",
            admission_eligible=False,
            signal={
                **occurrence().signal.model_dump(),
                "kind": "external_blocked",
                "occurrence_key": "ext-1",
            },
        )
    )
    assert result.task_id is None
    assert result.admission == "excluded"
    assert store.list_maintenance_queue(ALPHA).tasks == []


def test_daily_cap_defers_fourth_new_task(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    results = []
    for index in range(4):
        results.append(
            store.upsert_finding(
                occurrence(
                    collection_id=f"collection-{index}",
                    signal={
                        **occurrence().signal.model_dump(),
                        "occurrence_key": f"occ-{index}",
                        "assertion": f"assertion {index}",
                    },
                )
            )
        )
    admissions = [item.admission for item in results]
    assert admissions.count("queued") == 3
    assert admissions[-1] == "deferred"
    assert results[-1].reason == "daily_task_cap"
    queue = store.list_maintenance_queue(ALPHA)
    assert {item.status for item in queue.tasks} == {"queued", "deferred"}


def test_findings_do_not_cross_apps_and_launch_is_idempotent(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    alpha = store.upsert_finding(occurrence())
    beta = store.upsert_finding(occurrence(scope=BETA))
    assert alpha.task_id != beta.task_id
    first = store.launch_task(ALPHA, alpha.task_id)
    second = store.launch_task(ALPHA, alpha.task_id)
    assert first.launch_id == second.launch_id
    assert first.launch_count == second.launch_count == 1
    store.resolve_task(ALPHA, alpha.task_id)
    regression = store.upsert_finding(
        occurrence(
            collection_id="collection-regress",
            run_id="run-regress",
            signal={
                **occurrence().signal.model_dump(),
                "occurrence_key": "occ-regress",
            },
        )
    )
    assert regression.admission == "regression"
    assert regression.regression_of == alpha.task_id
    assert regression.task_id != alpha.task_id


def test_concurrent_upserts_create_one_task(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")

    def write(index):
        return store.upsert_finding(
            occurrence(
                run_id=f"run-{index}",
                collection_id=f"collection-{index}",
                signal={
                    **occurrence().signal.model_dump(),
                    "occurrence_key": f"occ-{index}",
                },
            )
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(write, range(12)))

    assert len({item.task_id for item in results}) == 1
    assert len({item.occurrence_id for item in results}) == 12
    assert store.list_maintenance_queue(ALPHA).tasks[0].occurrence_count == 12


def test_changed_occurrence_payload_conflicts(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    store.upsert_finding(occurrence())
    with pytest.raises(NamespaceConflict):
        store.upsert_finding(occurrence(source_sha="b" * 40))


def test_stored_records_are_namespaced_json_not_xtdb(tmp_path):
    root = tmp_path / "catalog"
    store = NamespaceStore(root)
    result = store.upsert_finding(occurrence())
    files = list(root.rglob("*.json"))
    assert files
    assert all("apps/11/alpha" in str(path) for path in files)
    finding = json.loads(
        next(path for path in files if path.name == f"{result.finding_id}.json").read_text()
    )
    assert finding["fingerprint"] == result.fingerprint
    assert "source_sha" not in finding["fingerprint"]
