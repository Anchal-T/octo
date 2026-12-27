"""Generic multi-service and package runtime plans.

A published release image is never treated as proof of a source build.
Database sidecars are recognized by engine image, not by application name.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shlex
import tempfile
import time
import tomllib
from pathlib import Path

import yaml

from .detect_repo import Detection, _port_numbers, detect_repository
from .manifest import compile_manifest, manifest_digest
from .manifest_approval import ApprovalStore
from .runtime_run import (
    CommandRunner,
    HttpProbe,
    RuntimeRunError,
    _build_image,
    _cleanup_owned,
    _docker,
    _export_commit,
    _remove_owned,
    _require_cached_bases,
    _run_docker,
    reconcile_owned_runtime,
)
from .runtime_state import write_receipt
from .runtime_supervisor import _sidecar_probe

_DB_ENGINES = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
}
_SNAPSHOT_ENGINES = frozenset({"sqlite", "postgres"})
_PACKAGE_BASE = {
    "python": "python:3.12-slim",
    "node": "node:22-alpine",
}
_PYTHON_ENTRY_FILES = ("app.py", "main.py", "server.py", "wsgi.py", "asgi.py")
_DIRECTORY_LISTING = "Directory listing for"


class StackPlanError(ValueError):
    pass


def refuse_release_image_as_source_build(detection: Detection) -> None:
    if detection.image_only and not detection.compose_builds:
        raise StackPlanError(
            "published release image is not proof of a source build"
        )


def compile_stack_plan(
    path: str | Path,
    *,
    app_id: str,
    repo_id: int,
    digest: str,
    approvals: ApprovalStore,
) -> dict[str, object]:
    repo = Path(path)
    detection = detect_repository(repo)
    manifest = compile_manifest(detection, app_id=app_id, repo_id=repo_id)
    if manifest_digest(manifest) != digest:
        raise StackPlanError("manifest digest mismatch")
    if not approvals.allows(app_id, digest):
        raise StackPlanError("manifest revision is not approved")
    refuse_release_image_as_source_build(detection)
    blocking = list(manifest.conflicts)
    if detection.compose_builds and _only_database_images(repo, detection):
        blocking = [code for code in blocking if code != "image_only_service"]
    if blocking:
        raise StackPlanError(
            "unsupported runtime plan: detection conflicts are present"
        )
    services = _compose_services(repo, detection)
    database = _database_service(services)
    if database and str(database["engine"]) not in _SNAPSHOT_ENGINES:
        raise StackPlanError(
            "unsupported runtime plan: "
            f"{database['engine']} snapshots support only sqlite and postgres"
        )
    app_service = _app_service(services) if detection.compose_builds else None
    if detection.compose_builds:
        dockerfile, context = _compose_build(repo, detection)
        recipe = "compose"
        package_runtime = None
        source_build = True
    elif manifest.recipe == "docker" and len(manifest.dockerfiles) == 1:
        dockerfile, context = manifest.dockerfiles[0], manifest.root or "."
        recipe = "docker"
        package_runtime = None
        source_build = True
    elif manifest.recipe in {"python", "node"}:
        dockerfile, context = "", manifest.root or "."
        recipe = manifest.recipe
        package_runtime = _package_runtime(repo, manifest.recipe)
        source_build = True
    else:
        raise StackPlanError("unsupported runtime plan: no source recipe")
    container_port = _container_port(repo, app_service, dockerfile, recipe)
    return {
        "schema_version": 1,
        "app_id": app_id,
        "repo_id": repo_id,
        "manifest_digest": digest,
        "source_sha": manifest.source_sha,
        "recipe": recipe,
        "dockerfile": dockerfile,
        "build_context": context,
        "source_build": source_build,
        "release_image": None,
        "database": database,
        "package_runtime": package_runtime,
        "ports": list(manifest.ports),
        "container_port": container_port,
        "app_service": None if app_service is None else app_service.get("name"),
    }


def supervise_stack(
    path: Path,
    *,
    app_id: str,
    repo_id: int,
    digest: str,
    approvals: ApprovalStore,
    docker_runner: CommandRunner | None = None,
    http_probe: HttpProbe | None = None,
    snapshot_dir: Path | None = None,
) -> dict[str, object]:
    plan = compile_stack_plan(
        path, app_id=app_id, repo_id=repo_id, digest=digest, approvals=approvals
    )
    runner = docker_runner or _docker
    state_dir = approvals.root / ".runtime"
    reconcile_owned_runtime(
        app_id=app_id, state_dir=state_dir, docker_runner=runner
    )
    run_id = secrets.token_hex(8)
    labels = {
        "agentteam.app_id": app_id,
        "agentteam.run_id": run_id,
        "agentteam.manifest_digest": digest,
    }
    network = f"agentteam-{run_id}"
    container = f"agentteam-{run_id}"
    db_name = f"agentteam-db-{run_id}"
    receipt = {
        "schema_version": 1,
        "app_id": app_id,
        "run_id": run_id,
        "container": container,
        "network": network,
        "database": db_name,
        "status": "starting",
    }
    write_receipt(state_dir, receipt)
    snapshot_dir = snapshot_dir or (state_dir / "snapshots")
    snapshot_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="agentteam-stack-") as raw:
            tree = Path(raw)
            _export_commit(path, str(plan["source_sha"]), tree)
            detection = detect_repository(path)
            services = _compose_services(tree, detection)
            app_service = _service_named(services, plan.get("app_service"))
            database_service = _service_named(
                services,
                None if not plan["database"] else plan["database"].get("service"),
            )
            dockerfile = _prepare_dockerfile(tree, plan)
            _require_cached_bases(runner, dockerfile)
            if plan["recipe"] == "node":
                _install_node_dependencies(
                    runner, tree, plan["package_runtime"] or {}, run_id, labels
                )
            image_id = _build_image(
                runner,
                tag=f"agentteam-app-{app_id}:{digest[:16]}",
                dockerfile=dockerfile,
                context=tree / str(plan["build_context"])
                if plan["build_context"] != "."
                else tree,
            )
            _create_internal_network(runner, network, labels)
            db_snapshot = None
            db_user = "octo"
            db_database = "octo"
            if plan["database"]:
                db_env = _service_environment(tree, database_service)
                db_user = db_env.get("POSTGRES_USER", "octo")
                db_database = db_env.get("POSTGRES_DB", "octo")
                _start_database(
                    runner,
                    db_name,
                    network,
                    labels,
                    plan["database"],
                    service=database_service,
                    tree=tree,
                )
                _wait_for_database(
                    runner, db_name, str(plan["database"]["engine"]), user=db_user
                )
                db_snapshot = snapshot_database(
                    runner,
                    engine=str(plan["database"]["engine"]),
                    container=db_name,
                    snapshot_dir=snapshot_dir,
                    run_id=run_id,
                    user=db_user,
                    database=db_database,
                )
            port = int(plan["container_port"])
            container_id = _start_internal_container(
                runner,
                name=container,
                image=image_id,
                network=network,
                labels=labels,
                service=app_service,
                tree=tree,
            )
            probe = (
                http_probe(container, port)
                if http_probe
                else _sidecar_probe(runner, container_id, port)
            )
            if _directory_listing(probe) or not probe.get("ok"):
                raise RuntimeRunError("runtime probe failed")
            return {
                "schema_version": 1,
                "app_id": app_id,
                "source_sha": plan["source_sha"],
                "source_build": True,
                "recipe": plan["recipe"],
                "image_id": image_id,
                "container_id": container_id,
                "container_port": port,
                "database": {
                    **(plan["database"] or {"engine": None}),
                    "snapshot_kind": None
                    if db_snapshot is None
                    else db_snapshot["kind"],
                    "snapshot": db_snapshot,
                },
                "probe": probe,
                "stopped": True,
            }
    finally:
        receipt["status"] = "stopping"
        write_receipt(state_dir, receipt)
        try:
            _cleanup_owned(runner, run_id, container=container, network=network)
            if plan.get("database"):
                _remove_owned(runner, ["docker", "rm", "-f", db_name])
        except RuntimeRunError:
            receipt["status"] = "cleanup_failed"
            write_receipt(state_dir, receipt)
            raise
        receipt["status"] = "stopped"
        write_receipt(state_dir, receipt)


def snapshot_database(
    runner: CommandRunner,
    *,
    engine: str,
    container: str,
    snapshot_dir: Path,
    run_id: str,
    user: str = "octo",
    database: str = "octo",
) -> dict[str, object]:
    archive = snapshot_dir / f"{run_id}-{engine}.dump"
    if engine == "sqlite":
        command = [
            "docker",
            "exec",
            container,
            "python",
            "-c",
            "import sqlite3; s=sqlite3.connect('/data/app.db'); d=sqlite3.connect('/tmp/snap.db'); s.backup(d); d.close(); s.close()",
        ]
        kind = "sqlite-backup"
    elif engine == "postgres":
        command = ["docker", "exec", container, "pg_dump", "-U", user, database]
        kind = "pg_dump"
    else:
        raise RuntimeRunError("unsupported database engine")
    result = _run_docker(runner, command, error="database snapshot failed")
    if engine == "sqlite":
        copied = snapshot_dir / f"{run_id}-sqlite.db"
        try:
            copy = runner(
                ["docker", "cp", f"{container}:/tmp/snap.db", str(copied)],
                timeout_s=30.0,
            )
        except (OSError, TimeoutError) as error:
            raise RuntimeRunError("database snapshot failed") from error
        if copy.returncode != 0 or not copied.is_file() or copied.stat().st_size == 0:
            raise RuntimeRunError("database snapshot failed")
        archive = copied
        payload = copied.read_bytes()
    else:
        payload = result.stdout.encode()
        if not payload:
            raise RuntimeRunError("database snapshot failed")
        archive.write_bytes(payload)
    return {
        "kind": kind,
        "archive": str(archive),
        "digest": hashlib.sha256(payload).hexdigest(),
    }


def restore_database(
    runner: CommandRunner,
    *,
    engine: str,
    container: str,
    snapshot: dict[str, object],
    user: str = "octo",
    database: str = "octo",
) -> dict[str, object]:
    archive = Path(str(snapshot["archive"]))
    if not archive.is_file():
        raise RuntimeRunError("database snapshot is missing")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != snapshot["digest"]:
        raise RuntimeRunError("database snapshot digest mismatch")
    if engine == "postgres":
        _copy_into_container(runner, archive, container, "/tmp/snap.sql")
        _run_docker(
            runner,
            [
                "docker",
                "exec",
                container,
                "psql",
                "-U",
                user,
                "-d",
                database,
                "-f",
                "/tmp/snap.sql",
            ],
            error="database restore failed",
        )
    elif engine == "sqlite":
        _copy_into_container(runner, archive, container, "/tmp/snap.db")
        _run_docker(
            runner,
            [
                "docker",
                "exec",
                container,
                "python",
                "-c",
                "from pathlib import Path; import sqlite3; Path('/data').mkdir(exist_ok=True); s=sqlite3.connect('/tmp/snap.db'); d=sqlite3.connect('/data/app.db'); s.backup(d); d.close(); s.close()",
            ],
            error="database restore failed",
        )
    else:
        raise RuntimeRunError("unsupported database engine")
    return {"restored": True, "digest": digest, "engine": engine}


def kill_database(runner: CommandRunner, container: str) -> None:
    _run_docker(
        runner, ["docker", "rm", "-f", container], error="database kill failed"
    )


def _prepare_dockerfile(tree: Path, plan: dict[str, object]) -> Path:
    if plan["dockerfile"]:
        return tree / str(plan["dockerfile"])
    runtime = plan["package_runtime"] or {}
    recipe = str(plan["recipe"])
    base = _PACKAGE_BASE[recipe]
    start = runtime.get("start_argv")
    if not isinstance(start, list) or not start:
        raise StackPlanError("unsupported runtime plan: package start command is missing")
    if any(token == "http.server" for token in start):
        raise StackPlanError(
            "unsupported runtime plan: python -m http.server is not an app entry point"
        )
    dockerfile = tree / "Dockerfile.octo-package"
    dockerfile.write_text(
        f"FROM {base}\nWORKDIR /app\nCOPY . .\n"
        f"CMD {json.dumps(start)}\n"
    )
    return dockerfile


def _package_runtime(repo: Path, recipe: str) -> dict[str, object]:
    if recipe == "node":
        return _node_runtime(repo)
    start = _python_start_argv(repo)
    return {"base": _PACKAGE_BASE["python"], "start_argv": start}


def _node_runtime(repo: Path) -> dict[str, object]:
    package_path = repo / "package.json"
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise StackPlanError(
            "unsupported runtime plan: package.json is unreadable"
        ) from error
    if not isinstance(package, dict):
        raise StackPlanError("unsupported runtime plan: package.json is unreadable")
    scripts = package.get("scripts") if isinstance(package.get("scripts"), dict) else {}
    if isinstance(scripts, dict) and scripts.get("start"):
        start = ["npm", "start"]
    elif (repo / "server.js").is_file():
        start = ["node", "server.js"]
    else:
        raise StackPlanError(
            "unsupported runtime plan: node package has no start script or server.js"
        )
    dependencies = package.get("dependencies")
    optional = package.get("optionalDependencies")
    needs_install = bool(dependencies) or bool(optional)
    install_argv: list[str] | None = None
    if needs_install:
        if (repo / "yarn.lock").is_file() and not (repo / "package-lock.json").is_file():
            raise StackPlanError(
                "unsupported runtime plan: yarn.lock is present without package-lock.json"
            )
        if (repo / "pnpm-lock.yaml").is_file() and not (
            repo / "package-lock.json"
        ).is_file():
            raise StackPlanError(
                "unsupported runtime plan: pnpm-lock.yaml is present without package-lock.json"
            )
        install_argv = (
            ["npm", "ci", "--omit=dev"]
            if (repo / "package-lock.json").is_file()
            else ["npm", "install", "--omit=dev"]
        )
    return {
        "base": _PACKAGE_BASE["node"],
        "start_argv": start,
        "install_argv": install_argv,
        "evidence": "package.json",
    }


def _python_start_argv(repo: Path) -> list[str]:
    for name in _PYTHON_ENTRY_FILES:
        if (repo / name).is_file():
            return ["python", name]
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise StackPlanError(
                "unsupported runtime plan: pyproject.toml is unreadable"
            ) from error
        scripts = {}
        project = data.get("project")
        if isinstance(project, dict) and isinstance(project.get("scripts"), dict):
            scripts = project["scripts"]
        for target in scripts.values():
            module = str(target).split(":", 1)[0]
            candidate = repo / (module.replace(".", "/") + ".py")
            package_init = repo / module.replace(".", "/") / "__init__.py"
            if candidate.is_file():
                return ["python", str(candidate.relative_to(repo))]
            if package_init.is_file():
                return ["python", "-m", module]
    raise StackPlanError(
        "unsupported runtime plan: python package has no application entry point"
    )


def _install_node_dependencies(
    runner: CommandRunner,
    tree: Path,
    runtime: dict[str, object],
    run_id: str,
    labels: dict[str, str],
) -> None:
    """Install in a container: a package's install scripts are the app's own code,
    and on this machine they could read octo's keys and files."""
    install = runtime.get("install_argv")
    if not install:
        return
    if (tree / "node_modules").is_dir():
        return
    command = [
        "docker", "run", "--rm", "--pull=never",
        "--name", f"agentteam-install-{run_id}",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", "1g",
        "--pids-limit", "256",
        "-e", "HOME=/tmp",
        "-v", f"{tree}:/app",
        "-w", "/app",
    ]
    for key, value in labels.items():
        command.extend(["--label", f"{key}={value}"])
    _run_docker(
        runner,
        [*command, _PACKAGE_BASE["node"], *install],
        error="node dependency install failed",
        timeout_s=180.0,
    )
    if not (tree / "node_modules").is_dir():
        raise RuntimeRunError("node dependency install failed")


def _compose_services(repo: Path, detection: Detection) -> list[dict[str, object]]:
    services: list[dict[str, object]] = []
    for item in detection.compose_files:
        compose_path = repo / item.path
        if not compose_path.is_file():
            continue
        text = compose_path.read_text(encoding="utf-8")
        for document in yaml.safe_load_all(text):
            if not isinstance(document, dict):
                continue
            raw = document.get("services")
            if not isinstance(raw, dict):
                continue
            for name, service in raw.items():
                if isinstance(service, dict):
                    services.append({"name": name, **service, "compose": item.path})
    return services


def _database_service(services: list[dict[str, object]]) -> dict[str, object] | None:
    for service in services:
        image = str(service.get("image") or "")
        engine = _engine_for_image(image)
        if engine:
            return {
                "engine": engine,
                "image": image,
                "service": service.get("name"),
            }
    return None


def _app_service(services: list[dict[str, object]]) -> dict[str, object] | None:
    builds = [item for item in services if item.get("build")]
    if len(builds) != 1:
        return None
    return builds[0]


def _service_named(
    services: list[dict[str, object]], name: object
) -> dict[str, object] | None:
    if not isinstance(name, str) or not name:
        return None
    for service in services:
        if service.get("name") == name:
            return service
    return None


def _engine_for_image(image: str) -> str | None:
    name = image.split("/", 1)[-1].split(":", 1)[0].lower()
    return _DB_ENGINES.get(name)


def _only_database_images(repo: Path, detection: Detection) -> bool:
    services = _compose_services(repo, detection)
    image_services = [item for item in services if item.get("image") and not item.get("build")]
    return bool(image_services) and all(
        _engine_for_image(str(item.get("image") or "")) for item in image_services
    )


def _compose_build(repo: Path, detection: Detection) -> tuple[str, str]:
    services = _compose_services(repo, detection)
    builds = [item for item in services if item.get("build")]
    if len(builds) != 1:
        raise StackPlanError("exactly one source-built compose service is required")
    build = builds[0]["build"]
    compose_dir = Path(str(builds[0]["compose"])).parent
    if isinstance(build, str):
        context = (compose_dir / build).as_posix()
        dockerfile = (Path(context) / "Dockerfile").as_posix()
    elif isinstance(build, dict):
        context = (compose_dir / str(build.get("context") or ".")).as_posix()
        dockerfile = (
            Path(context) / str(build.get("dockerfile") or "Dockerfile")
        ).as_posix()
    else:
        raise StackPlanError("compose build recipe is invalid")
    context = "." if context in {".", ""} else context.lstrip("./")
    dockerfile = dockerfile.lstrip("./")
    if not (repo / dockerfile).is_file():
        raise StackPlanError("compose source Dockerfile is missing")
    return dockerfile, context if context != "." else "."


def _container_port(
    repo: Path,
    app_service: dict[str, object] | None,
    dockerfile: str,
    recipe: str,
) -> int:
    if app_service is not None:
        ports = _service_container_ports(app_service.get("ports"))
        if ports:
            return ports[0]
    if dockerfile:
        exposed = _dockerfile_expose(repo / dockerfile)
        if exposed:
            return exposed[0]
    if recipe in {"python", "node"}:
        return 8080
    return 8080


def _service_container_ports(value: object) -> list[int]:
    return _port_numbers(value)


def _dockerfile_expose(path: Path) -> list[int]:
    if not path.is_file():
        return []
    ports: list[int] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped.upper().startswith("EXPOSE "):
            continue
        for token in stripped.split()[1:]:
            spec = token.split("/", 1)[0]
            if spec.isdigit():
                ports.append(int(spec))
    return ports


def _create_internal_network(
    runner: CommandRunner, name: str, labels: dict[str, str]
) -> None:
    command = ["docker", "network", "create", "--internal"]
    for key, value in labels.items():
        command.extend(["--label", f"{key}={value}"])
    command.append(name)
    _run_docker(runner, command, error="runtime network create failed")


def _start_internal_container(
    runner: CommandRunner,
    *,
    name: str,
    image: str,
    network: str,
    labels: dict[str, str],
    service: dict[str, object] | None = None,
    tree: Path | None = None,
) -> str:
    command = [
        "docker",
        "run",
        "-d",
        "--pull=never",
        "--name",
        name,
        "--network",
        network,
        "--memory",
        "1g",
        "--pids-limit",
        "256",
    ]
    command.extend(_runtime_flags(tree, service, network_alias=True))
    for key, value in labels.items():
        command.extend(["--label", f"{key}={value}"])
    command.append(image)
    command.extend(_service_command(service))
    result = _run_docker(runner, command, error="runtime start failed")
    container_id = result.stdout.strip()
    if not container_id:
        raise RuntimeRunError("runtime start failed")
    return container_id


def _start_database(
    runner: CommandRunner,
    name: str,
    network: str,
    labels: dict[str, str],
    database: dict[str, object],
    *,
    service: dict[str, object] | None = None,
    tree: Path | None = None,
) -> None:
    image = str(database.get("image") or "postgres:16")
    command = [
        "docker",
        "run",
        "-d",
        "--pull=never",
        "--name",
        name,
        "--network",
        network,
    ]
    env = _service_environment(tree, service)
    if "POSTGRES_USER" not in env:
        command.extend(["-e", "POSTGRES_USER=octo"])
    if "POSTGRES_PASSWORD" not in env:
        command.extend(["-e", "POSTGRES_PASSWORD=octo"])
    if "POSTGRES_DB" not in env:
        command.extend(["-e", "POSTGRES_DB=octo"])
    command.extend(_runtime_flags(tree, service, network_alias=True))
    alias = str(database.get("service") or "")
    if alias and (service is None or service.get("name") != alias):
        command.extend(["--network-alias", alias])
    for key, value in labels.items():
        command.extend(["--label", f"{key}={value}"])
    command.append(image)
    command.extend(_service_command(service))
    _run_docker(runner, command, error="database start failed")


def _runtime_flags(
    tree: Path | None,
    service: dict[str, object] | None,
    *,
    network_alias: bool,
) -> list[str]:
    if service is None:
        return []
    flags: list[str] = []
    alias = str(service.get("name") or "")
    if network_alias and alias:
        flags.extend(["--network-alias", alias])
        flags.extend(["--hostname", alias])
    for key, value in _service_environment(tree, service).items():
        flags.extend(["-e", f"{key}={value}"])
    if tree is not None:
        for env_file in _service_env_files(tree, service):
            flags.extend(["--env-file", str(env_file)])
    return flags


def _service_environment(
    tree: Path | None, service: dict[str, object] | None
) -> dict[str, str]:
    del tree
    if service is None:
        return {}
    raw = service.get("environment")
    env: dict[str, str] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if value is None:
                continue
            env[str(key)] = str(value)
    elif isinstance(raw, list):
        for item in raw:
            text = str(item)
            if "=" not in text:
                continue
            key, value = text.split("=", 1)
            env[key] = value
    return env


def _service_env_files(tree: Path, service: dict[str, object]) -> list[Path]:
    raw = service.get("env_file")
    entries: list[object]
    if raw is None:
        return []
    if isinstance(raw, list):
        entries = raw
    else:
        entries = [raw]
    compose_dir = (tree / str(service.get("compose") or ".")).parent
    files: list[Path] = []
    for entry in entries:
        required = True
        if isinstance(entry, dict):
            relative = str(entry.get("path") or "")
            required = bool(entry.get("required", True))
        else:
            relative = str(entry)
        if not relative:
            continue
        candidate = (compose_dir / relative).resolve()
        try:
            candidate.relative_to(tree.resolve())
        except ValueError as error:
            raise RuntimeRunError("compose env_file escapes the source tree") from error
        if candidate.is_file():
            _refuse_host_variables(candidate)
            files.append(candidate)
        elif required:
            raise RuntimeRunError("compose env_file is missing")
    return files


def _refuse_host_variables(env_file: Path) -> None:
    """Docker fills a bare NAME in an env file from the environment octo runs in."""
    for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        entry = line.strip()
        if entry and not entry.startswith("#") and "=" not in entry:
            raise RuntimeRunError("compose env_file asks for a variable of the host")


def _service_command(service: dict[str, object] | None) -> list[str]:
    if service is None or "command" not in service:
        return []
    raw = service.get("command")
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if isinstance(raw, str):
        return shlex.split(raw)
    raise RuntimeRunError("compose command is invalid")


def _wait_for_database(
    runner: CommandRunner, container: str, engine: str, *, user: str = "octo"
) -> None:
    if engine != "postgres":
        return
    for _ in range(30):
        try:
            result = runner(
                ["docker", "exec", container, "pg_isready", "-U", user],
                timeout_s=5.0,
            )
        except (OSError, TimeoutError):
            result = None
        if result is not None and result.returncode == 0:
            return
        time.sleep(0.2)
    raise RuntimeRunError("database start failed")


def _copy_into_container(
    runner: CommandRunner, archive: Path, container: str, dest: str
) -> None:
    try:
        copied = runner(
            ["docker", "cp", str(archive), f"{container}:{dest}"],
            timeout_s=30.0,
        )
    except (OSError, TimeoutError) as error:
        raise RuntimeRunError("database restore failed") from error
    if copied.returncode != 0:
        raise RuntimeRunError("database restore failed")


def _directory_listing(probe: dict[str, object]) -> bool:
    body = str(probe.get("body") or "")
    return _DIRECTORY_LISTING in body

