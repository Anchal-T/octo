import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from deploy.runner import main as runner
from deploy.runner.main import AppSpec, ConfigError, RunnerConfig, serve_all

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_app(name, *, startup_error=None):
    """A bare ASGI app: answers its name; /slow blocks a worker thread for 0.6 s."""

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    if startup_error:
                        await send(
                            {
                                "type": "lifespan.startup.failed",
                                "message": startup_error,
                            }
                        )
                        return
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        elif scope["type"] == "http":
            if scope["path"] == "/slow":
                await asyncio.to_thread(time.sleep, 0.6)
            body = name.encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-length", str(len(body)).encode())],
                }
            )
            await send({"type": "http.response.body", "body": body})

    return app


def spec(name, port, **kwargs):
    return AppSpec(name=name, port=port, load=lambda: make_app(name, **kwargs))


async def get_when_up(client, url, timeout=8.0):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return await client.get(url)
        except httpx.TransportError:
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.05)


async def refuses_connections(url, timeout=8.0):
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient() as client:
        while time.monotonic() < deadline:
            try:
                await client.get(url, timeout=0.5)
            except httpx.TransportError:
                return True
            await asyncio.sleep(0.05)
    return False


@pytest.mark.anyio
async def test_serves_each_app_on_its_own_port_and_stops_cleanly():
    specs = [spec(name, free_port()) for name in ("memory", "workflow", "github")]
    stop = asyncio.Event()
    task = asyncio.create_task(serve_all(specs, "127.0.0.1", stop, graceful_timeout=1))
    async with httpx.AsyncClient() as client:
        for item in specs:
            response = await get_when_up(client, f"http://127.0.0.1:{item.port}/")
            assert response.text == item.name

    stop.set()

    assert await asyncio.wait_for(task, 10) == 0
    for item in specs:
        assert await refuses_connections(f"http://127.0.0.1:{item.port}/")


@pytest.mark.anyio
async def test_a_slow_threaded_route_in_one_app_does_not_delay_another_app():
    first, second = free_port(), free_port()
    stop = asyncio.Event()
    task = asyncio.create_task(
        serve_all(
            [spec("a", first), spec("b", second)], "127.0.0.1", stop, graceful_timeout=1
        )
    )
    try:
        async with httpx.AsyncClient() as client:
            await get_when_up(client, f"http://127.0.0.1:{first}/")
            await get_when_up(client, f"http://127.0.0.1:{second}/")
            slow = asyncio.create_task(client.get(f"http://127.0.0.1:{first}/slow"))
            await asyncio.sleep(0.1)

            started = time.monotonic()
            response = await client.get(f"http://127.0.0.1:{second}/")
            elapsed = time.monotonic() - started

            assert response.text == "b"
            assert elapsed < 0.3
            assert not slow.done()
            assert (await slow).text == "a"
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


@pytest.mark.anyio
async def test_an_app_that_fails_to_start_stops_the_others_and_reports_failure():
    good, bad, other = free_port(), free_port(), free_port()
    stop = asyncio.Event()
    specs = [
        spec("good", good),
        spec("bad", bad, startup_error="boom"),
        spec("other", other),
    ]

    code = await asyncio.wait_for(
        serve_all(specs, "127.0.0.1", stop, graceful_timeout=1), 20
    )

    assert code == 1
    assert stop.is_set()
    assert await refuses_connections(f"http://127.0.0.1:{good}/")
    assert await refuses_connections(f"http://127.0.0.1:{other}/")


@pytest.mark.anyio
async def test_a_port_that_is_already_taken_fails_fast_and_stops_the_others():
    taken, free = socket.socket(), free_port()
    taken.bind(("127.0.0.1", 0))
    taken.listen()
    stop = asyncio.Event()
    try:
        code = await asyncio.wait_for(
            serve_all(
                [spec("free", free), spec("clash", taken.getsockname()[1])],
                "127.0.0.1",
                stop,
                graceful_timeout=1,
            ),
            20,
        )
    finally:
        taken.close()

    assert code == 1
    assert await refuses_connections(f"http://127.0.0.1:{free}/")


@pytest.mark.anyio
async def test_an_app_that_cannot_be_loaded_is_a_configuration_error_before_any_port_opens():
    port = free_port()

    def broken():
        raise ImportError("no module named example")

    code = await serve_all(
        [spec("fine", port), AppSpec("broken", free_port(), load=broken)],
        "127.0.0.1",
        asyncio.Event(),
        graceful_timeout=1,
    )

    assert code == 2
    assert await refuses_connections(f"http://127.0.0.1:{port}/", timeout=0.5)


def test_config_defaults_serve_memory_workflow_and_github_on_the_existing_ports():
    config = RunnerConfig.from_env({})

    assert config.apps == ("memory", "workflow", "github")
    assert [config.ports[name] for name in config.apps] == [8001, 8002, 8003]
    assert config.host == "0.0.0.0"
    assert config.github_mode == "poll"
    assert config.executor_threads == 16
    assert config.anyio_threads == 16


def test_config_reads_overrides_and_the_opt_in_gateway():
    config = RunnerConfig.from_env(
        {
            "BACKEND_APPS": " memory , gateway ",
            "BACKEND_HOST": "127.0.0.1",
            "BACKEND_GATEWAY_PORT": "9004",
            "BACKEND_MEMORY_PORT": "9001",
            "GITHUB_MODE": "api_only",
            "BACKEND_EXECUTOR_THREADS": "4",
            "BACKEND_ANYIO_THREADS": "6",
            "BACKEND_GRACEFUL_TIMEOUT_S": "2.5",
        }
    )

    assert config.apps == ("memory", "gateway")
    assert (config.ports["memory"], config.ports["gateway"]) == (9001, 9004)
    assert config.host == "127.0.0.1"
    assert config.github_mode == "api_only"
    assert (config.executor_threads, config.anyio_threads) == (4, 6)
    assert config.graceful_timeout == 2.5


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"BACKEND_APPS": "memory,nope"}, "unknown app 'nope'"),
        ({"BACKEND_APPS": ""}, "at least one app"),
        ({"BACKEND_APPS": "memory,memory"}, "listed twice"),
        ({"GITHUB_MODE": "webhook"}, "GITHUB_MODE"),
        ({"BACKEND_MEMORY_PORT": "eighty"}, "BACKEND_MEMORY_PORT"),
        ({"BACKEND_MEMORY_PORT": "70000"}, "BACKEND_MEMORY_PORT"),
        ({"BACKEND_EXECUTOR_THREADS": "0"}, "BACKEND_EXECUTOR_THREADS"),
        ({"BACKEND_ANYIO_THREADS": "-3"}, "BACKEND_ANYIO_THREADS"),
        ({"BACKEND_GRACEFUL_TIMEOUT_S": "soon"}, "BACKEND_GRACEFUL_TIMEOUT_S"),
        (
            {"BACKEND_APPS": "memory,workflow", "BACKEND_WORKFLOW_PORT": "8001"},
            "same port",
        ),
    ],
)
def test_config_rejects_bad_values_with_a_message_naming_the_setting(env, message):
    with pytest.raises(ConfigError, match=message):
        RunnerConfig.from_env(env)


def test_main_returns_2_and_explains_on_a_bad_configuration(monkeypatch, capsys):
    monkeypatch.setenv("BACKEND_APPS", "memory,nope")

    assert runner.main() == 2
    assert "unknown app 'nope'" in capsys.readouterr().err


@pytest.mark.anyio
async def test_thread_limits_cap_executor_and_anyio_concurrency():
    import anyio.to_thread

    runner.configure_loop(executor_threads=3, anyio_threads=5)

    assert anyio.to_thread.current_default_thread_limiter().total_tokens == 5

    running = peak = 0
    lock = __import__("threading").Lock()

    def work():
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1

    loop = asyncio.get_running_loop()
    await asyncio.gather(*(loop.run_in_executor(None, work) for _ in range(12)))

    assert peak == 3


def _env(**extra):
    base = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", "/tmp"),
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return {**base, **extra}


def test_only_the_enabled_apps_are_imported():
    code = (
        "import sys; from deploy.runner.main import load_app; load_app('gateway');"
        "print(sorted({m.split('.')[1] for m in sys.modules if m.startswith('services.')}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['gateway']"


def _wait_for(url, process, timeout=40.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"runner exited early with {process.returncode}")
        try:
            return httpx.get(url, timeout=1.0)
        except httpx.TransportError:
            time.sleep(0.1)
    raise AssertionError(f"{url} never came up")


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals")
def test_real_memory_workflow_and_gateway_share_one_process_and_exit_0_on_sigterm():
    ports = {name: free_port() for name in ("memory", "workflow", "gateway")}
    process = subprocess.Popen(
        [sys.executable, "-m", "deploy.runner.main"],
        cwd=ROOT,
        env=_env(
            BACKEND_APPS="memory,workflow,gateway",
            BACKEND_HOST="127.0.0.1",
            BACKEND_MEMORY_PORT=str(ports["memory"]),
            BACKEND_WORKFLOW_PORT=str(ports["workflow"]),
            BACKEND_GATEWAY_PORT=str(ports["gateway"]),
            BACKEND_GRACEFUL_TIMEOUT_S="2",
        ),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # memory's /healthz needs XTDB, so use routes that need no backing service.
        assert (
            _wait_for(
                f"http://127.0.0.1:{ports['memory']}/openapi.json", process
            ).status_code
            == 200
        )
        assert _wait_for(
            f"http://127.0.0.1:{ports['workflow']}/healthz", process
        ).json() == {"status": "ok"}
        assert (
            _wait_for(
                f"http://127.0.0.1:{ports['gateway']}/healthz", process
            ).status_code
            == 200
        )
        threads = (
            len(os.listdir(f"/proc/{process.pid}/task"))
            if os.path.isdir("/proc")
            else None
        )

        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=20) == 0
        if threads is not None:
            assert threads < 40, f"{threads} threads at idle"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stderr.close()
