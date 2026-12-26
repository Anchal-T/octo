"""Start an app from a source tree and keep it running while octo uses it.

Every app becomes one Docker Compose project on a network with no way out. An
`octo` container sits on that network with the browser in it. The app answers
on localhost there, as it would on its owner's laptop.

Installing dependencies needs the internet, so image builds have it. The
running app does not: it can't email anyone or call a payment provider.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Self

import yaml

from .recipe import Recipe, RecipeError, find_recipe

TOOLS_IMAGE = "octo-tools:1"
BUILD_TIMEOUT_S = 1200.0
UP_TIMEOUT_S = 300.0
FIND_APP_TIMEOUT_S = 120.0
REQUEST_TIMEOUT_S = 90.0
_DRIVER_SOURCE = (Path(__file__).parent / "driver.py").read_text(encoding="utf-8")
_SERVICE_KEYS = {
    "image", "command", "entrypoint", "environment", "healthcheck", "working_dir",
    "user", "init", "shm_size", "tmpfs", "stop_signal", "ports", "platform",
}
_BUILD_KEYS = {"dockerfile", "dockerfile_inline", "args", "target"}
_LIMITS: dict[str, Any] = {
    "mem_limit": "2g",
    "pids_limit": 1024,
    "cap_drop": ["ALL"],
    # What database images and most Dockerfiles need to drop root by themselves.
    "cap_add": ["CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL", "NET_BIND_SERVICE", "SETGID", "SETUID"],
    "security_opt": ["no-new-privileges:true"],
}


# "internal" alone still lets a container reach the host through the bridge's
# gateway address, and with it anything the host serves.
_NETWORK = {
    "internal": True,
    "driver_opts": {
        "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
        "com.docker.network.bridge.gateway_mode_ipv6": "isolated",
    },
}
MIN_DOCKER = 28


class AppStartError(RuntimeError):
    """The app did not start. The message is safe to show its owner."""


class BrowserError(RuntimeError):
    """The browser or the app went away mid-use."""


Docker = Callable[..., subprocess.CompletedProcess[str]]


def run_docker(
    argv: Sequence[str], *, timeout_s: float, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["docker", *argv],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise AppStartError(f"docker {argv[0]} took longer than {timeout_s:.0f}s") from error


def _clean_env() -> dict[str, str]:
    """Compose fills ${VAR} from the environment, so give it none of ours."""
    kept = {"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"}
    return {key: value for key, value in os.environ.items() if key in kept}


def _inside(tree: Path, *parts: str) -> Path:
    path = (tree.joinpath(*parts)).resolve()
    if not path.is_relative_to(tree.resolve()):
        raise RecipeError("the compose file points outside the repo")
    return path


def _escape(value: str) -> str:
    return value.replace("$", "$$")


def _read_env_file(path: Path) -> dict[str, str]:
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            matched = re.fullmatch(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)", line)
            if matched:
                values[matched[1]] = matched[2].strip().strip("\"'")
    return values


def clean_compose(tree: Path, recipe: Recipe) -> tuple[dict[str, Any], dict[str, list[tuple[Path, str]]]]:
    """Keep what an app needs from its compose file and nothing that reaches the host.

    Returns the services and, for each, the repo files it expects to have mounted.
    """
    path = _inside(tree, recipe.compose_file)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    here = path.parent.relative_to(tree).as_posix()
    services: dict[str, Any] = {}
    mounts: dict[str, list[tuple[Path, str]]] = {}
    declared = raw.get("services") if isinstance(raw, dict) else None
    if not isinstance(declared, dict):
        raise RecipeError(f"{recipe.compose_file} has no services")
    if raw.get("include") or any(isinstance(item, dict) and "extends" in item for item in declared.values()):
        raise RecipeError(f"{recipe.compose_file} uses include or extends, which octo can't follow yet")
    kept = {
        str(name): item
        for name, item in declared.items()
        if isinstance(item, dict) and not item.get("profiles")
    }
    for name, item in kept.items():
        if name == "octo":
            raise RecipeError("a compose service is named octo, which octo uses itself")
        service = {key: item[key] for key in _SERVICE_KEYS if key in item}
        build = item.get("build")
        if build is not None:
            build = {"context": build} if isinstance(build, str) else dict(build)
            context = str(build.get("context", "."))
            if "://" in context or context.startswith("git@"):
                raise RecipeError(f"{name} builds from {context}, not from this repo")
            context_dir = _inside(tree, here, context)
            if "dockerfile" in build:
                _inside(tree, context_dir.relative_to(tree).as_posix(), str(build["dockerfile"]))
            service["build"] = {
                "context": str(context_dir),
                **{key: build[key] for key in _BUILD_KEYS if key in build},
            }
            service.pop("image", None)  # never tag over an image on the host
        depends = item.get("depends_on") or {}
        if isinstance(depends, list):
            depends = {dependency: {"condition": "service_started"} for dependency in depends}
        service["depends_on"] = {key: value for key, value in depends.items() if key in kept}
        environment = item.get("environment") or {}
        if isinstance(environment, list):
            pairs = [str(entry).partition("=") for entry in environment]
            environment = {key: value if separator else None for key, separator, value in pairs}
        files = item.get("env_file") or []
        for entry in [files] if isinstance(files, (str, dict)) else files:
            name_in_repo = str(entry.get("path") if isinstance(entry, dict) else entry)
            found = _read_env_file(_inside(tree, here, name_in_repo))
            environment = {
                **{key: _escape(value) for key, value in (found or recipe.env).items()},
                **environment,
            }
        service["environment"] = {
            # A bare name means "take it from my shell", which is the example value here.
            key: _escape(recipe.env.get(key, "")) if value is None else value
            for key, value in environment.items()
        }
        aliases = [item[key] for key in ("container_name", "hostname") if isinstance(item.get(key), str)]
        networks = item.get("networks")
        if isinstance(networks, dict):
            for network in networks.values():
                aliases += (network or {}).get("aliases", [])
        service["networks"] = {"app": {"aliases": sorted(set(aliases))}}
        services[name] = service
        for volume in item.get("volumes") or []:
            if isinstance(volume, dict):
                source, target = str(volume.get("source", "")), str(volume.get("target", ""))
                if volume.get("type") != "bind":
                    continue
            else:
                source, _, rest = str(volume).partition(":")
                target = rest.partition(":")[0]
            if not target or not source.startswith((".", "/", "~", "$")):
                continue  # a named or anonymous volume starts empty anyway
            if source.startswith(("/", "~", "$")):
                raise RecipeError(f"{name} mounts {source} from the host, which octo won't do")
            local = _inside(tree, here, source)
            if local.exists():
                mounts.setdefault(name, []).append((local, target))
    return services, mounts


class AppProcess:
    """One app version. `reset` gives it back exactly as if just installed."""

    def __init__(
        self,
        tree: Path,
        name: str,
        *,
        recipe: Recipe | None = None,
        tools_image: str = TOOLS_IMAGE,
        build_network: str = "",
        docker: Docker = run_docker,
    ) -> None:
        if re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,60}", name) is None:
            raise ValueError("invalid app name")
        self.tree = tree.resolve()
        self.name = name
        self.recipe = recipe or find_recipe(self.tree)
        self.tools_image = tools_image
        self.build_network = build_network
        self.docker = docker
        self.origin = ""
        self._work = Path(tempfile.mkdtemp(prefix="octo-app-"))
        self._file = self._work / "compose.json"
        self._mounts: dict[str, list[tuple[Path, str]]] = {}
        self._app_services: list[str] = []
        self._preferred: list[int] = []
        self._process: subprocess.Popen[str] | None = None
        self._replies: queue.Queue[str | None] = queue.Queue()
        self._built = False

    # -- lifecycle ---------------------------------------------------------

    def build(self) -> None:
        if self._built:
            return
        # Older versions ignore the isolated setting without saying so.
        version = self.docker(["version", "--format", "{{.Server.Version}}"], timeout_s=30)
        major = version.stdout.strip().partition(".")[0]
        if not major.isdigit() or int(major) < MIN_DOCKER:
            raise AppStartError(f"octo needs Docker {MIN_DOCKER} or newer to keep apps away from this machine")
        self._write_compose()
        self._compose("down", "--volumes", "--remove-orphans", "--timeout", "0", timeout_s=120)
        built = self._compose("build", timeout_s=BUILD_TIMEOUT_S)
        if built.returncode != 0:
            raise AppStartError("the app did not build:\n" + _tail(built.stderr or built.stdout))
        self._built = True

    def reset(self) -> None:
        """Start again with an empty database and no one signed in."""
        self.build()
        self._stop_browser()
        self._compose("down", "--volumes", "--timeout", "0", timeout_s=120)
        created = self._compose("create", "--no-build", timeout_s=UP_TIMEOUT_S)
        if created.returncode != 0:
            raise AppStartError("the app's containers could not be created:\n" + _tail(created.stderr))
        for service, files in self._mounts.items():
            container = self._container(service)
            for source, target in files:
                origin = f"{source}/." if source.is_dir() else str(source)
                copied = self.docker(["cp", origin, f"{container}:{target}"], timeout_s=120)
                if copied.returncode != 0:
                    raise AppStartError(f"could not give {service} its files:\n" + _tail(copied.stderr))
        started = self._compose("up", "--detach", "--no-build", timeout_s=UP_TIMEOUT_S)
        if started.returncode != 0:
            raise AppStartError("the app did not start:\n" + _tail(started.stderr) + "\n" + self.logs())
        self._start_browser()
        try:
            found = self.request(
                "find_app",
                timeout_s=FIND_APP_TIMEOUT_S + 30,
                preferred=self._preferred,
                only_preferred=bool(self.recipe.ports) or self.recipe.kind == "compose",
                wait_s=FIND_APP_TIMEOUT_S,
            )
        except BrowserError as error:
            raise AppStartError(f"{error}\n{self.logs()}") from error
        if found.get("no_page"):
            raise AppStartError(
                f"the app answered at {found['origin']} but served no page there. "
                "octo can only use apps that open in a browser"
            )
        self.origin = found["origin"]
        self.request("open", origin=self.origin)

    def close(self) -> None:
        self._stop_browser()
        if self._file.is_file():
            self._compose(
                "down", "--volumes", "--remove-orphans", "--rmi", "local", "--timeout", "0", timeout_s=120
            )
        shutil.rmtree(self._work, ignore_errors=True)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- using the app -----------------------------------------------------

    def step(self, step: dict[str, Any]) -> dict[str, Any]:
        return self.request("step", step=step)

    def check(self, check: dict[str, Any]) -> bool:
        return bool(self.request("check", check=check)["holds"])

    def picture(self) -> bytes:
        return base64.b64decode(self.request("picture", timeout_s=15)["jpeg"])

    def logs(self, lines: int = 40) -> str:
        result = self._compose("logs", "--no-color", "--no-log-prefix", "--tail", str(lines), *self._app_services, timeout_s=30)
        return _tail(result.stdout + result.stderr, 3000)

    def request(self, op: str, *, timeout_s: float = REQUEST_TIMEOUT_S, **arguments: Any) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdin is None:
            raise BrowserError("the browser is not running")
        try:
            process.stdin.write(json.dumps({"op": op, **arguments}) + "\n")
            process.stdin.flush()
            line = self._replies.get(timeout=timeout_s)
        except (BrokenPipeError, queue.Empty) as error:
            self._stop_browser()
            raise BrowserError("the browser stopped answering") from error
        if line is None:
            self._stop_browser()
            raise BrowserError("the browser stopped")
        reply = json.loads(line)
        if not reply["ok"]:
            raise BrowserError(reply["error"])
        return reply["result"]

    # -- internals ---------------------------------------------------------

    def _write_compose(self) -> None:
        recipe = self.recipe
        services: dict[str, Any] = {}
        if recipe.compose_file:
            services, self._mounts = clean_compose(self.tree, recipe)
        if recipe.kind != "compose":
            services["octo-app"] = self._single_service(services)
        self._app_services = [name for name, item in services.items() if "build" in item]
        env_file = self._work / "values.env"
        env_file.write_text(
            "".join(
                f"{key}={json.dumps(value).replace('$', chr(92) + '$')}\n"
                for key, value in recipe.env.items()
            ),
            encoding="utf-8",
        )
        self._save(services)
        # Compose resolves ${VARS} and the many ways to write a port.
        resolved = self._compose("config", "--format", "json", timeout_s=60)
        if resolved.returncode != 0:
            raise AppStartError("the compose file is not valid:\n" + _tail(resolved.stderr))
        services = json.loads(resolved.stdout)["services"]

        forwards = []
        ordered = sorted(services.items(), key=lambda pair: "build" not in pair[1])
        for name, service in ordered:
            for port in service.pop("ports", None) or []:
                published = int(str(port.get("published") or port["target"]).split("-")[0])
                forwards.append([published, name, int(port["target"])])
            service.update(_LIMITS)
            service["restart"] = "no"
        if recipe.kind == "compose":
            self._preferred = [*recipe.ports, *(port for port, _, _ in forwards)]
            if not self._preferred:
                raise RecipeError(f"{recipe.compose_file} publishes no port, so octo can't open the app")
        else:
            self._preferred = [*recipe.ports, 3000, 5173, 8000, 8080, 5000, 4200, 4321]
        services["octo"] = {
            "image": self.tools_image,
            "command": ["python3", "-u", "-c", _escape(_DRIVER_SOURCE), json.dumps({"wait": True, "forwards": forwards})],
            "networks": {"app": {}},
            "init": True,
            "shm_size": "512m",
            **_LIMITS,
        }
        self._save(services)

    def _single_service(self, sidecars: dict[str, Any]) -> dict[str, Any]:
        recipe = self.recipe
        build: dict[str, Any] = {"context": str(_inside(self.tree, recipe.root))}
        if recipe.generated:
            build["dockerfile_inline"] = _escape(recipe.generated)
            self._write_ignore(Path(build["context"]))
        else:
            build["dockerfile"] = str(_inside(self.tree, recipe.dockerfile))
        environment = dict(recipe.env)
        if "$PORT" in recipe.generated or "${PORT" in recipe.generated:
            environment.setdefault("PORT", "8000")
        return {
            "build": build,
            "environment": {key: _escape(value) for key, value in environment.items()},
            # Sharing octo's network makes the app's own localhost work, whatever
            # port or address it listens on.
            "network_mode": "service:octo",
            "depends_on": {
                "octo": {"condition": "service_started"},
                **{
                    name: {"condition": "service_healthy" if "healthcheck" in item else "service_started"}
                    for name, item in sidecars.items()
                },
            },
        }

    @staticmethod
    def _write_ignore(context: Path) -> None:
        path = context / ".dockerignore"
        if not path.exists():
            path.write_text(".git\nnode_modules\n**/node_modules\n.venv\n", encoding="utf-8")

    def _save(self, services: dict[str, Any]) -> None:
        if self.build_network:
            for service in services.values():
                if "build" in service:
                    service["build"]["network"] = self.build_network
        if "octo" not in services:
            services = {**services, "octo": {"image": self.tools_image}}
        document = {"name": self.name, "services": services, "networks": {"app": _NETWORK}}
        self._file.write_text(json.dumps(document), encoding="utf-8")

    def _compose(self, *arguments: str, timeout_s: float) -> subprocess.CompletedProcess[str]:
        return self.docker(
            [
                "compose", "--project-name", self.name, "--file", str(self._file),
                "--env-file", str(self._work / "values.env"), *arguments,
            ],
            timeout_s=timeout_s,
            env=_clean_env(),
        )

    def _container(self, service: str) -> str:
        found = self._compose("ps", "--all", "--quiet", service, timeout_s=30).stdout.split()
        if not found:
            raise AppStartError(f"{service} has no container")
        return found[0]

    def _start_browser(self) -> None:
        self._process = subprocess.Popen(
            ["docker", "exec", "-i", self._container("octo"), "python3", "-u", "-c", _DRIVER_SOURCE],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        replies: queue.Queue[str | None] = queue.Queue()
        self._replies = replies
        output = self._process.stdout
        assert output is not None

        def read() -> None:
            for line in output:
                replies.put(line)
            replies.put(None)

        threading.Thread(target=read, daemon=True).start()

    def _stop_browser(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            process.kill()
            process.wait(timeout=10)
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass


def _tail(text: str, limit: int = 1500) -> str:
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text).strip()
    return text if len(text) <= limit else "…" + text[-limit:]
