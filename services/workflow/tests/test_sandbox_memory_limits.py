import dataclasses
import subprocess

import pytest
from agentteam_common import Settings

from services.workflow.app.sandbox import DockerSandbox


def _recording_runner(commands):
    def runner(argv, *, input_text=None, timeout_s=None):
        commands.append(list(argv))
        out = "cid-1\n" if argv[:2] == ["docker", "create"] else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    return runner


def _start(tmp_path, **kwargs):
    commands = []
    sandbox = DockerSandbox(
        image="python:3.12-slim",
        repo_path=tmp_path,
        base_commit="a" * 40,
        runner=_recording_runner(commands),
        **kwargs,
    )
    sandbox.start()
    return next(c for c in commands if c[:2] == ["docker", "create"])


def _value_after(argv, flag):
    return argv[argv.index(flag) + 1]


def test_the_sandbox_container_keeps_the_1g_cap_by_default(tmp_path):
    create = _start(tmp_path)

    assert _value_after(create, "--memory") == "1g"
    assert _value_after(create, "--pids-limit") == "256"


def test_the_sandbox_memory_cap_is_configurable(tmp_path):
    assert _value_after(_start(tmp_path, memory="384m"), "--memory") == "384m"


def test_the_sandbox_container_carries_a_label_so_it_can_be_found_and_measured(
    tmp_path,
):
    create = _start(tmp_path)

    assert _value_after(create, "--label") == "agentteam.sandbox=1"


@pytest.mark.parametrize("bad", ["", "0", "-1g", "1.5g", "lots", "1gb", "m", "512 m"])
def test_the_sandbox_rejects_a_memory_value_docker_would_not_accept(tmp_path, bad):
    with pytest.raises(ValueError, match="memory"):
        DockerSandbox(image="x", repo_path=tmp_path, base_commit="a" * 40, memory=bad)


@pytest.mark.parametrize("good", ["64m", "512M", "1g", "2G", "1048576k", "268435456"])
def test_the_sandbox_accepts_the_usual_docker_memory_forms(tmp_path, good):
    DockerSandbox(image="x", repo_path=tmp_path, base_commit="a" * 40, memory=good)


def _env(monkeypatch, **values):
    for key in (
        "SANDBOX_MEMORY",
        "SCIP_NODE_MAX_OLD_SPACE_MB",
        "SCIP_NODE_SEMI_SPACE_MB",
        "SCIP_INDEX_MODE",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_settings_default_to_the_existing_limits(monkeypatch):
    _env(monkeypatch)
    settings = Settings.from_env()

    assert settings.sandbox_memory == "1g"
    assert settings.scip_node_max_old_space_mb is None
    assert settings.scip_node_semi_space_mb is None


def test_settings_read_the_new_limits_from_the_environment(monkeypatch):
    _env(
        monkeypatch,
        SANDBOX_MEMORY="384m",
        SCIP_NODE_MAX_OLD_SPACE_MB="320",
        SCIP_NODE_SEMI_SPACE_MB="1",
    )
    settings = Settings.from_env()

    assert settings.sandbox_memory == "384m"
    assert settings.scip_node_max_old_space_mb == 320
    assert settings.scip_node_semi_space_mb == 1


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("SANDBOX_MEMORY", "lots", "SANDBOX_MEMORY"),
        ("SANDBOX_MEMORY", "0", "SANDBOX_MEMORY"),
        ("SCIP_NODE_MAX_OLD_SPACE_MB", "big", "SCIP_NODE_MAX_OLD_SPACE_MB"),
        ("SCIP_NODE_MAX_OLD_SPACE_MB", "10", "SCIP_NODE_MAX_OLD_SPACE_MB"),
        ("SCIP_NODE_MAX_OLD_SPACE_MB", "-5", "SCIP_NODE_MAX_OLD_SPACE_MB"),
        ("SCIP_NODE_SEMI_SPACE_MB", "0", "SCIP_NODE_SEMI_SPACE_MB"),
        ("SCIP_NODE_SEMI_SPACE_MB", "huge", "SCIP_NODE_SEMI_SPACE_MB"),
        ("SCIP_NODE_SEMI_SPACE_MB", "512", "SCIP_NODE_SEMI_SPACE_MB"),
    ],
)
def test_settings_reject_values_that_would_break_the_limit(
    monkeypatch, name, value, message
):
    _env(monkeypatch, **{name: value})

    with pytest.raises(ValueError, match=message):
        Settings.from_env()


def test_make_sandbox_passes_the_configured_memory(monkeypatch, tmp_path):
    from services.workflow.app import issue_run_v2

    monkeypatch.setattr(
        issue_run_v2,
        "settings",
        dataclasses.replace(
            issue_run_v2.settings,
            sandbox_memory="256m",
            sandbox_repo_path=str(tmp_path),
        ),
    )

    sandbox = issue_run_v2.make_sandbox("a" * 40)

    assert sandbox.memory == "256m"


def test_scip_index_mode_defaults_to_on_demand_and_accepts_cache_only(monkeypatch):
    _env(monkeypatch)
    assert Settings.from_env().scip_index_mode == "on_demand"

    _env(monkeypatch, SCIP_INDEX_MODE="cache_only")
    assert Settings.from_env().scip_index_mode == "cache_only"

    _env(monkeypatch, SCIP_INDEX_MODE="")
    assert Settings.from_env().scip_index_mode == "on_demand"


@pytest.mark.parametrize("value", ["cache-only", "off", "Cache_Only", "1"])
def test_scip_index_mode_rejects_anything_else_naming_the_setting(monkeypatch, value):
    _env(monkeypatch, SCIP_INDEX_MODE=value)

    with pytest.raises(ValueError, match="SCIP_INDEX_MODE"):
        Settings.from_env()
