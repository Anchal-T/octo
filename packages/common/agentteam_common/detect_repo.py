from __future__ import annotations

import fnmatch
import json
import os
import posixpath
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import yaml

_LOCKS = frozenset(
    {
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "uv.lock",
        "poetry.lock",
        "Pipfile.lock",
        "pdm.lock",
    }
)
_COMPOSE_NAMES = frozenset(
    {
        "compose.yaml",
        "compose.yml",
        "docker-compose.yaml",
        "docker-compose.yml",
    }
)
_NODE_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"})


class DetectError(ValueError):
    pass


class TrackedFile(NamedTuple):
    path: str
    blob: str


@dataclass(frozen=True)
class Evidence:
    path: str
    line: int
    blob: str

    def evidence_string(self) -> str:
        return f"{self.path}:{self.line}:{self.blob}"


@dataclass
class Detection:
    source_sha: str
    head: Evidence
    compose_files: list[Evidence] = field(default_factory=list)
    dockerfiles: list[Evidence] = field(default_factory=list)
    lockfiles: list[Evidence] = field(default_factory=list)
    pyprojects: list[Evidence] = field(default_factory=list)
    packages: list[Evidence] = field(default_factory=list)
    env_keys: list[tuple[str, Evidence]] = field(default_factory=list)
    ports: list[tuple[int, Evidence]] = field(default_factory=list)
    languages: dict[str, Evidence] = field(default_factory=dict)
    components: list[str] = field(default_factory=list)
    conflicts: dict[str, list[Evidence]] = field(default_factory=dict)
    image_only: bool = False
    compose_builds: bool = False
    workspace_ambiguous: bool = False
    mixed_recipes: bool = False


def detect_repository(root: str | Path) -> Detection:
    repo = Path(root).resolve()
    if not (repo / ".git").exists():
        raise DetectError("detection requires a git checkout")
    try:
        head = _head(repo)
        tracked = _tracked(repo, head)
    except subprocess.CalledProcessError as error:
        raise DetectError("git inspection failed") from error
    detection = Detection(
        source_sha=head,
        head=Evidence("HEAD", 1, head),
    )
    package_dirs: set[str] = set()
    tracked_paths = {item.path for item in tracked}
    workspace_decls: list[tuple[Evidence, list[str]]] = []
    for tracked_file in tracked:
        path = tracked_file.path
        blob = tracked_file.blob
        name = path.rsplit("/", 1)[-1]
        evidence = Evidence(path, 1, blob)
        if _is_secret_env(path):
            _add(detection.conflicts, "tracked_secret_file", evidence)
            continue
        language = _language(name)
        if language is not None and language not in detection.languages:
            detection.languages[language] = evidence
        if name in _LOCKS:
            detection.lockfiles.append(evidence)
        if _is_dockerfile(name):
            detection.dockerfiles.append(evidence)
            _read_dockerfile(repo, detection, tracked_file)
        if name in _COMPOSE_NAMES:
            detection.compose_files.append(evidence)
            _read_compose(repo, detection, tracked_file, tracked_paths)
        if name == "pyproject.toml":
            detection.pyprojects.append(evidence)
        if name == "package.json":
            detection.packages.append(evidence)
            package_dirs.add(_parent(path))
            _read_package(repo, workspace_decls, tracked_file)
    _read_env_examples(repo, detection, tracked)
    _apply_workspaces(detection, package_dirs, workspace_decls)
    _apply_components(detection)
    if (
        detection.image_only
        and detection.dockerfiles
        and not detection.compose_builds
    ):
        for compose in detection.compose_files:
            _add(detection.conflicts, "compose_ignores_source_dockerfile", compose)
    detection.compose_files.sort(key=lambda item: item.path)
    detection.dockerfiles.sort(key=lambda item: item.path)
    detection.lockfiles.sort(key=lambda item: item.path)
    detection.pyprojects.sort(key=lambda item: item.path)
    detection.packages.sort(key=lambda item: item.path)
    detection.env_keys.sort(key=lambda item: (item[0], item[1].path, item[1].line))
    detection.ports.sort(key=lambda item: (item[0], item[1].path, item[1].line))
    return detection


def _tracked(root: Path, source_sha: str) -> list[TrackedFile]:
    result = _read_git(root, "ls-tree", "-r", "-z", source_sha)
    files: list[TrackedFile] = []
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        meta, separator, path_bytes = record.partition(b"\t")
        parts = meta.split()
        if separator != b"\t" or len(parts) != 3 or parts[1] != b"blob":
            continue
        if parts[0].decode() not in {"100644", "100755"}:
            continue
        files.append(TrackedFile(path_bytes.decode(), parts[2].decode().lower()))
    return files


def _head(root: Path) -> str:
    result = _read_git(root, "rev-parse", "--verify", "HEAD", check=False)
    if result.returncode != 0:
        raise DetectError("repository has no commits")
    return result.stdout.decode("ascii").strip().lower()


def _read_blob(root: Path, tracked_file: TrackedFile) -> str | None:
    result = _read_git(root, "cat-file", "-p", tracked_file.blob, check=False)
    if result.returncode != 0 or len(result.stdout) > 1_000_000:
        return None
    return result.stdout.decode(encoding="utf-8", errors="replace")


def isolated_git_env() -> dict[str, str]:
    return {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}


def read_isolated_git(
    root: Path, *args: str, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    # A partial clone must not acquire missing objects during a local scan.
    # The empty protocol allowlist also covers Git versions without no-lazy-fetch.
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(root), *args],
        check=check,
        capture_output=True,
        env=isolated_git_env(),
    )


def _read_git(
    root: Path, *args: str, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    return read_isolated_git(root, *args, check=check)


def _resolved_compose_dockerfile(build: object, compose_path: str) -> str | None:
    if isinstance(build, str):
        context: object = build
        dockerfile: object = "Dockerfile"
    elif isinstance(build, dict):
        context = build.get("context", ".")
        dockerfile = build.get("dockerfile", "Dockerfile")
    else:
        return None
    if not isinstance(context, str) or not isinstance(dockerfile, str):
        return None
    compose_dir = _parent(compose_path)
    return posixpath.normpath(posixpath.join(compose_dir, context, dockerfile))


def _read_compose(
    root: Path,
    detection: Detection,
    tracked_file: TrackedFile,
    tracked_paths: set[str],
) -> None:
    path = tracked_file.path
    blob = tracked_file.blob
    text = _read_blob(root, tracked_file)
    if text is None:
        _add(detection.conflicts, "unreadable_compose", Evidence(path, 1, blob))
        return
    try:
        documents = list(yaml.safe_load_all(text))
    except yaml.YAMLError:
        _add(detection.conflicts, "unreadable_compose", Evidence(path, 1, blob))
        return
    for document in documents:
        if not isinstance(document, dict):
            continue
        services = document.get("services")
        if not isinstance(services, dict):
            continue
        for service in services.values():
            if not isinstance(service, dict):
                continue
            has_build = "build" in service
            image = service.get("image")
            if has_build:
                detection.compose_builds = True
                resolved = _resolved_compose_dockerfile(service.get("build"), path)
                if resolved not in tracked_paths:
                    line = _line_containing(text, "build")
                    _add(
                        detection.conflicts,
                        "compose_ignores_source_dockerfile",
                        Evidence(path, line, blob),
                    )
            elif isinstance(image, str) and image:
                detection.image_only = True
                line = _line_containing(text, image)
                _add(
                    detection.conflicts,
                    "image_only_service",
                    Evidence(path, line, blob),
                )
            for port in _port_numbers(service.get("ports")):
                line = _line_containing(text, str(port))
                detection.ports.append((port, Evidence(path, line, blob)))


_HEREDOC_START = re.compile(
    r"<<(-)?(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z_][A-Za-z0-9_]*))"
)


def logical_dockerfile_instructions(text: str) -> list[tuple[int, str]]:
    """Join Dockerfile continuations the way the BuildKit parser does."""
    escape = _dockerfile_escape(text)
    lines = text.lstrip("\ufeff").splitlines()
    instructions: list[tuple[int, str]] = []
    index = 0
    while index < len(lines):
        start = index + 1
        raw = lines[index]
        index += 1
        if raw.lstrip().startswith("#") or not raw.strip():
            continue
        current = raw.lstrip()
        continued = _dockerfile_continues(current, escape)
        if continued:
            current = _trim_dockerfile_continuation(current, escape)
        while continued:
            if index >= len(lines):
                break
            nxt = lines[index]
            index += 1
            if nxt.lstrip().startswith("#") or not nxt.strip():
                continue
            current += nxt
            continued = _dockerfile_continues(current, escape)
            if continued:
                current = _trim_dockerfile_continuation(current, escape)
        instruction = current.strip()
        instructions.append((start, instruction))
        index = _skip_dockerfile_heredocs(lines, index, instruction)
    return instructions


def _skip_dockerfile_heredocs(
    lines: list[str], index: int, instruction: str
) -> int:
    pending = [
        (match.group(1) == "-", match.group(2) or match.group(3) or match.group(4))
        for match in _HEREDOC_START.finditer(instruction)
    ]
    for strip_tabs, terminator in pending:
        while index < len(lines):
            raw = lines[index]
            index += 1
            candidate = raw.lstrip("\t") if strip_tabs else raw
            if candidate.strip() == terminator:
                break
    return index


def _dockerfile_continues(line: str, escape: str) -> bool:
    stripped = line.rstrip(" \t")
    return stripped.endswith(escape) and not stripped.endswith(escape + escape)


def _trim_dockerfile_continuation(line: str, escape: str) -> str:
    stripped = line.rstrip(" \t")
    return stripped[: -len(escape)]


def _dockerfile_escape(text: str) -> str:
    for line in text.lstrip("\ufeff").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("#"):
            break
        match = re.match(r"#\s*escape\s*=\s*(\\|`)\s*$", stripped)
        if match:
            return match.group(1)
    return "\\"


def _expose_ports(token: str) -> list[int]:
    spec = token.split("/", 1)[0]
    start_text, separator, end_text = spec.partition("-")
    if not start_text.isdigit() or (separator and not end_text.isdigit()):
        return []
    start = int(start_text)
    end = int(end_text) if separator else start
    if not (1 <= start <= 65535 and 1 <= end <= 65535):
        return []
    return sorted({start, end})


def _read_dockerfile(
    root: Path, detection: Detection, tracked_file: TrackedFile
) -> None:
    text = _read_blob(root, tracked_file)
    if text is None:
        return
    for index, instruction in logical_dockerfile_instructions(text):
        if re.match(r"^EXPOSE\s+", instruction, re.IGNORECASE) is None:
            continue
        for token in instruction.split()[1:]:
            ports = _expose_ports(token)
            if not ports:
                _add(
                    detection.conflicts,
                    "unresolved_expose",
                    Evidence(tracked_file.path, index, tracked_file.blob),
                )
                continue
            for port in ports:
                detection.ports.append(
                    (
                        port,
                        Evidence(tracked_file.path, index, tracked_file.blob),
                    )
                )


def _read_package(
    root: Path,
    declarations: list[tuple[Evidence, list[str]]],
    tracked_file: TrackedFile,
) -> None:
    text = _read_blob(root, tracked_file)
    if text is None:
        return
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return
    if not isinstance(data, dict):
        return
    patterns = _workspace_patterns(data.get("workspaces"))
    if patterns is None:
        return
    declarations.append(
        (
            Evidence(
                tracked_file.path,
                _line_containing(text, "workspaces"),
                tracked_file.blob,
            ),
            patterns,
        )
    )


def _workspace_patterns(value: object) -> list[str] | None:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    if isinstance(value, dict):
        packages = value.get("packages")
        if isinstance(packages, list) and all(
            isinstance(item, str) for item in packages
        ):
            return list(packages)
    return None


def _apply_workspaces(
    detection: Detection,
    package_dirs: set[str],
    declarations: list[tuple[Evidence, list[str]]],
) -> None:
    if not declarations:
        return
    expanded: list[str] = []
    evidence: list[Evidence] = []
    unmatched = False
    for item, patterns in declarations:
        evidence.append(item)
        for pattern in patterns:
            matches = _expand_workspace(pattern, package_dirs)
            if not matches:
                unmatched = True
            expanded.extend(matches)
    unique = sorted(set(expanded))
    detection.components = unique
    if len(declarations) > 1 or len(unique) > 1:
        detection.workspace_ambiguous = True
        for item in evidence:
            _add(detection.conflicts, "workspace_ambiguity", item)
    if unmatched:
        for item in evidence:
            _add(detection.conflicts, "workspace_unmatched", item)


def _expand_workspace(pattern: str, package_dirs: set[str]) -> list[str]:
    if any(char in pattern for char in "*?[]"):
        return sorted(
            item for item in package_dirs if fnmatch.fnmatchcase(item, pattern)
        )
    return [pattern] if pattern in package_dirs else []


def _apply_components(detection: Detection) -> None:
    if detection.pyprojects and detection.packages:
        detection.mixed_recipes = True
        _add(detection.conflicts, "mixed_recipes", detection.pyprojects[0])
        _add(detection.conflicts, "mixed_recipes", detection.packages[0])


def _port_numbers(value: object) -> list[int]:
    if isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [value] if 0 < value <= 65535 else []
    if isinstance(value, str):
        token = value.split("/", 1)[0]
        pieces = token.split(":")
        chosen = ""
        if len(pieces) == 1 or len(pieces) == 2:
            chosen = pieces[0]
        elif len(pieces) == 3:
            chosen = pieces[1]
        return [int(chosen)] if chosen.isdigit() and int(chosen) <= 65535 else []
    if isinstance(value, list):
        found: list[int] = []
        for item in value:
            found.extend(_port_numbers(item))
        return found
    if isinstance(value, dict):
        return _port_numbers(value.get("published"))
    return []


def _line_containing(text: str, needle: str) -> int:
    for index, line in enumerate(text.splitlines(), 1):
        if needle in line:
            return index
    return 1


def _parent(path: str) -> str:
    if "/" not in path:
        return "."
    return path.rsplit("/", 1)[0]


def _language(name: str) -> str | None:
    suffix = Path(name).suffix
    if suffix == ".py":
        return "python"
    if suffix in _NODE_SUFFIXES:
        return "node"
    return None


def _is_dockerfile(name: str) -> bool:
    return (
        name == "Dockerfile"
        or name.startswith("Dockerfile.")
        or name.endswith(".Dockerfile")
    )


def _is_env_example(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in {".env.example", ".env.sample", "env.example"} or name.endswith(
        (".env.example", ".env.sample")
    )


def _is_secret_env(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return not _is_env_example(path) and (name == ".env" or name.startswith(".env."))


def _add(conflicts: dict[str, list[Evidence]], code: str, evidence: Evidence) -> None:
    conflicts.setdefault(code, []).append(evidence)


def _read_env_examples(
    root: Path, detection: Detection, tracked: list[TrackedFile]
) -> None:
    seen: set[str] = set()
    for tracked_file in tracked:
        if not _is_env_example(tracked_file.path):
            continue
        text = _read_blob(root, tracked_file)
        if text is None:
            continue
        for index, line in enumerate(text.splitlines(), 1):
            key = _env_key(line)
            if key is None or key in seen:
                continue
            seen.add(key)
            detection.env_keys.append(
                (key, Evidence(tracked_file.path, index, tracked_file.blob))
            )


def _env_key(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    stripped = stripped.removeprefix("export ")
    key, separator, _value = stripped.partition("=")
    if separator != "=":
        return None
    key = key.strip()
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) is None:
        return None
    return key
