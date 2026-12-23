import fcntl
import json
import os
import subprocess
from pathlib import Path

import agentteam_common.manifest_approval as approval_module
import pytest
from agentteam_common.cli import run_cli
from agentteam_common.detect_repo import detect_repository
from agentteam_common.manifest import (
    DraftAssistance,
    Manifest,
    ManifestError,
    assistance_needed,
    compile_manifest,
    manifest_digest,
    validate_manifest,
)
from agentteam_common.manifest_approval import ApprovalStore
from pydantic import ValidationError

SECRET = "should-not-appear"
EXAMPLE_VALUE = "example-value-not-a-name"


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def _commit(root: Path) -> None:
    env = _git_env()
    if not (root / ".git").exists():
        subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=env)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True, env=env)


def _manifest(root: Path, app_id: str = "demo"):
    return compile_manifest(detect_repository(root), app_id=app_id, repo_id=5)


def test_image_only_compose_is_a_conflict_and_does_not_guess_a_recipe(tmp_path: Path):
    (tmp_path / "docker").mkdir()
    (tmp_path / "docker" / "Dockerfile").write_text("FROM python:3.12\nEXPOSE 8080\n")
    (tmp_path / "compose.yaml").write_text(
        "services:\n  web:\n    image: example/app:latest\n    ports:\n      - '9090:9090'\n"
    )
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'example'\n")
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "touch SHOULD_NOT_RUN"}})
    )
    _commit(tmp_path)

    manifest = _manifest(tmp_path)
    rendered = manifest.model_dump_json()

    assert manifest.recipe is None
    assert "image_only_service" in manifest.conflicts
    assert "compose_ignores_source_dockerfile" in manifest.conflicts
    assert "docker build" not in rendered
    assert "SHOULD_NOT_RUN" not in rendered
    assert not (tmp_path / "SHOULD_NOT_RUN").exists()
    assert 8080 in manifest.ports
    assert 9090 in manifest.ports
    validate_manifest(manifest)


def test_workspace_ambiguity_does_not_pick_a_root(tmp_path: Path):
    (tmp_path / "apps" / "web").mkdir(parents=True)
    (tmp_path / "apps" / "api").mkdir(parents=True)
    (tmp_path / "package.json").write_text(
        json.dumps({"private": True, "workspaces": ["apps/*"]})
    )
    (tmp_path / "apps" / "web" / "package.json").write_text(json.dumps({"name": "web"}))
    (tmp_path / "apps" / "api" / "package.json").write_text(json.dumps({"name": "api"}))
    _commit(tmp_path)

    manifest = _manifest(tmp_path)

    assert manifest.root is None
    assert manifest.recipe is None
    assert "workspace_ambiguity" in manifest.conflicts
    assert manifest.components == ["apps/api", "apps/web"]
    validate_manifest(manifest)


def test_node_package_draft_keeps_env_names_and_skips_a_model_call(tmp_path: Path):
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "demo", "scripts": {"test": "vitest"}})
    )
    (tmp_path / "package-lock.json").write_text("{}\n")
    (tmp_path / ".env.example").write_text(f"PUBLIC_EXAMPLE={EXAMPLE_VALUE}\n")
    (tmp_path / ".env").write_text(f"SUPER_SECRET_TOKEN={SECRET}\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.ts").write_text("export const ready = true\n")
    _commit(tmp_path)

    manifest = _manifest(tmp_path)
    rendered = manifest.model_dump_json()

    assert manifest.recipe == "node"
    assert manifest.root == "."
    assert manifest.env_keys == ["PUBLIC_EXAMPLE"]
    assert manifest.test_argv is None
    assert "tracked_secret_file" in manifest.conflicts
    assert SECRET not in rendered
    assert EXAMPLE_VALUE not in rendered
    assert not assistance_needed(manifest)
    calls: list[str] = []
    DraftAssistance().propose(manifest, lambda _draft: calls.append("called"))
    assert calls == []
    validate_manifest(manifest)


def test_empty_checkout_needs_one_draft_assistance_call(tmp_path: Path):
    (tmp_path / "README.md").write_text("empty\n")
    _commit(tmp_path)
    manifest = _manifest(tmp_path)
    assert assistance_needed(manifest)
    budget = DraftAssistance()
    seen: list[int] = []
    budget.propose(manifest, lambda _draft: seen.append(1))
    with pytest.raises(ManifestError, match="already used"):
        budget.propose(manifest, lambda _draft: seen.append(2))
    assert seen == [1]


def test_provenance_must_match_every_value_and_paths_and_argv(tmp_path: Path):
    (tmp_path / "package.json").write_text(json.dumps({"name": "demo"}))
    _commit(tmp_path)
    manifest = _manifest(tmp_path)
    missing = manifest.model_dump(mode="json")
    del missing["provenance"]["/recipe"]
    with pytest.raises(ManifestError, match="provenance mismatch"):
        validate_manifest(Manifest.model_validate(missing))

    extra = manifest.model_dump(mode="json")
    extra["provenance"]["/not-a-field"] = {
        "status": "guessed",
        "reason": "extra",
        "evidence": [],
    }
    with pytest.raises(ManifestError, match="provenance mismatch"):
        validate_manifest(Manifest.model_validate(extra))

    bad_path = manifest.model_copy(update={"compose_files": ["../secret"]})
    with pytest.raises(ManifestError, match="path"):
        validate_manifest(bad_path)
    bad_argv = manifest.model_copy(
        update={"test_argv": ["pytest -q"], "provenance": manifest.provenance}
    )
    with pytest.raises(ManifestError, match="argv"):
        validate_manifest(bad_argv)
    with pytest.raises(ValidationError):
        Manifest.model_validate(
            {**manifest.model_dump(mode="json"), "schema_version": 2}
        )


def test_approval_is_bound_to_one_digest_and_survives_restart(tmp_path: Path):
    (tmp_path / "repo" / "package.json").parent.mkdir()
    repo = tmp_path / "repo"
    (repo / "package.json").write_text(json.dumps({"name": "demo"}))
    _commit(repo)
    first = _manifest(repo)
    store_dir = tmp_path / "approvals"
    store = ApprovalStore(store_dir)
    digest_a = store.stage(first)
    assert ApprovalStore(store_dir).pending_digest("demo") == digest_a
    assert not ApprovalStore(store_dir).allows("demo", digest_a)

    ApprovalStore(store_dir).approve("demo", digest_a)
    assert ApprovalStore(store_dir).allows("demo", digest_a)
    assert store.stage(first) == digest_a
    assert store.allows("demo", digest_a)
    assert not ApprovalStore(store_dir).allows("demo", "b" * 64)

    (repo / "README.md").write_text("changed\n")
    _commit(repo)
    second = _manifest(repo)
    digest_b = manifest_digest(second)
    assert digest_b != digest_a
    ApprovalStore(store_dir).stage(second)
    assert not ApprovalStore(store_dir).allows("demo", digest_a)
    assert ApprovalStore(store_dir).pending_digest("demo") == digest_b
    assert store.stage(first) == digest_a
    assert not store.allows("demo", digest_a)


def test_staging_and_approval_hold_the_same_exclusive_app_lock(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"name": "demo"}')
    _commit(tmp_path)
    store = ApprovalStore(tmp_path / "approvals")
    publish = approval_module.publish_bytes_atomically

    def publish_while_locked(path: Path, data: bytes) -> None:
        other_fd = os.open(path.parent, os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(other_fd)
        publish(path, data)

    monkeypatch.setattr(
        approval_module, "publish_bytes_atomically", publish_while_locked
    )
    digest = store.stage(_manifest(tmp_path))
    store.approve("demo", digest)
    assert store.allows("demo", digest)


def test_interrupted_restage_cannot_revive_stale_approval(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"name": "demo"}')
    _commit(tmp_path)
    first = _manifest(tmp_path)
    root = tmp_path / "approvals"
    store = ApprovalStore(root)
    digest_a = store.stage(first)

    (tmp_path / "README.md").write_text("changed\n")
    _commit(tmp_path)
    store.stage(_manifest(tmp_path))
    # An older writer could leave an approval for A alongside pending B.
    (root / "demo" / "approved.json").write_text(json.dumps({"digest": digest_a}))
    assert not store.allows("demo", digest_a)
    publish = approval_module.publish_bytes_atomically

    def interrupt_after_publish(path: Path, data: bytes) -> None:
        publish(path, data)
        raise OSError("interrupted staging")

    with monkeypatch.context() as patch:
        patch.setattr(
            approval_module, "publish_bytes_atomically", interrupt_after_publish
        )
        with pytest.raises(OSError, match="interrupted staging"):
            store.stage(first)
    assert store.pending_digest("demo") == digest_a
    assert not store.allows("demo", digest_a)


def test_detect_cli_stages_the_pending_revision(tmp_path: Path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text(json.dumps({"name": "demo"}))
    _commit(repo)
    store = tmp_path / "approvals"
    assert (
        run_cli(
            [
                "detect",
                str(repo),
                "--app-id",
                "demo",
                "--repo-id",
                "5",
                "--store",
                str(store),
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert ApprovalStore(store).pending_digest("demo") == payload["digest"]
    assert (
        run_cli(
            [
                "approve-manifest",
                "--store",
                str(store),
                "--app-id",
                "demo",
                "--digest",
                payload["digest"],
            ]
        )
        == 0
    )
    assert ApprovalStore(store).allows("demo", payload["digest"])
    assert (
        run_cli(
            [
                "approve-manifest",
                "--store",
                str(store),
                "--app-id",
                "demo",
                "--digest",
                "c" * 64,
            ]
        )
        == 1
    )


def test_dockerfile_heredoc_body_does_not_create_ports_or_from_evidence(tmp_path: Path):
    (tmp_path / "Dockerfile").write_text(
        "FROM python:3.12\n"
        "COPY <<FILE /tmp/note\n"
        "EXPOSE 9999\n"
        "FROM scratch\n"
        "FILE\n"
        "EXPOSE 8080\n"
    )
    _commit(tmp_path)
    manifest = _manifest(tmp_path)
    assert manifest.ports == [8080]
    assert manifest.conflicts == []


def test_unstaged_worktree_edit_does_not_change_detection(tmp_path: Path):
    (tmp_path / "package.json").write_text(json.dumps({"name": "demo"}))
    (tmp_path / "Dockerfile").write_text("FROM node:20\nEXPOSE 8080\n")
    (tmp_path / ".env.example").write_text("PUBLIC_EXAMPLE=example\n")
    _commit(tmp_path)
    before = _manifest(tmp_path)

    # Unstaged edits only: nothing below is added to the git index.
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "demo", "workspaces": ["apps/*"]})
    )
    (tmp_path / "Dockerfile").write_text("FROM node:20\nEXPOSE 9999\n")
    (tmp_path / ".env.example").write_text(
        "PUBLIC_EXAMPLE=example\nUNSTAGED_KEY=example\n"
    )

    after = _manifest(tmp_path)
    assert after.model_dump(mode="json") == before.model_dump(mode="json")
    assert after.ports == [8080]
    assert after.env_keys == ["PUBLIC_EXAMPLE"]
    assert after.conflicts == []
    validate_manifest(after)


def test_mixed_python_and_node_manifests_are_a_conflict(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'example'\n")
    (tmp_path / "package.json").write_text(json.dumps({"name": "demo"}))
    _commit(tmp_path)

    manifest = _manifest(tmp_path)

    assert manifest.recipe is None
    assert "mixed_recipes" in manifest.conflicts
    validate_manifest(manifest)


def test_mixed_python_and_workspace_node_manifests_are_a_conflict(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'example'\n")
    (tmp_path / "package.json").write_text(
        json.dumps({"private": True, "workspaces": ["apps/*"]})
    )
    (tmp_path / "apps" / "web").mkdir(parents=True)
    (tmp_path / "apps" / "web" / "package.json").write_text(json.dumps({"name": "web"}))
    _commit(tmp_path)

    manifest = _manifest(tmp_path)

    assert manifest.recipe is None
    assert manifest.root is None
    assert "mixed_recipes" in manifest.conflicts
    validate_manifest(manifest)


def test_compose_build_to_missing_dockerfile_is_a_conflict(tmp_path: Path):
    (tmp_path / "compose.yaml").write_text(
        "services:\n  web:\n    build:\n      context: .\n      dockerfile: Dockerfile.missing\n"
    )
    _commit(tmp_path)

    manifest = _manifest(tmp_path)

    assert "compose_ignores_source_dockerfile" in manifest.conflicts
    assert manifest.recipe is None
    validate_manifest(manifest)


def test_compose_build_to_tracked_dockerfile_is_not_a_compose_conflict(
    tmp_path: Path,
):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "Dockerfile").write_text("FROM python:3.12\nEXPOSE 8080\n")
    (tmp_path / "compose.yaml").write_text("services:\n  web:\n    build: ./app\n")
    _commit(tmp_path)

    manifest = _manifest(tmp_path)

    assert "compose_ignores_source_dockerfile" not in manifest.conflicts
    assert manifest.recipe == "compose"
    validate_manifest(manifest)


def test_compose_source_build_with_database_sidecar_is_not_an_ignored_dockerfile(
    tmp_path: Path,
):
    (tmp_path / "Dockerfile").write_text("FROM python:3.12\nEXPOSE 8080\n")
    (tmp_path / "compose.yaml").write_text(
        "services:\n  web:\n    build: .\n  db:\n    image: postgres:16\n"
    )
    _commit(tmp_path)
    manifest = _manifest(tmp_path)
    assert "compose_ignores_source_dockerfile" not in manifest.conflicts
    assert "image_only_service" in manifest.conflicts
    validate_manifest(manifest)


def test_compose_build_resolves_relative_to_the_compose_file(tmp_path: Path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "Dockerfile.web").write_text("FROM node:20\nEXPOSE 3000\n")
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "compose.yaml").write_text(
        "services:\n  web:\n    build:\n      context: ../app\n      dockerfile: Dockerfile.web\n"
    )
    _commit(tmp_path)

    manifest = _manifest(tmp_path)

    assert "compose_ignores_source_dockerfile" not in manifest.conflicts
    assert manifest.recipe == "compose"
    validate_manifest(manifest)


def test_manifest_exposes_its_validated_scope(tmp_path: Path):
    (tmp_path / "package.json").write_text(json.dumps({"name": "demo"}))
    _commit(tmp_path)

    manifest = _manifest(tmp_path)

    assert manifest.scope.app_id == "demo"
    assert manifest.scope.repo_id == 5
    assert "scope" not in manifest.model_dump(mode="json")


def test_staged_index_edit_does_not_change_detection(tmp_path: Path):
    (tmp_path / "package.json").write_text(json.dumps({"name": "demo"}))
    (tmp_path / "Dockerfile").write_text("FROM node:20\nEXPOSE 8080\n")
    (tmp_path / ".env.example").write_text("PUBLIC_EXAMPLE=example\n")
    _commit(tmp_path)
    before = _manifest(tmp_path)

    # Staged edits only: a modification, an addition, and a deletion in the
    # index. None of these are in HEAD, so detection bound to the captured
    # source_sha must ignore all of them.
    (tmp_path / "Dockerfile").write_text("FROM node:20\nEXPOSE 9999\n")
    (tmp_path / ".env.example").write_text(
        "PUBLIC_EXAMPLE=example\nSTAGED_KEY=example\n"
    )
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'example'\n")
    env = _git_env()
    subprocess.run(
        ["git", "add", "Dockerfile", ".env.example", "pyproject.toml"],
        cwd=tmp_path,
        check=True,
        env=env,
    )
    subprocess.run(
        ["git", "rm", "-q", "--cached", "package.json"],
        cwd=tmp_path,
        check=True,
        env=env,
    )

    after = _manifest(tmp_path)
    assert after.model_dump(mode="json") == before.model_dump(mode="json")
    assert after.source_sha == before.source_sha
    assert after.ports == [8080]
    assert after.env_keys == ["PUBLIC_EXAMPLE"]
    assert after.recipe == "docker"
    assert after.conflicts == []
    validate_manifest(after)


def _runtime_args(
    repo: Path, approvals: ApprovalStore, digest: str, repo_id: str = "5"
) -> list[str]:
    return [
        "plan-runtime",
        str(repo),
        "--store",
        str(approvals.root),
        "--app-id",
        "demo",
        "--repo-id",
        repo_id,
        "--digest",
        digest,
    ]


@pytest.mark.parametrize("context", [".", "app"])
def test_plan_runtime_requires_matching_approval(tmp_path, capsys, context):
    repo = tmp_path / "repo"
    source_root = repo / context
    source_root.mkdir(parents=True)
    if context == "app":
        (source_root / "pyproject.toml").write_text("[project]\nname = 'demo'\n")
    dockerfile = source_root / "Dockerfile"
    dockerfile.write_text("FROM scratch\nEXPOSE 8080\n")
    _commit(repo)
    manifest = _manifest(repo)
    approvals = ApprovalStore(tmp_path / "approvals")
    digest = approvals.stage(manifest)
    args = _runtime_args(repo, approvals, digest)

    assert run_cli(args) == 1
    assert "not approved" in capsys.readouterr().err
    approvals.approve("demo", digest)
    assert run_cli(args) == 0
    output = capsys.readouterr().out
    assert json.loads(output) == {
        "schema_version": 1,
        "app_id": "demo",
        "repo_id": 5,
        "source_sha": manifest.source_sha,
        "manifest_digest": digest,
        "dockerfile": dockerfile.relative_to(repo).as_posix(),
        "build_context": context,
        "required_policy": {
            "egress": "blocked",
            "dependency_acquisition": "cache_only",
        },
    }

    dockerfile.write_text("FROM scratch\nEXPOSE 9999\n")
    subprocess.run(
        ["git", "add", dockerfile.relative_to(repo).as_posix()],
        cwd=repo,
        check=True,
        env=_git_env(),
    )
    assert run_cli(args) == 0
    assert capsys.readouterr().out == output
    assert run_cli(_runtime_args(repo, approvals, digest, repo_id="6")) == 1
    assert "digest mismatch" in capsys.readouterr().err
    _commit(repo)
    assert run_cli(args) == 1
    assert "digest mismatch" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        (
            {"Dockerfile": "FROM scratch", "app/Dockerfile": "FROM scratch"},
            "one Dockerfile",
        ),
        ({"package.json": "{}", "app/Dockerfile": "FROM scratch"}, "build context"),
        ({"app/Dockerfile": "FROM scratch"}, "build context"),
        ({"Dockerfile": "FROM scratch", "compose.yaml": "services: {}"}, "compose"),
        ({"Dockerfile": "FROM scratch", ".env": "SYNTHETIC=example"}, "conflicts"),
    ],
)
def test_plan_runtime_rejects_unsupported_approved_recipes(
    tmp_path, capsys, files, reason
):
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _commit(tmp_path)
    approvals = ApprovalStore(tmp_path / "approvals")
    digest = approvals.stage(_manifest(tmp_path))
    approvals.approve("demo", digest)

    assert run_cli(_runtime_args(tmp_path, approvals, digest)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "unsupported runtime plan" in captured.err
    assert reason in captured.err
