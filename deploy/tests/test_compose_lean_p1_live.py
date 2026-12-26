"""compose.lean.p1-live.yaml applies the live-slice settings to the lean `backend`.

compose.p1-live.yaml targets the `workflow` and `github` services, which the lean
overlay moves to the `split` profile, so on its own it changes nothing there. The lean
file repeats those settings on `backend`. These tests read compose.p1-live.yaml and
fail when the two files drift, so a pin changed in one cannot be forgotten in the other.
"""

import yaml

from .render import DEPLOY, needs_compose, render

pytestmark = needs_compose

LEAN = ("compose.yaml", "compose.lean.yaml")
LEAN_LIVE = (*LEAN, "compose.lean.p1-live.yaml")
SPLIT_LIVE = ("compose.yaml", "compose.p1-live.yaml")


def _declared(path):
    """The settings the file itself declares, before Compose merges anything."""
    return yaml.safe_load((DEPLOY / path).read_text(encoding="utf-8"))["services"]


def _live_settings():
    """Every environment value compose.p1-live.yaml sets, from either service."""
    wanted = {}
    for service in _declared("compose.p1-live.yaml").values():
        for key, value in (service.get("environment") or {}).items():
            wanted[key] = "" if value is None else str(value)
    return wanted


def test_the_live_file_declares_settings_this_test_can_see():
    wanted = _live_settings()

    # If someone empties compose.p1-live.yaml the checks below would pass for nothing.
    assert len(wanted) >= 8, wanted
    assert wanted["TRIAGER_MODEL"] == "qwen/qwen3.8-27b"


def test_every_live_setting_reaches_the_lean_backend():
    backend = render(*LEAN_LIVE)["backend"]["environment"]

    for key, value in _live_settings().items():
        assert backend[key] == value, f"{key}: lean backend has {backend.get(key)!r}"


def test_the_live_settings_match_what_the_separate_services_get():
    """Same values as the split stack, which compose.p1-live.yaml was written for."""
    split = render(*SPLIT_LIVE, profiles=("github",))
    lean = render(*LEAN_LIVE)["backend"]["environment"]

    for name in ("workflow", "github"):
        for key in _declared("compose.p1-live.yaml")[name].get("environment") or {}:
            assert lean[key] == split[name]["environment"][key], key


def test_the_lean_backend_does_not_poll_github_in_a_live_slice():
    """compose.p1-live.yaml runs the github service as `api_only`; so must the backend."""
    backend = render(*LEAN_LIVE)["backend"]["environment"]

    assert backend["GITHUB_MODE"] == "api_only"
    assert backend["GITHUB_PROCESS_OWN_ISSUES"] == "false"


def test_without_the_live_file_the_backend_keeps_the_default_models():
    backend = render(*LEAN)["backend"]["environment"]

    assert backend["TRIAGER_MODEL"] != "qwen/qwen3.8-27b"
    assert backend["GITHUB_MODE"] == "poll"


def test_the_live_file_changes_nothing_but_the_backend_environment():
    plain = render(*LEAN)
    live = render(*LEAN_LIVE)

    assert sorted(plain) == sorted(live)
    for name in plain:
        before, after = dict(plain[name]), dict(live[name])
        if name == "backend":
            before.pop("environment"), after.pop("environment")
        assert before == after, f"{name} changed beyond its environment"


def test_the_live_file_only_names_the_backend():
    assert list(_declared("compose.lean.p1-live.yaml")) == ["backend"]
