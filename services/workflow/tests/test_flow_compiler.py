import pytest
from agentteam_common.flow_compiler import (
    FlowCompileError,
    compile_flow,
    flow_bundle_digest,
    mutation_breaks_assertions,
    replay_flow,
)

BOOKMARK_FLOW = {
    "id": "add-bookmark",
    "steps": [
        {"action": "goto", "path": "/bookmarks/new"},
        {"action": "fill", "selector": "[name=url]", "value": "https://example.test"},
        {"action": "click", "selector": "button[type=submit]"},
        {"action": "expect_text", "selector": "h1", "text": "Bookmarks"},
    ],
}


def test_protocol_relative_goto_is_rejected():
    with pytest.raises(FlowCompileError, match="path"):
        compile_flow(
            {
                "id": "escape",
                "steps": [
                    {"action": "goto", "path": "//evil.example/login"},
                    {"action": "expect_text", "selector": "h1", "text": "Bookmarks"},
                ],
            }
        )


def test_compile_flow_emits_fixed_script_and_hash():
    compiled = compile_flow(BOOKMARK_FLOW)
    assert compiled["flow_id"] == "add-bookmark"
    assert "page.fill" in compiled["script"]
    assert compiled["script_hash"]
    again = compile_flow(BOOKMARK_FLOW)
    assert again["script_hash"] == compiled["script_hash"]


def test_tautological_assertion_and_flaky_selector_are_rejected():
    with pytest.raises(FlowCompileError, match="tautological"):
        compile_flow(
            {
                "id": "home",
                "steps": [
                    {"action": "goto", "path": "/"},
                    {"action": "expect_status", "status": 200},
                ],
            }
        )
    with pytest.raises(FlowCompileError, match="flaky"):
        compile_flow(
            {
                "id": "flaky",
                "steps": [
                    {"action": "goto", "path": "/"},
                    {"action": "click", "selector": "div*"},
                    {"action": "expect_text", "selector": "h1", "text": "Home"},
                ],
            }
        )


def test_replay_requires_3_of_3_and_zero_model_calls():
    compiled = compile_flow(BOOKMARK_FLOW)
    resets: list[int] = []

    def reset(attempt: int) -> None:
        resets.append(attempt)

    def runner(script: str) -> dict[str, object]:
        assert "add-bookmark" in script
        return {"ok": True}

    result = replay_flow(compiled, runner, reset=reset)
    assert result["passed_3_of_3"] is True
    assert result["model_calls"] == 0
    assert resets == [0, 1, 2]


def test_controlled_mutation_makes_assertion_fail_then_restore_passes():
    compiled = compile_flow(BOOKMARK_FLOW)
    state = {"title": "Bookmarks"}

    def healthy(script: str) -> dict[str, object]:
        state["title"] = "Bookmarks"
        return {"ok": "Bookmarks" in script and state["title"] == "Bookmarks"}

    def mutated(script: str) -> dict[str, object]:
        state["title"] = "Changed"
        return {"ok": state["title"] == "Bookmarks"}

    assert mutation_breaks_assertions(compiled, healthy=healthy, mutated=mutated)
    digest = flow_bundle_digest([compiled])
    assert len(digest) == 64


def test_forbidden_eval_action_is_rejected():
    with pytest.raises(FlowCompileError, match="forbidden"):
        compile_flow(
            {
                "id": "evil",
                "steps": [
                    {"action": "goto", "path": "/"},
                    {"action": "eval", "script": "1+1"},
                    {"action": "expect_text", "selector": "h1", "text": "Home"},
                ],
            }
        )
