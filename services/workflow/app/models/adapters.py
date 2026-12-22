import math
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

_QUOTA_SCOPES = {
    "minute_requests",
    "minute_tokens",
    "day_requests",
    "day_tokens",
    "week_requests",
}


class OpenAICompatibleAdapter:
    def quota(
        self, body: dict[str, Any], response: httpx.Response, now: datetime
    ) -> tuple[datetime, str, str] | None:
        error = body.get("error")
        code = error.get("code") if isinstance(error, dict) else error
        scope = body.get("scope")
        if code != "quota_exhausted" or scope not in _QUOTA_SCOPES:
            return None
        retry_at = _parse_datetime(body.get("retry_at"))
        if retry_at is not None:
            return retry_at, scope, "body"
        retry_after = _retry_after_seconds(response.headers.get("retry-after"), now)
        if retry_after is not None:
            return now + timedelta(seconds=retry_after), scope, "header"
        return None

    def retry_after(
        self, body: dict[str, Any], response: httpx.Response, now: datetime
    ) -> tuple[str | None, float | None]:
        raw = response.headers.get("retry-after")
        seconds = _retry_after_seconds(raw, now)
        if seconds is None:
            seconds = _body_retry_after(body, now)
        return raw, seconds

    def tool_call_failure(self, body: dict[str, Any], has_tools: bool) -> str | None:
        return None


class GroqAdapter(OpenAICompatibleAdapter):
    def tool_call_failure(self, body: dict[str, Any], has_tools: bool) -> str | None:
        error = body.get("error")
        if not has_tools or not isinstance(error, dict):
            return None
        message = error.get("message", "")
        if (
            error.get("code") == "tool_use_failed"
            and isinstance(message, str)
            and "tool call validation failed" in message.lower()
        ):
            return message
        return None


_ADAPTERS = {
    "groq": GroqAdapter,
    "openai": OpenAICompatibleAdapter,
    "openrouter": OpenAICompatibleAdapter,
}


def adapter_for(name: str) -> OpenAICompatibleAdapter:
    try:
        return _ADAPTERS[name]()
    except KeyError as error:
        raise ValueError(f"unsupported model pool adapter: {name}") from error


def _retry_after_seconds(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    seconds = _finite_seconds(value)
    if seconds is not None:
        return seconds
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None or retry_at.utcoffset() is None:
        return None
    return max(0.0, (retry_at - now).total_seconds())


def _body_retry_after(body: dict[str, Any], now: datetime) -> float | None:
    value = body.get("retry_in")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _finite_seconds(value)
    retry_at = _parse_datetime(body.get("retry_at"))
    if retry_at is not None:
        return max(0.0, (retry_at - now).total_seconds())
    return None


def _finite_seconds(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)
