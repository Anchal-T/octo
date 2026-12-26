"""compose.lean.yaml repeats the memory, workflow and github settings in one service.

These tests fail when the copy drifts from compose.yaml. They parse the files with
`docker compose config`, which needs the Compose CLI but not a running daemon.
"""

from pathlib import Path

import pytest

from .render import needs_compose, render

pytestmark = needs_compose


@pytest.fixture(scope="module")
def split():
    return render("compose.yaml", profiles=("github", "gateway"))


@pytest.fixture(scope="module")
def lean():
    return render("compose.yaml", "compose.lean.yaml")


def merged_environment(split, names):
    merged = {}
    for name in names:
        for key, value in split[name].get("environment", {}).items():
            merged.setdefault(key, []).append((name, value))
    return merged


def test_only_infrastructure_and_the_backend_start_by_default(lean):
    assert sorted(lean) == ["backend", "restate", "restate-deploy", "xtdb"]


def test_every_setting_of_the_separate_services_reaches_the_backend(split, lean):
    wanted = merged_environment(split, ["memory", "workflow", "github", "gateway"])
    backend = lean["backend"]["environment"]

    missing = sorted(set(wanted) - set(backend))
    assert not missing, f"compose.lean.yaml backend is missing: {missing}"


# Values the lean stack sets on purpose, each with its reason in compose.lean.yaml.
LEAN_VALUES = {
    "SANDBOX_MEMORY": "256m",
    "SCIP_NODE_MAX_OLD_SPACE_MB": "384",
    "SCIP_NODE_SEMI_SPACE_MB": "1",
    "SCIP_INDEX_MODE": "cache_only",
}


def test_shared_settings_have_the_same_value_in_every_service_that_sets_them(
    split, lean
):
    backend = lean["backend"]["environment"]
    for key, owners in merged_environment(
        split, ["memory", "workflow", "github", "gateway"]
    ).items():
        values = {value for _, value in owners}
        assert len(values) == 1, f"{key} differs between services: {owners}"
        expected = LEAN_VALUES.get(key, next(iter(values)))
        assert backend[key] == expected, key


def test_the_split_services_keep_todays_limits(split):
    assert split["workflow"]["environment"]["SANDBOX_MEMORY"] == "1g"
    assert split["memory"]["environment"]["SCIP_NODE_MAX_OLD_SPACE_MB"] == ""
    assert split["memory"]["environment"]["SCIP_NODE_SEMI_SPACE_MB"] == ""


def test_every_volume_of_the_separate_services_is_mounted_in_the_backend(split, lean):
    def mounts(service):
        return {(v["source"], v["target"]) for v in service.get("volumes", [])}

    wanted = set()
    for name in ("memory", "workflow", "github"):
        wanted |= mounts(split[name])
    got = mounts(lean["backend"])

    assert wanted - got == set(), f"backend lacks mounts: {sorted(wanted - got)}"


def test_the_backend_answers_to_the_names_every_service_url_uses(lean):
    aliases = set(lean["backend"]["networks"]["default"]["aliases"])

    assert {"memory", "workflow", "github"} <= aliases


def test_restate_registers_the_workflow_url_and_waits_for_the_backend(lean):
    deploy = lean["restate-deploy"]

    assert "http://workflow:8002/restate/v1" in deploy["command"]
    assert deploy["depends_on"]["backend"]["condition"] == "service_healthy"
    assert "workflow" not in deploy["depends_on"]


def test_every_url_setting_points_at_a_name_the_backend_answers_to(lean):
    backend = lean["backend"]["environment"]
    aliases = set(lean["backend"]["networks"]["default"]["aliases"])
    for key in ("MEMORY_URL", "WORKFLOW_URL", "GITHUB_URL"):
        host = backend[key].split("//")[1].split(":")[0]
        assert host in aliases, f"{key}={backend[key]}"


def test_backend_ports_are_published_on_loopback_only(lean):
    ports = lean["backend"]["ports"]

    assert {p["target"] for p in ports} == {8001, 8002, 8003, 8004}
    assert all(p["host_ip"] == "127.0.0.1" for p in ports)


def test_the_backend_gets_pool_keys_only_through_env_file():
    """An `environment` entry would override a MODEL_POOLS_ENV_FILE key, even when empty."""
    raw = render("compose.yaml", "compose.lean.yaml", raw=True)["backend"]

    environment = raw.get("environment", {})
    assert "NEON_AI_GATEWAY_TOKEN" not in environment
    assert "OPENROUTER_API_KEY" not in environment
    assert Path(raw["env_file"][0]["path"]).name == "model-pool-key-names.env"
    assert len(raw["env_file"]) == 2


def test_the_split_profile_brings_back_the_separate_services():
    services = render("compose.yaml", "compose.lean.yaml", profiles=("split",))

    assert {"memory", "workflow", "github", "gateway", "backend"} <= set(services)


def test_the_lean_overlay_keeps_the_tuned_xtdb_and_restate_settings(lean):
    xtdb, restate = lean["xtdb"], lean["restate"]

    assert xtdb["command"] == ["-f", "/config/xtdb.yaml"]
    assert "-Xmx96m" in xtdb["environment"]["JDK_JAVA_OPTIONS"]
    assert restate["environment"]["RESTATE_CONFIG"] == "/config/restate.toml"
    assert restate["environment"]["MALLOC_CONF"].startswith("narenas:1")
    assert any(v["target"] == "/config/restate.toml" for v in restate["volumes"])


def test_the_lean_backend_never_starts_node_it_reads_a_pre_built_cache(lean):
    assert lean["backend"]["environment"]["SCIP_INDEX_MODE"] == "cache_only"


def test_the_separate_services_still_index_on_demand(split):
    assert split["memory"]["environment"]["SCIP_INDEX_MODE"] == ""


def test_the_indexer_is_a_one_shot_that_only_exists_under_its_profile(lean):
    assert "indexer" not in lean, "must not start with a plain `up`"
    with_profile = render("compose.yaml", "compose.lean.yaml", profiles=("index",))

    indexer = with_profile["indexer"]
    assert indexer["image"] == with_profile["backend"]["image"], (
        "same image as the backend"
    )
    assert "restart" not in indexer or indexer["restart"] in ("no", None)
    assert "depends_on" not in indexer, "it needs neither XTDB nor Restate"
    assert indexer["environment"]["SCIP_INDEX_MODE"] == "on_demand"


def test_the_indexer_shares_the_cache_and_the_clone_with_the_backend():
    services = render("compose.yaml", "compose.lean.yaml", profiles=("index",))

    def mounts(name):
        return {
            (v["source"].split("/")[-1], v["target"]) for v in services[name]["volumes"]
        }

    shared = {
        ("scip-cache", "/scip-cache"),
        ("memory-repo", "/var/lib/memory"),
    }
    assert shared <= mounts("indexer")
    assert shared <= mounts("backend")


def test_the_indexer_gets_the_same_node_limits_as_the_backend():
    services = render("compose.yaml", "compose.lean.yaml", profiles=("index",))

    for key in (
        "SCIP_NODE_MAX_OLD_SPACE_MB",
        "SCIP_NODE_SEMI_SPACE_MB",
        "SCIP_PROJECT_NAME",
        "SCIP_CACHE_DIR",
        "SCIP_REPO_PATH",
    ):
        assert (
            services["indexer"]["environment"][key]
            == services["backend"]["environment"][key]
        ), key


def test_the_indexer_has_a_memory_ceiling_that_holds_node_plus_python():
    indexer = render("compose.yaml", "compose.lean.yaml", profiles=("index",))[
        "indexer"
    ]

    assert 400 * 1024 * 1024 <= int(indexer["mem_limit"]) <= 768 * 1024 * 1024


def test_the_indexer_entrypoint_prepares_the_clone_then_runs_prewarm():
    indexer = render("compose.yaml", "compose.lean.yaml", profiles=("index",))[
        "indexer"
    ]

    script = " ".join(indexer["entrypoint"])
    assert "git clone --shared --no-checkout" in script
    assert "services.memory.app.prewarm" in script
    # Compose keeps its `$$` escape in the rendered model; the container sees `"$@"`.
    assert '"$$@"' in script, (
        "arguments given to `compose run indexer` must reach prewarm"
    )


def test_the_indexer_can_be_pointed_at_published_indexes():
    """SCIP_INDEX_SOURCE_URL reaches the one-shot indexer, empty unless the user sets it."""
    indexer = render("compose.yaml", "compose.lean.yaml", profiles=("index",))[
        "indexer"
    ]
    assert indexer["environment"]["SCIP_INDEX_SOURCE_URL"] == ""

    with_url = render(
        "compose.yaml",
        "compose.lean.yaml",
        profiles=("index",),
        env={"SCIP_INDEX_SOURCE_URL": "https://example.com/indexes"},
    )["indexer"]
    assert (
        with_url["environment"]["SCIP_INDEX_SOURCE_URL"]
        == "https://example.com/indexes"
    )


def test_the_running_backend_never_downloads_indexes(lean):
    """Fetching is the indexer's job. The backend only reads the cache."""
    assert "SCIP_INDEX_SOURCE_URL" not in lean["backend"]["environment"]
