"""Chat-completion `message.content` may be an array of typed blocks.

Neon AI Gateway documents that some models (e.g. Gemini, and Claude once it
reasons) return `content` as a list of blocks instead of a string. The client
joins the `text` blocks and ignores other block types. All data is example data.
"""

from dataclasses import replace
from datetime import UTC, datetime

import httpx
from agentteam_common import Settings
from agentteam_contracts import ModelCallRequest, Sampling

from services.workflow.app.models.client import ModelClient
from services.workflow.app.models.ledger import Ledger
from services.workflow.app.models.store import Store

MODEL = "openai/gpt-oss-20b"
FIXED_NOW = datetime(2026, 10, 30, 12, tzinfo=UTC)


def model_request(run_id="run-1", content="Example issue"):
    return ModelCallRequest(
        run_id=run_id,
        step="triage",
        role="triager",
        messages=[{"role": "user", "content": content}],
        sampling=Sampling(),
        taint=2,
        source="github_issue",
    )


def make_client(tmp_path, provider):
    settings = replace(
        Settings.from_env(),
        models_sqlite_path=str(tmp_path / "models.sqlite"),
    )
    store = Store(settings)
    return ModelClient(
        settings=settings,
        ledger=Ledger(settings, store),
        store=store,
        http=httpx.Client(transport=httpx.MockTransport(provider)),
        now=lambda: FIXED_NOW,
        monotonic=lambda: 0,
        sleep=lambda _: None,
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
    client = make_client(tmp_path, provider_returning(message))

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
    client = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "completed"
    assert result.text == "Example triage"


def test_reasoning_only_blocks_without_tool_calls_are_invalid(tmp_path):
    message = {
        "content": [{"type": "reasoning", "summary": [{"text": "Example reasoning"}]}]
    }
    client = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "failed"
    assert result.error_code == "invalid_provider_response"


def test_non_dict_content_block_is_invalid(tmp_path):
    message = {"content": [{"type": "text", "text": "Example triage"}, "stray"]}
    client = make_client(tmp_path, provider_returning(message))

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
    client = make_client(tmp_path, provider_returning(message))

    result = client.call(model_request())

    assert result.outcome == "completed"
    assert result.tool_calls == [tool_call]
    assert not result.text
