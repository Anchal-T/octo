"""Compile restricted user-flow descriptions into fixed Playwright scripts.

D4/D6/D7 recommendations, not owner decisions: octo-owned scripts with
content-addressed hashes; synthetic local identities; bounded proposal counts.
Replay of an approved script uses zero model calls.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

_ALLOWED_ACTIONS = frozenset(
    {"goto", "click", "fill", "expect_text", "expect_url", "expect_status"}
)
_SELECTOR = re.compile(r"^[A-Za-z0-9_ #.\[\]=\-:'\"*]{1,120}$")
_PATH = re.compile(r"^/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]{0,200}$")


class FlowCompileError(ValueError):
    pass


def compile_flow(flow: dict[str, Any]) -> dict[str, object]:
    flow_id = _require_id(flow.get("id"), "flow id")
    steps = flow.get("steps")
    if not isinstance(steps, list) or not steps:
        raise FlowCompileError("flow needs at least one step")
    compiled_steps = [_compile_step(step, index) for index, step in enumerate(steps)]
    assertions = [
        step for step in compiled_steps if str(step["action"]).startswith("expect_")
    ]
    if not assertions:
        raise FlowCompileError("flow needs a domain assertion")
    if all(_is_tautology(step) for step in assertions):
        raise FlowCompileError("tautological assertion is not allowed")
    if any(step.get("flaky_selector") for step in compiled_steps):
        raise FlowCompileError("flaky selector is not allowed")
    script = _render_script(flow_id, compiled_steps)
    digest = hashlib.sha256(script.encode()).hexdigest()
    return {
        "schema_version": 1,
        "flow_id": flow_id,
        "script": script,
        "script_hash": digest,
        "assertions": assertions,
        "steps": compiled_steps,
    }


def replay_flow(
    compiled: dict[str, object],
    runner,
    *,
    reset,
) -> dict[str, object]:
    """Replay a fixed script. ``runner`` must not perform model calls."""
    outcomes = []
    for attempt in range(3):
        reset(attempt)
        outcomes.append(runner(compiled["script"]))
    passed = all(item.get("ok") for item in outcomes)
    return {
        "script_hash": compiled["script_hash"],
        "attempts": outcomes,
        "passed_3_of_3": passed,
        "model_calls": 0,
    }


def mutation_breaks_assertions(
    compiled: dict[str, object],
    *,
    healthy,
    mutated,
) -> bool:
    before = healthy(compiled["script"])
    after = mutated(compiled["script"])
    restored = healthy(compiled["script"])
    return bool(before.get("ok") and not after.get("ok") and restored.get("ok"))


def _compile_step(step: object, index: int) -> dict[str, object]:
    if not isinstance(step, dict):
        raise FlowCompileError(f"step {index} is invalid")
    action = step.get("action")
    if action not in _ALLOWED_ACTIONS:
        raise FlowCompileError(f"step {index} uses a forbidden action")
    compiled: dict[str, object] = {"action": action, "index": index}
    if action == "goto":
        path = step.get("path")
        if (
            not isinstance(path, str)
            or _PATH.fullmatch(path) is None
            or path.startswith("//")
        ):
            raise FlowCompileError(f"step {index} path is invalid")
        compiled["path"] = path
    elif action in {"click", "fill", "expect_text"}:
        selector = step.get("selector")
        if not isinstance(selector, str) or _SELECTOR.fullmatch(selector) is None:
            raise FlowCompileError(f"step {index} selector is invalid")
        compiled["selector"] = selector
        if "nth=" in selector or "*" in selector:
            compiled["flaky_selector"] = True
        if action == "fill":
            value = step.get("value")
            if not isinstance(value, str) or len(value) > 200:
                raise FlowCompileError(f"step {index} value is invalid")
            compiled["value"] = value
        if action == "expect_text":
            text = step.get("text")
            if not isinstance(text, str) or not text:
                raise FlowCompileError(f"step {index} text is invalid")
            compiled["text"] = text
    elif action == "expect_url":
        path = step.get("path")
        if (
            not isinstance(path, str)
            or _PATH.fullmatch(path) is None
            or path.startswith("//")
        ):
            raise FlowCompileError(f"step {index} path is invalid")
        compiled["path"] = path
    elif action == "expect_status":
        status = step.get("status")
        if not isinstance(status, int) or not 100 <= status <= 599:
            raise FlowCompileError(f"step {index} status is invalid")
        compiled["status"] = status
    return compiled


def _is_tautology(step: dict[str, object]) -> bool:
    if step["action"] == "expect_status" and step.get("status") in {200, 0}:
        return step.get("status") == 200 and step.get("path") in {None, "/"}
    return bool(step["action"] == "expect_text" and step.get("text") in {"", " "})


def _render_script(flow_id: str, steps: list[dict[str, object]]) -> str:
    lines = [
        "from playwright.sync_api import sync_playwright",
        "",
        "def run(base_url: str) -> None:",
        "    with sync_playwright() as playwright:",
        "        browser = playwright.chromium.launch()",
        "        page = browser.new_page()",
        f"        # flow_id={flow_id}",
    ]
    for step in steps:
        action = step["action"]
        if action == "goto":
            lines.append(f"        page.goto(base_url + {step['path']!r})")
        elif action == "click":
            lines.append(f"        page.click({step['selector']!r})")
        elif action == "fill":
            lines.append(
                f"        page.fill({step['selector']!r}, {step['value']!r})"
            )
        elif action == "expect_text":
            lines.append(
                "        assert "
                f"{step['text']!r} in page.inner_text({step['selector']!r})"
            )
        elif action == "expect_url":
            lines.append(
                f"        assert page.url.endswith({step['path']!r})"
            )
        elif action == "expect_status":
            lines.append(
                "        assert "
                f"page.request.get(page.url).status == {step['status']}"
            )
    lines.extend(["        browser.close()", ""])
    return "\n".join(lines)


def _require_id(value: object, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", value) is None:
        raise FlowCompileError(f"{label} is invalid")
    return value


def flow_bundle_digest(compiled_flows: list[dict[str, object]]) -> str:
    payload = [
        {"flow_id": item["flow_id"], "script_hash": item["script_hash"]}
        for item in compiled_flows
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()
