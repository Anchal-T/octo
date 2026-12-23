"""Chat-completion `message.content` may be an array of typed blocks.

OpenAI-compatible gateways may return `content` as a list of typed blocks
instead of a string (Neon AI Gateway documents this for Gemini, and for Claude
once it reasons). The client joins the `text` blocks and ignores other block
types. All data is example data.
"""

import httpx
import pytest

from services.workflow.tests.test_models_client import (
    MODEL,
    make_client,
    model_request,
)


def provider_returning(message):
    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"message": message}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    return provider


def test_gemini_style_text_block_with_thought_signature_completes(tmp_path):
    message = {
        "content": [
            {
                "type": "text",
                "text": "Example triage",
                "thoughtSignature": "example-signature",
            }
        ]
    }
    client, _ = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "completed"
    assert result.text == "Example triage"


def test_reasoning_block_is_ignored_and_only_text_is_kept(tmp_path):
    message = {
        "content": [
            {"type": "reasoning", "summary": [{"text": "Example reasoning"}]},
            {"type": "text", "text": "Example triage"},
        ]
    }
    client, _ = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "completed"
    assert result.text == "Example triage"


def test_reasoning_only_blocks_without_tool_calls_are_invalid(tmp_path):
    message = {
        "content": [{"type": "reasoning", "summary": [{"text": "Example reasoning"}]}]
    }
    client, _ = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "failed"
    assert result.error_code == "invalid_provider_response"


def test_untyped_block_is_ignored_like_other_non_text_blocks(tmp_path):
    message = {
        "content": [
            {"summary": "Example untyped block"},
            {"type": "text", "text": "Example triage"},
        ]
    }
    client, _ = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "completed"
    assert result.text == "Example triage"


def test_non_dict_content_block_is_invalid(tmp_path):
    message = {"content": [{"type": "text", "text": "Example triage"}, "stray"]}
    client, _ = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "failed"
    assert result.error_code == "invalid_provider_response"


@pytest.mark.parametrize(
    "bad_text",
    [None, 7, ["Example triage"], {"value": "Example triage"}],
    ids=["null", "number", "list", "object"],
)
def test_text_block_with_non_string_text_is_invalid(tmp_path, bad_text):
    # A valid text block alongside must not hide the malformed one.
    message = {
        "content": [
            {"type": "text", "text": "Example triage"},
            {"type": "text", "text": bad_text},
        ]
    }
    client, _ = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "failed"
    assert result.error_code == "invalid_provider_response"


def test_text_block_without_text_is_invalid(tmp_path):
    message = {
        "content": [
            {"type": "text", "text": "Example triage"},
            {"type": "text"},
        ]
    }
    client, _ = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "failed"
    assert result.error_code == "invalid_provider_response"


def test_tool_call_only_response_with_non_text_blocks_completes(tmp_path):
    tool_call = {
        "id": "call-1",
        "type": "function",
        "function": {"name": "bash", "arguments": '{"command": "ls"}'},
    }
    message = {
        "content": [{"type": "reasoning", "summary": []}],
        "tool_calls": [tool_call],
    }
    client, _ = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "completed"
    assert result.tool_calls == [tool_call]
    assert not result.text
