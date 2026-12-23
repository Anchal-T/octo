from __future__ import annotations

import json
from collections.abc import Callable
from hashlib import sha256
from typing import Any, Literal

from agentteam_contracts import AppScope
from agentteam_contracts.models import Contract
from pydantic import Field

from .areas import is_safe_relative_path
from .detect_repo import Detection, Evidence

CONFLICT_CODES = frozenset(
    {
        "image_only_service",
        "compose_ignores_source_dockerfile",
        "workspace_ambiguity",
        "workspace_unmatched",
        "tracked_secret_file",
        "unreadable_compose",
        "mixed_recipes",
        "unresolved_expose",
    }
)


class ManifestError(ValueError):
    pass


class Provenance(Contract):
    status: Literal["detected", "inferred", "guessed"]
    reason: str = Field(min_length=1, max_length=200)
    evidence: list[str] = Field(default_factory=list)


class Manifest(Contract):
    schema_version: Literal[1]
    app_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
    repo_id: int = Field(ge=1, le=2_147_483_647)
    source_sha: str = Field(pattern=r"^[0-9a-f]{7,64}$")
    root: str | None
    recipe: Literal["python", "node", "compose", "docker"] | None
    components: list[str]
    compose_files: list[str]
    dockerfiles: list[str]
    lockfiles: list[str]
    env_keys: list[str]
    ports: list[int]
    languages: list[str]
    conflicts: list[str]
    test_argv: list[str] | None
    egress: Literal["blocked"]
    anchor_fallback: Literal["file"]
    provenance: dict[str, Provenance]

    @property
    def scope(self) -> AppScope:
        return AppScope(app_id=self.app_id, repo_id=self.repo_id)


def compile_manifest(detection: Detection, *, app_id: str, repo_id: int) -> Manifest:
    scope = AppScope(app_id=app_id, repo_id=repo_id)
    recipe = _recipe(detection)
    root = _root(detection)
    components = detection.components or ([root] if root is not None else [])
    ports = sorted({port for port, _evidence in detection.ports})
    languages = sorted(detection.languages)
    conflicts = sorted(detection.conflicts)
    body: dict[str, Any] = {
        "schema_version": 1,
        "app_id": scope.app_id,
        "repo_id": scope.repo_id,
        "source_sha": detection.source_sha,
        "root": root,
        "recipe": recipe,
        "components": components,
        "compose_files": [item.path for item in detection.compose_files],
        "dockerfiles": [item.path for item in detection.dockerfiles],
        "lockfiles": [item.path for item in detection.lockfiles],
        "env_keys": [key for key, _evidence in detection.env_keys],
        "ports": ports,
        "languages": languages,
        "conflicts": conflicts,
        "test_argv": None,
        "egress": "blocked",
        "anchor_fallback": "file",
    }
    body["provenance"] = _provenance(body, detection)
    manifest = Manifest.model_validate(body)
    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest: Manifest) -> None:
    if manifest.schema_version != 1:
        raise ManifestError("unknown manifest schema")
    if any(code not in CONFLICT_CODES for code in manifest.conflicts):
        raise ManifestError("unknown manifest conflict")
    paths = [
        *manifest.components,
        *manifest.compose_files,
        *manifest.dockerfiles,
        *manifest.lockfiles,
    ]
    if manifest.root is not None:
        paths.append(manifest.root)
    for path in paths:
        if path != "." and not is_safe_relative_path(path):
            raise ManifestError("manifest path is invalid")
    if manifest.test_argv is not None:
        for token in manifest.test_argv:
            if not token or any(character.isspace() for character in token):
                raise ManifestError("manifest argv is invalid")
    for key in manifest.env_keys:
        if not key.isidentifier():
            raise ManifestError("manifest env key is invalid")
    body = manifest.model_dump(mode="json")
    pointers = _pointers(body)
    recorded = set(manifest.provenance)
    if pointers != recorded:
        missing = ", ".join(sorted(pointers - recorded))
        extra = ", ".join(sorted(recorded - pointers))
        raise ManifestError(f"provenance mismatch missing={missing} extra={extra}")


def manifest_digest(manifest: Manifest) -> str:
    payload = json.dumps(
        manifest.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return sha256(payload.encode()).hexdigest()


def assistance_needed(manifest: Manifest) -> bool:
    return manifest.recipe is None and not manifest.conflicts


class DraftAssistance:
    def __init__(self) -> None:
        self.calls = 0

    def propose(self, manifest: Manifest, call: Callable[[Manifest], None]) -> None:
        if not assistance_needed(manifest):
            return
        if self.calls:
            raise ManifestError("draft assistance was already used for this revision")
        self.calls += 1
        call(manifest)


def _recipe(detection: Detection) -> str | None:
    if detection.workspace_ambiguous or detection.mixed_recipes:
        return None
    if detection.image_only and (
        detection.dockerfiles or detection.pyprojects or detection.packages
    ):
        return None
    if "compose_ignores_source_dockerfile" in detection.conflicts:
        return None
    if detection.compose_builds:
        return "compose"
    if detection.dockerfiles:
        return "docker"
    if detection.image_only:
        return None
    if detection.pyprojects:
        return "python"
    if detection.packages:
        return "node"
    return None


def _root(detection: Detection) -> str | None:
    if detection.workspace_ambiguous or "workspace_unmatched" in detection.conflicts:
        return None
    if len(detection.components) == 1 and not detection.mixed_recipes:
        return detection.components[0]
    parents = {
        item.path.rsplit("/", 1)[0] if "/" in item.path else "."
        for item in [*detection.pyprojects, *detection.packages]
    }
    if parents == {"."}:
        return "."
    if len(parents) == 1:
        return next(iter(parents))
    return None


def _provenance(
    body: dict[str, Any], detection: Detection
) -> dict[str, dict[str, Any]]:
    notes: dict[str, tuple[str, str, list[str]]] = {
        "/schema_version": ("inferred", "manifest schema convention", []),
        "/app_id": ("inferred", "registered by the operator", []),
        "/repo_id": ("inferred", "registered by the operator", []),
        "/source_sha": ("detected", "git HEAD", [detection.head.evidence_string()]),
        "/test_argv": (
            "guessed",
            "package scripts are not commands until approval supplies argv",
            [],
        ),
        "/egress": (
            "inferred",
            "default blocked egress until a reviewed exception",
            [],
        ),
        "/anchor_fallback": (
            "inferred",
            "file anchors until a language index exists",
            [],
        ),
    }
    notes["/root"] = _root_note(body["root"], detection)
    notes["/recipe"] = _recipe_note(body["recipe"], detection)
    _list_note(
        notes,
        "/components",
        body["components"],
        "selected components",
        _component_evidence(detection),
    )
    _file_list(notes, "/compose_files", detection.compose_files, "compose file")
    _file_list(notes, "/dockerfiles", detection.dockerfiles, "dockerfile")
    _file_list(notes, "/lockfiles", detection.lockfiles, "lockfile")
    _pair_list(notes, "/env_keys", detection.env_keys, "env example key")
    _port_list(notes, detection)
    _language_list(notes, detection)
    _conflict_list(notes, detection)
    pointers = _pointers(body)
    if set(notes) != pointers:
        missing = ", ".join(sorted(pointers - set(notes)))
        extra = ", ".join(sorted(set(notes) - pointers))
        raise ManifestError(
            f"compiler provenance mismatch missing={missing} extra={extra}"
        )
    return {
        pointer: {"status": status, "reason": reason, "evidence": evidence}
        for pointer, (status, reason, evidence) in notes.items()
    }


def _root_note(root: str | None, detection: Detection) -> tuple[str, str, list[str]]:
    if root is None and detection.workspace_ambiguous:
        return (
            "guessed",
            "more than one workspace package",
            _conflict_evidence_strings(detection, "workspace_ambiguity"),
        )
    if root is None:
        return ("guessed", "no single application root", [])
    evidence = [
        item.evidence_string()
        for item in [*detection.pyprojects, *detection.packages]
        if item.path == "package.json"
        or item.path == "pyproject.toml"
        or item.path.startswith(f"{root}/")
        or root == "."
    ]
    return (
        "detected",
        "package manifest",
        evidence[:1] or [detection.head.evidence_string()],
    )


def _recipe_note(
    recipe: str | None, detection: Detection
) -> tuple[str, str, list[str]]:
    if recipe is None and detection.conflicts:
        return (
            "inferred",
            "source recipe left unset because the scan found a conflict",
            _all_conflict_evidence_strings(detection),
        )
    if recipe is None:
        return ("guessed", "no supported build recipe", [])
    evidence = {
        "compose": detection.compose_files,
        "docker": detection.dockerfiles,
        "python": detection.pyprojects,
        "node": detection.packages,
    }[recipe]
    return (
        "inferred",
        f"{recipe} recipe from repository files",
        [item.evidence_string() for item in evidence[:1]],
    )


def _file_list(
    notes: dict[str, tuple[str, str, list[str]]],
    pointer: str,
    files: list[Evidence],
    label: str,
) -> None:
    if not files:
        notes[pointer] = ("inferred", f"no {label}", [])
        return
    notes[pointer] = (
        "detected",
        f"{label}s",
        [item.evidence_string() for item in files],
    )
    for index, item in enumerate(files):
        notes[f"{pointer}/{index}"] = ("detected", label, [item.evidence_string()])


def _pair_list(
    notes: dict[str, tuple[str, str, list[str]]],
    pointer: str,
    pairs: list[tuple[str, Evidence]],
    label: str,
) -> None:
    if not pairs:
        notes[pointer] = ("inferred", f"no {label}", [])
        return
    notes[pointer] = (
        "detected",
        f"{label}s",
        [item.evidence_string() for _key, item in pairs],
    )
    for index, (_key, item) in enumerate(pairs):
        notes[f"{pointer}/{index}"] = ("detected", label, [item.evidence_string()])


def _port_list(
    notes: dict[str, tuple[str, str, list[str]]], detection: Detection
) -> None:
    ordered = sorted(
        detection.ports, key=lambda item: (item[0], item[1].path, item[1].line)
    )
    unique: list[tuple[int, Evidence]] = []
    seen: set[int] = set()
    for port, evidence in ordered:
        if port in seen:
            continue
        seen.add(port)
        unique.append((port, evidence))
    if not unique:
        notes["/ports"] = ("guessed", "no port declaration", [])
        return
    notes["/ports"] = (
        "detected",
        "declared ports",
        [item.evidence_string() for _port, item in unique],
    )
    for index, (_port, item) in enumerate(unique):
        notes[f"/ports/{index}"] = (
            "detected",
            "declared port",
            [item.evidence_string()],
        )


def _language_list(
    notes: dict[str, tuple[str, str, list[str]]], detection: Detection
) -> None:
    languages = sorted(detection.languages)
    if not languages:
        notes["/languages"] = ("inferred", "no Python or Node sources", [])
        return
    notes["/languages"] = (
        "detected",
        "source languages",
        [detection.languages[language].evidence_string() for language in languages],
    )
    for index, language in enumerate(languages):
        notes[f"/languages/{index}"] = (
            "detected",
            "source language",
            [detection.languages[language].evidence_string()],
        )


def _conflict_list(
    notes: dict[str, tuple[str, str, list[str]]], detection: Detection
) -> None:
    codes = sorted(detection.conflicts)
    if not codes:
        notes["/conflicts"] = ("inferred", "no detection conflicts", [])
        return
    notes["/conflicts"] = (
        "detected",
        "detection conflicts",
        _all_conflict_evidence_strings(detection),
    )
    for index, code in enumerate(codes):
        notes[f"/conflicts/{index}"] = (
            "detected",
            code,
            _conflict_evidence_strings(detection, code),
        )


def _list_note(
    notes: dict[str, tuple[str, str, list[str]]],
    pointer: str,
    values: list[str],
    label: str,
    evidence: list[str],
) -> None:
    if not values:
        notes[pointer] = ("inferred", f"no {label}", [])
        return
    notes[pointer] = ("detected", label, evidence)
    for index, _value in enumerate(values):
        evidence_string = (
            evidence[index]
            if index < len(evidence)
            else (evidence[-1] if evidence else "")
        )
        notes[f"{pointer}/{index}"] = (
            "detected",
            label,
            [evidence_string] if evidence_string else [],
        )


def _component_evidence(detection: Detection) -> list[str]:
    if detection.components:
        evidence_strings = []
        for component in detection.components:
            match = [
                item.evidence_string()
                for item in detection.packages
                if item.path == f"{component}/package.json"
                or (component == "." and item.path == "package.json")
            ]
            evidence_strings.append(
                match[0] if match else detection.head.evidence_string()
            )
        return evidence_strings
    if detection.packages:
        return [detection.packages[0].evidence_string()]
    if detection.pyprojects:
        return [detection.pyprojects[0].evidence_string()]
    return []


def _conflict_evidence_strings(detection: Detection, code: str) -> list[str]:
    return sorted(
        {item.evidence_string() for item in detection.conflicts.get(code, [])}
    )


def _all_conflict_evidence_strings(detection: Detection) -> list[str]:
    return sorted(
        {
            item.evidence_string()
            for evidence in detection.conflicts.values()
            for item in evidence
        }
    )


def _pointers(body: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    for key, value in body.items():
        if key == "provenance":
            continue
        pointer = f"/{key}"
        found.add(pointer)
        found.update(_child_pointers(value, pointer))
    return found


def _child_pointers(value: Any, prefix: str) -> set[str]:
    found: set[str] = set()
    if isinstance(value, list):
        for index, item in enumerate(value):
            pointer = f"{prefix}/{index}"
            found.add(pointer)
            found.update(_child_pointers(item, pointer))
    return found
