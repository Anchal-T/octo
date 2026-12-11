import base64
import dataclasses
import json

import httpx
import pytest
from agentteam_common import Settings, stable_id
from agentteam_contracts import AppScope, ObservationBatch

from services.memory.app import main
from services.memory.app.namespace import (
    NamespaceConflict,
    NamespaceError,
    NamespaceMiss,
    NamespaceStore,
    NamespaceUnreadable,
    _parse_observation,
    _read_observation,
    index_cache_file,
)
from services.memory.app.scip_indexer import ScipIndexer
from services.memory.app.store import MemoryStore

COMMIT = "a" * 40
CLAIM = "same claim"


def test_scoped_records_artifacts_and_index_do_not_cross_apps(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    alpha = AppScope(app_id="alpha", repo_id=11)
    beta = AppScope(app_id="beta", repo_id=22)
    alpha_id = store.write_record(alpha, "run-1:issue", CLAIM, COMMIT)
    beta_id = store.write_record(beta, "run-1:issue", CLAIM, COMMIT)

    assert [record.id for record in store.query(alpha, CLAIM, COMMIT)] == [alpha_id]
    assert [record.id for record in store.query(beta, CLAIM, COMMIT)] == [beta_id]
    # Scoped ids are scope-derived, distinct from the legacy bare-key hash.
    assert alpha_id != beta_id != stable_id("ev", "run-1:issue")

    store.write_proposal(alpha, "proposal-1", "assert_fact", CLAIM, COMMIT)

    digest = store.write_artifact(alpha, b"fixture-bytes")
    assert store.read_artifact(alpha, digest) == b"fixture-bytes"
    with pytest.raises(NamespaceError):
        store.read_artifact(beta, digest)

    cache = tmp_path / "scip"
    assert index_cache_file(cache, COMMIT, None) == cache / COMMIT / "index.json"
    alpha_index = index_cache_file(cache, COMMIT, alpha)
    beta_index = index_cache_file(cache, COMMIT, beta)
    assert alpha_index != beta_index
    assert "apps" in alpha_index.parts
    assert "apps" not in index_cache_file(cache, COMMIT, None).parts
    legacy = ScipIndexer(tmp_path, cache, "sqlparse")
    scoped = ScipIndexer(tmp_path, cache, "sqlparse", namespace=alpha)
    assert legacy.cache_path(COMMIT) == cache / COMMIT / "index.json"
    assert scoped.cache_path(COMMIT) == alpha_index


def test_production_memory_store_wires_scoped_scip_indexer(tmp_path):
    alpha = AppScope(app_id="alpha", repo_id=11)
    cache = tmp_path / "scip-cache"
    settings = Settings(
        scip_repo_path=str(tmp_path / "repo"),
        scip_project_name="demo",
        scip_cache_dir=str(cache),
        app_namespace_dir=str(tmp_path / "catalog"),
    )
    unscoped = MemoryStore(settings)
    assert unscoped.scip_indexer is not None
    assert unscoped.scip_indexer.cache_path(COMMIT) == cache / COMMIT / "index.json"

    scoped = MemoryStore(settings, app_scope=alpha)
    assert scoped.scip_indexer is not None
    assert scoped.scip_indexer.cache_path(COMMIT) == (
        cache / "apps" / "11" / "alpha" / COMMIT / "index.json"
    )

    via_factory = unscoped.scip_indexer_for_scope(alpha)
    assert via_factory is not None
    assert via_factory.cache_path(COMMIT) == scoped.scip_indexer.cache_path(COMMIT)


def test_idempotency_replay_and_conflict_including_op(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    alpha = AppScope(app_id="alpha", repo_id=11)

    proposal_id = store.write_proposal(
        alpha, "proposal-1", "assert_fact", CLAIM, COMMIT
    )
    # Identical reuse replays the same id.
    assert (
        store.write_proposal(alpha, "proposal-1", "assert_fact", CLAIM, COMMIT)
        == proposal_id
    )
    # Same key, different op: conflict, original preserved.
    with pytest.raises(NamespaceConflict):
        store.write_proposal(alpha, "proposal-1", "close_fact", CLAIM, COMMIT)
    stored = json.loads(
        (
            tmp_path
            / "catalog"
            / "apps"
            / "11"
            / "alpha"
            / "proposals"
            / f"{proposal_id}.json"
        ).read_text(encoding="utf-8")
    )
    assert stored["op"] == "assert_fact"

    record_id = store.write_record(alpha, "run-1", CLAIM, COMMIT)
    assert store.write_record(alpha, "run-1", CLAIM, COMMIT) == record_id
    with pytest.raises(NamespaceConflict):
        store.write_record(alpha, "run-1", "different claim", COMMIT)


@pytest.mark.anyio
async def test_namespace_api_rejects_a_missing_scope_and_isolates_reads(tmp_path):
    main.namespace_store = NamespaceStore(tmp_path / "catalog")
    alpha = {"app_id": "alpha", "repo_id": 11}
    beta = {"app_id": "beta", "repo_id": 22}
    body = {
        "idempotency_key": "run-1:issue",
        "claim": CLAIM,
        "commit": COMMIT,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as client:
        missing = await client.post("/v1/apps/records/query", json=body)
        assert missing.status_code == 422
        missing_proposal = await client.post(
            "/v1/apps/proposals",
            json={"op": "assert_fact", **body},
        )
        assert missing_proposal.status_code == 422
        ambiguous = await client.post(
            "/v1/apps/admission",
            json={"scope": {"app_id": "alpha", "repo_id": 0}},
        )
        assert ambiguous.status_code == 422

        created = await client.post("/v1/apps/records", json={"scope": alpha, **body})
        other = await client.post("/v1/apps/records", json={"scope": beta, **body})
        assert created.status_code == 201
        assert other.status_code == 201
        found = await client.post(
            "/v1/apps/records/query",
            json={"scope": alpha, "claim": CLAIM, "commit": COMMIT},
        )
        assert found.status_code == 200
        assert [record["id"] for record in found.json()["records"]] == [
            created.json()["id"]
        ]
        assert created.json()["id"] != other.json()["id"]

        artifact = await client.post(
            "/v1/apps/artifacts",
            json={
                "scope": alpha,
                "content_base64": base64.b64encode(b"bytes").decode(),
            },
        )
        assert artifact.status_code == 201
        hidden = await client.get(
            f"/v1/apps/artifacts/{artifact.json()['digest']}",
            params=beta,
        )
        assert hidden.status_code == 404
        visible = await client.get(
            f"/v1/apps/artifacts/{artifact.json()['digest']}",
            params=alpha,
        )
        assert visible.status_code == 200
        assert base64.b64decode(visible.json()["content_base64"]) == b"bytes"

        # Same idempotency key with a different op is a 409, not an overwrite.
        first_proposal = await client.post(
            "/v1/apps/proposals",
            json={"scope": alpha, "op": "assert_fact", **body},
        )
        assert first_proposal.status_code == 201
        conflict = await client.post(
            "/v1/apps/proposals",
            json={"scope": alpha, "op": "close_fact", **body},
        )
        assert conflict.status_code == 409


@pytest.mark.anyio
async def test_namespace_routes_return_503_when_unconfigured(monkeypatch):
    monkeypatch.delenv("APP_NAMESPACE_DIR", raising=False)
    monkeypatch.setattr(main, "namespace_store", None)
    monkeypatch.setattr(
        main.store,
        "settings",
        dataclasses.replace(main.store.settings, app_namespace_dir=None),
    )
    alpha = {"app_id": "alpha", "repo_id": 11}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as client:
        admission = await client.post("/v1/apps/admission", json={"scope": alpha})
        assert admission.status_code == 503
        records = await client.post(
            "/v1/apps/records",
            json={
                "scope": alpha,
                "idempotency_key": "run-1",
                "claim": CLAIM,
                "commit": COMMIT,
            },
        )
        assert records.status_code == 503
        proposals = await client.post(
            "/v1/apps/proposals",
            json={
                "scope": alpha,
                "idempotency_key": "run-1",
                "op": "assert_fact",
                "claim": CLAIM,
                "commit": COMMIT,
            },
        )
        assert proposals.status_code == 503
        artifact = await client.post(
            "/v1/apps/artifacts",
            json={
                "scope": alpha,
                "content_base64": base64.b64encode(b"bytes").decode(),
            },
        )
        assert artifact.status_code == 503


def _observation_batch(scope):
    return ObservationBatch(
        scope=scope,
        source_sha="a" * 40,
        manifest_digest="b" * 64,
        environment_digest="c" * 64,
        run_id="run-1",
        producer="supervisor",
        collection_id="collection-1",
        collected_at="2026-12-11T10:00:00+00:00",
        observations=[{"kind": "health", "probe_id": "readiness", "healthy": True}],
    )


def test_read_observation_rejects_invalid_id_and_wrong_scope(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    alpha = AppScope(app_id="alpha", repo_id=11)
    beta = AppScope(app_id="beta", repo_id=22)
    observation_id = store.write_observation(_observation_batch(alpha))

    with pytest.raises(NamespaceError, match="invalid observation id"):
        store.read_observation(alpha, "not-an-observation-id")
    with pytest.raises(NamespaceMiss):
        store.read_observation(beta, observation_id)
    assert store.read_observation(alpha, observation_id).id == observation_id


def test_read_observation_tampered_id_is_a_miss(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    alpha = AppScope(app_id="alpha", repo_id=11)
    observation_id = store.write_observation(_observation_batch(alpha))
    stored_path = next((tmp_path / "catalog").rglob(f"{observation_id}.json"))
    payload = json.loads(stored_path.read_text(encoding="utf-8"))
    payload["id"] = "obs-" + "0" * 64
    stored_path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")

    with pytest.raises(NamespaceMiss):
        store.read_observation(alpha, observation_id)


def test_unreadable_observation_helpers_raise_unreadable(tmp_path):
    with pytest.raises(NamespaceUnreadable):
        _read_observation(tmp_path / "missing.json")
    with pytest.raises(NamespaceUnreadable):
        _parse_observation(b"not json")


def test_write_observation_over_corrupt_record_is_unreadable(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    alpha = AppScope(app_id="alpha", repo_id=11)
    batch = _observation_batch(alpha)
    observation_id = store.write_observation(batch)
    stored_path = next((tmp_path / "catalog").rglob(f"{observation_id}.json"))
    stored_path.write_bytes(b"corrupt")

    with pytest.raises(NamespaceUnreadable):
        store.write_observation(batch)
    with pytest.raises(NamespaceUnreadable):
        store.read_observation(alpha, observation_id)
