from __future__ import annotations

from pathlib import Path, PurePosixPath

from .detect_repo import detect_repository
from .manifest import Manifest, compile_manifest, manifest_digest
from .manifest_approval import ApprovalStore


class RuntimePlanError(ValueError):
    pass


def compile_runtime_plan(
    path: str | Path,
    *,
    app_id: str,
    repo_id: int,
    digest: str,
    approvals: ApprovalStore,
) -> dict[str, object]:
    """Compile an approved single-container Dockerfile manifest into a plan.

    The plan describes the captured Git commit and the policy a runner must
    enforce. It is not permission to execute later: the runner must recheck
    approval and build from the pinned tree instead of the mutable checkout.
    """
    manifest = compile_manifest(detect_repository(path), app_id=app_id, repo_id=repo_id)
    if manifest_digest(manifest) != digest:
        raise RuntimePlanError(
            "manifest digest mismatch: re-run detection and approve "
            "the current revision"
        )
    if not approvals.allows(app_id, digest):
        raise RuntimePlanError(
            "manifest revision is not approved: approve this digest "
            "before compiling a runtime plan"
        )
    dockerfile, build_context = _docker_build(manifest)
    return {
        "schema_version": 1,
        "manifest_digest": digest,
        "app_id": manifest.app_id,
        "repo_id": manifest.repo_id,
        "source_sha": manifest.source_sha,
        "dockerfile": dockerfile,
        "build_context": build_context,
        "required_policy": {
            "egress": manifest.egress,
            "dependency_acquisition": "cache_only",
        },
    }


def _docker_build(manifest: Manifest) -> tuple[str, str]:
    if manifest.conflicts:
        raise _unsupported("detection conflicts are present")
    if manifest.compose_files:
        raise _unsupported("compose files are not supported")
    if manifest.recipe != "docker" or len(manifest.dockerfiles) != 1:
        raise _unsupported("exactly one Dockerfile is required")
    if len(manifest.components) > 1:
        raise _unsupported("multiple components are ambiguous")
    (dockerfile,) = manifest.dockerfiles
    context = manifest.root or "."
    # A package root is evidence for a context only when the Dockerfile
    # sits there. A different layout needs an explicit operator choice.
    if PurePosixPath(dockerfile).parent != PurePosixPath(context):
        raise _unsupported("build context is unknown")
    return dockerfile, context


def _unsupported(reason: str) -> RuntimePlanError:
    return RuntimePlanError(f"unsupported runtime plan: {reason}")
