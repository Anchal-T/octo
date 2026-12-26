"""Serve the memory, workflow, github and gateway apps from one Python process.

Every app keeps its own port and base URL, so no service configuration changes
and the Restate deployment URL stays `http://workflow:8002/restate/v1`. Only the
number of interpreters drops: one set of imported libraries instead of four.

    python -m deploy.runner.main

Settings (all optional):

    BACKEND_APPS                comma list, default "memory,workflow,github"
    BACKEND_HOST                bind address, default 0.0.0.0
    BACKEND_<APP>_PORT          defaults 8001, 8002, 8003, 8004 (gateway)
    GITHUB_MODE                 "poll" (default) or "api_only" (no poller)
    BACKEND_EXECUTOR_THREADS    asyncio default executor, default 16
    BACKEND_ANYIO_THREADS       Starlette sync-route threads, default 16
    BACKEND_GRACEFUL_TIMEOUT_S  seconds to let requests finish on stop, default 8

Exit codes: 0 clean stop, 1 a server failed or stopped on its own, 2 bad
configuration or an app that could not be loaded (no port was opened).

The apps share one trust boundary: the process holds every service's secrets.
Model-written code never runs here; it runs in the sandbox container.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from hypercorn.asyncio import serve
from hypercorn.config import Config

KNOWN_APPS = ("memory", "workflow", "github", "gateway")
DEFAULT_APPS = ("memory", "workflow", "github")
DEFAULT_PORTS = {"memory": 8001, "workflow": 8002, "github": 8003, "gateway": 8004}
GITHUB_MODES = ("poll", "api_only")


class ConfigError(ValueError):
    pass


def _number(
    env: Mapping[str, str], name: str, default: float, *, integer: bool
) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw) if integer else float(raw)
    except ValueError:
        kind = "an integer" if integer else "a number"
        raise ConfigError(f"{name} must be {kind}, got {raw!r}") from None


@dataclass(frozen=True)
class RunnerConfig:
    apps: tuple[str, ...]
    ports: dict[str, int]
    host: str
    github_mode: str
    executor_threads: int
    anyio_threads: int
    graceful_timeout: float

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> RunnerConfig:
        raw_apps = env.get("BACKEND_APPS")
        if raw_apps is None:
            apps = DEFAULT_APPS
        else:
            apps = tuple(part.strip() for part in raw_apps.split(",") if part.strip())
            if not apps:
                raise ConfigError("BACKEND_APPS must name at least one app")
        for index, name in enumerate(apps):
            if name not in KNOWN_APPS:
                raise ConfigError(
                    f"BACKEND_APPS: unknown app '{name}' (known: {', '.join(KNOWN_APPS)})"
                )
            if name in apps[:index]:
                raise ConfigError(f"app '{name}' is listed twice in BACKEND_APPS")

        ports = {}
        for name in KNOWN_APPS:
            variable = f"BACKEND_{name.upper()}_PORT"
            port = int(_number(env, variable, DEFAULT_PORTS[name], integer=True))
            if not 1 <= port <= 65535:
                raise ConfigError(f"{variable} must be between 1 and 65535, got {port}")
            ports[name] = port
        for index, name in enumerate(apps):
            for other in apps[:index]:
                if ports[name] == ports[other]:
                    raise ConfigError(
                        f"BACKEND_{name.upper()}_PORT and BACKEND_{other.upper()}_PORT "
                        f"use the same port {ports[name]}"
                    )

        github_mode = env.get("GITHUB_MODE", "poll").strip() or "poll"
        if github_mode not in GITHUB_MODES:
            raise ConfigError(
                f"GITHUB_MODE must be one of {', '.join(GITHUB_MODES)}, got {github_mode!r}"
            )

        executor = int(_number(env, "BACKEND_EXECUTOR_THREADS", 16, integer=True))
        anyio_threads = int(_number(env, "BACKEND_ANYIO_THREADS", 16, integer=True))
        for variable, value in (
            ("BACKEND_EXECUTOR_THREADS", executor),
            ("BACKEND_ANYIO_THREADS", anyio_threads),
        ):
            if value < 1:
                raise ConfigError(f"{variable} must be at least 1, got {value}")
        graceful = float(_number(env, "BACKEND_GRACEFUL_TIMEOUT_S", 8.0, integer=False))
        if graceful <= 0:
            raise ConfigError(
                f"BACKEND_GRACEFUL_TIMEOUT_S must be positive, got {graceful}"
            )

        return cls(
            apps=apps,
            ports=ports,
            host=env.get("BACKEND_HOST", "0.0.0.0").strip() or "0.0.0.0",
            github_mode=github_mode,
            executor_threads=executor,
            anyio_threads=anyio_threads,
            graceful_timeout=graceful,
        )


@dataclass(frozen=True)
class AppSpec:
    name: str
    port: int
    load: Callable[[], Any]
    cleanup: Callable[[], Awaitable[None]] | None = None


def load_app(name: str) -> Any:
    return importlib.import_module(f"services.{name}.app.main").app


def _validate_github_settings() -> None:
    from services.github.app.settings import GithubSettings

    GithubSettings.from_env().validate_for_start()


def _load_github_polling() -> Any:
    # The module builds its app at import, but only reads settings in its lifespan,
    # where a bad value would raise SystemExit inside a server task. Check it here.
    _validate_github_settings()
    return load_app("github")


def _github_api_only_spec(port: int) -> AppSpec:
    runtimes: list[Any] = []

    def load() -> Any:
        from services.github.app.main import build_runtime, create_app
        from services.github.app.settings import GithubSettings

        settings = GithubSettings.from_env()
        settings.validate_for_start()
        runtime = build_runtime(settings)
        runtimes.append(runtime)
        return create_app(runtime)

    async def cleanup() -> None:
        from services.github.app.main import close_runtime

        for runtime in runtimes:
            await close_runtime(runtime)

    return AppSpec("github", port, load=load, cleanup=cleanup)


def build_specs(config: RunnerConfig) -> list[AppSpec]:
    specs = []
    for name in config.apps:
        port = config.ports[name]
        if name == "github" and config.github_mode == "api_only":
            specs.append(_github_api_only_spec(port))
        elif name == "github":
            specs.append(AppSpec(name, port, load=_load_github_polling))
        else:
            specs.append(AppSpec(name, port, load=lambda name=name: load_app(name)))
    return specs


def configure_loop(*, executor_threads: int, anyio_threads: int) -> None:
    """Bound the two thread pools that sync run bodies and sync routes share."""
    import anyio.to_thread

    loop = asyncio.get_running_loop()
    loop.set_default_executor(
        ThreadPoolExecutor(max_workers=executor_threads, thread_name_prefix="backend")
    )
    anyio.to_thread.current_default_thread_limiter().total_tokens = anyio_threads


def _hypercorn_config(host: str, port: int, graceful_timeout: float) -> Config:
    config = Config()
    config.bind = [f"{host}:{port}"]
    config.graceful_timeout = graceful_timeout
    config.accesslog = None
    return config


def _log(message: str) -> None:
    print(f"backend: {message}", file=sys.stderr, flush=True)


async def serve_all(
    specs: list[AppSpec], host: str, stop: asyncio.Event, graceful_timeout: float
) -> int:
    """Run every app until `stop` is set; one failing server stops all of them."""
    apps = []
    for spec in specs:
        try:
            apps.append((spec, spec.load()))
        except (Exception, SystemExit) as error:  # noqa: BLE001 - any failure is a config error
            _log(f"cannot load '{spec.name}': {error!r}")
            return 2

    tasks = {
        asyncio.create_task(
            serve(
                app,
                _hypercorn_config(host, spec.port, graceful_timeout),
                shutdown_trigger=stop.wait,
            ),
            name=spec.name,
        ): spec
        for spec, app in apps
    }
    code = 0
    pending = set(tasks)
    while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            name = tasks[task].name
            if task.cancelled():
                error: BaseException | None = asyncio.CancelledError()
            else:
                error = task.exception()
            if error is not None:
                _log(f"'{name}' failed: {error!r}")
            elif not stop.is_set():
                _log(f"'{name}' stopped without being asked to")
            if error is not None or not stop.is_set():
                code = 1
                stop.set()

    for spec in specs:
        if spec.cleanup is not None:
            try:
                await spec.cleanup()
            except Exception as error:  # noqa: BLE001 - keep stopping the other apps
                _log(f"cleanup of '{spec.name}' failed: {error!r}")
                code = code or 1
    return code


async def _run(config: RunnerConfig) -> int:
    configure_loop(
        executor_threads=config.executor_threads, anyio_threads=config.anyio_threads
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    return await serve_all(
        build_specs(config), config.host, stop, config.graceful_timeout
    )


def main() -> int:
    try:
        config = RunnerConfig.from_env(os.environ)
    except ConfigError as error:
        _log(f"configuration error: {error}")
        return 2
    return asyncio.run(_run(config))


if __name__ == "__main__":
    sys.exit(main())
