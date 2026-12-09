import base64

import httpx
import pytest
from agentteam_common import stable_id
from agentteam_contracts import AppScope

from services.memory.app import main
from services.memory.app.namespace import (
    NamespaceError,
    NamespaceStore,
    admit_new_app,
    index_cache_file,
)
from services.memory.app.scip_indexer import ScipIndexer

COMMIT = "a" * 40
CLAIM = "same claim"


def test_scoped_records_artifacts_and_index_do_not_cross_apps(tmp_path):
    store = NamespaceStore(tmp_path / "catalog")
    legacy_id = store.write_legacy("run-1:issue", CLAIM, COMMIT)
    assert legacy_id == stable_id("ev", "run-1:issue")
    alpha = AppScope(app_id="alpha", repo_id=11)
    beta = AppScope(app_id="beta", repo_id=22)
    alpha_id = store.write_record(alpha, "run-1:issue", CLAIM, COMMIT)
    beta_id = store.write_record(beta, "run-1:issue", CLAIM, COMMIT)

    assert [record.id for record in store.query(alpha, CLAIM, COMMIT)] == [alpha_id]
    assert [record.id for record in store.query(beta, CLAIM, COMMIT)] == [beta_id]
    assert [record.id for record in store.query_legacy(CLAIM, COMMIT)] == [legacy_id]
    assert alpha_id != beta_id != legacy_id

    proposal = store.write_proposal(alpha, "proposal-1", "assert_fact", CLAIM, COMMIT)
    assert store.proposals(beta) == []
    assert store.proposals(alpha) == [proposal]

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

    for action in ("retrieval", "proposals", "execution"):
        with pytest.raises(NamespaceError, match=action):
            admit_new_app(None, action)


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
