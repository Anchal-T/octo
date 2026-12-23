import httpx
import pytest
from agentteam_contracts import (
    AppScope,
    RuntimeLessonClose,
    RuntimeLessonQuery,
    RuntimeLessonWrite,
)

from services.memory.app import main
from services.memory.app.namespace import NamespaceError, NamespaceStore

ALPHA = AppScope(app_id="alpha", repo_id=11)
BETA = AppScope(app_id="beta", repo_id=22)
DIGESTS = {
    "source_digest": "a" * 64,
    "manifest_digest": "b" * 64,
    "fixture_digest": "c" * 64,
    "flow_digest": "d" * 64,
}
CHANGED = {**DIGESTS, "manifest_digest": "e" * 64}


def _write(scope=ALPHA, **overrides) -> RuntimeLessonWrite:
    payload = {
        "scope": scope,
        "kind": "incident",
        "claim": "bookmark create failed",
        "valid_from_commit": "a" * 40,
        **DIGESTS,
        "file_path": "bookmarks/views.py",
        "blob_hash": "blob1",
        "evidence_passed": True,
    }
    payload.update(overrides)
    return RuntimeLessonWrite.model_validate(payload)


def test_persisted_lesson_is_retrieved_only_for_the_same_app(tmp_path):
    store = NamespaceStore(tmp_path)
    record = store.write_lesson(_write())
    query = RuntimeLessonQuery(
        scope=ALPHA,
        commit="c" * 40,
        ancestors=["a" * 40, "b" * 40],
        blob_hash="blob1",
        **DIGESTS,
    )
    found = store.query_lessons(query)
    assert [item.id for item in found.lessons] == [record.id]
    other = store.query_lessons(query.model_copy(update={"scope": BETA}))
    assert other.lessons == []


def test_environment_close_hides_lesson_and_revert_needs_new_evidence(tmp_path):
    store = NamespaceStore(tmp_path)
    record = store.write_lesson(_write())
    store.close_lesson(
        RuntimeLessonClose(
            scope=ALPHA,
            lesson_id=record.id,
            kind="environment",
            closing_id="env-2",
            commit="f" * 40,
            branch="feature",
            blob_hash="blob1",
            **CHANGED,
        )
    )
    hidden = RuntimeLessonQuery(
        scope=ALPHA,
        commit="f" * 40,
        ancestors=["a" * 40],
        blob_hash="blob1",
        branch="feature",
        **CHANGED,
    )
    assert store.query_lessons(hidden).lessons == []
    unrelated = RuntimeLessonQuery(
        scope=ALPHA,
        commit="a" * 40,
        ancestors=[],
        blob_hash="blob1",
        branch="main",
        **DIGESTS,
    )
    assert [item.id for item in store.query_lessons(unrelated).lessons] == [record.id]
    try:
        store.write_lesson(_write(evidence_passed=False, valid_from_commit="d" * 40))
        raise AssertionError("reassert without evidence must fail")
    except NamespaceError:
        pass
    revived = store.write_lesson(_write(valid_from_commit="d" * 40))
    later = store.query_lessons(
        unrelated.model_copy(update={"commit": "d" * 40, "ancestors": ["a" * 40]})
    )
    assert revived.id in {item.id for item in later.lessons}


def test_commit_closure_hides_descendant_and_not_unrelated_branch(tmp_path):
    store = NamespaceStore(tmp_path)
    record = store.write_lesson(_write())
    store.close_lesson(
        RuntimeLessonClose(
            scope=ALPHA,
            lesson_id=record.id,
            kind="commit",
            closing_id="fix-1",
            commit="b" * 40,
            branch="main",
        )
    )
    descendant = RuntimeLessonQuery(
        scope=ALPHA,
        commit="c" * 40,
        ancestors=["a" * 40, "b" * 40],
        blob_hash="blob1",
        branch="main",
        **DIGESTS,
    )
    assert store.query_lessons(descendant).lessons == []
    unrelated = RuntimeLessonQuery(
        scope=ALPHA,
        commit="e" * 40,
        ancestors=["a" * 40],
        blob_hash="blob1",
        branch="other",
        **DIGESTS,
    )
    assert [item.id for item in store.query_lessons(unrelated).lessons] == [record.id]


def test_lesson_write_requires_explicit_evidence(tmp_path):
    store = NamespaceStore(tmp_path)
    request = RuntimeLessonWrite.model_validate(
        {
            "scope": ALPHA,
            "kind": "incident",
            "claim": "bookmark create failed",
            "valid_from_commit": "a" * 40,
            **DIGESTS,
            "file_path": "bookmarks/views.py",
            "blob_hash": "blob1",
        }
    )
    with pytest.raises(NamespaceError, match="evidence"):
        store.write_lesson(request)


class _StubDag:
    def __init__(self, ancestors: dict[str, frozenset[str]]) -> None:
        self.commits = {sha: object() for sha in ancestors}
        self._ancestors = ancestors

    def ancestors(self, sha: str) -> frozenset[str]:
        return self._ancestors[sha]


@pytest.mark.anyio
async def test_http_lesson_query_uses_memory_dag_ancestry(tmp_path, monkeypatch):
    catalog = NamespaceStore(tmp_path / "catalog")
    main.namespace_store = catalog
    record = catalog.write_lesson(_write())
    catalog.close_lesson(
        RuntimeLessonClose(
            scope=ALPHA,
            lesson_id=record.id,
            kind="environment",
            closing_id="env-2",
            commit="f" * 40,
            branch="feature",
            blob_hash="blob1",
            **CHANGED,
        )
    )
    descendant = "c" * 40
    unrelated = "e" * 40
    monkeypatch.setattr(
        main.store,
        "get_dag",
        lambda: _StubDag(
            {
                "a" * 40: frozenset({"a" * 40}),
                descendant: frozenset({"a" * 40, "b" * 40, descendant}),
                unrelated: frozenset({"a" * 40, unrelated}),
                "f" * 40: frozenset({"a" * 40, "f" * 40}),
            }
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as client:
        hidden = await client.post(
            "/v1/apps/lessons/query",
            json={
                "scope": {"app_id": "alpha", "repo_id": 11},
                "commit": "f" * 40,
                "ancestors": [],
                "blob_hash": "blob1",
                "branch": "feature",
                **CHANGED,
            },
        )
        visible = await client.post(
            "/v1/apps/lessons/query",
            json={
                "scope": {"app_id": "alpha", "repo_id": 11},
                "commit": unrelated,
                "ancestors": ["b" * 40],
                "blob_hash": "blob1",
                "branch": "main",
                **DIGESTS,
            },
        )
        omitted = await client.post(
            "/v1/apps/lessons/query",
            json={
                "scope": {"app_id": "alpha", "repo_id": 11},
                "commit": descendant,
                "ancestors": [],
                "blob_hash": "blob1",
                "branch": "main",
                **DIGESTS,
            },
        )
    assert hidden.status_code == 200
    assert hidden.json()["lessons"] == []
    assert visible.status_code == 200
    assert [item["id"] for item in visible.json()["lessons"]] == [record.id]
    assert omitted.status_code == 200
    assert [item["id"] for item in omitted.json()["lessons"]] == [record.id]
