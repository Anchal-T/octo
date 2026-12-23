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
_NEON_CREDITS_REASON = (
    "Neon AI Gateway credit balance is below the required minimum; add credits"
)
_NEON_BLOCKED_REASON = (
    "Neon AI Gateway request limit has no Retry-After; it will not clear on its own"
)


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

    def terminal_failure(
        self, status: int, body: dict[str, Any], response: httpx.Response
    ) -> tuple[str, str] | None:
        """Return (error_code, reason) for a provider block that no wait clears."""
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


class NeonAdapter(OpenAICompatibleAdapter):
    """Neon AI Gateway account blocks: HTTP 429 with a flat
    `{"error_code": "REQUEST_LIMIT_EXCEEDED", "message": ...}` body. Neon
    documents that a block with `Retry-After` lifts at that time and a block
    without it lasts until someone resolves it (e.g. adds credits)."""

    def quota(
        self, body: dict[str, Any], response: httpx.Response, now: datetime
    ) -> tuple[datetime, str, str] | None:
        message = body.get("message")
        if (
            _neon_limit_block(response.status_code, body)
            and isinstance(message, str)
            and "daily spend limit" in message.lower()
        ):
            retry_after = _retry_after_seconds(response.headers.get("retry-after"), now)
            if retry_after is not None:
                # Neon's daily cap is on spend, which has no scope of its own in
                # the shared ModelOutcome contract; `day_tokens` is the closest
                # daily scope, reused so the contract stays unchanged.
                return now + timedelta(seconds=retry_after), "day_tokens", "header"
        return super().quota(body, response, now)

    def terminal_failure(
        self, status: int, body: dict[str, Any], response: httpx.Response
    ) -> tuple[str, str] | None:
        if not _neon_limit_block(status, body):
            return None
        # Fixed reasons: the provider message carries account details and URLs.
        if body.get("unavailable_reason") == "credits_required":
            return "provider_credits_required", _NEON_CREDITS_REASON
        if not response.headers.get("retry-after"):
            return "provider_limit_blocked", _NEON_BLOCKED_REASON
        return None


_ADAPTERS = {
    "groq": GroqAdapter,
    "neon": NeonAdapter,
    "openai": OpenAICompatibleAdapter,
    "openrouter": OpenAICompatibleAdapter,
}


def adapter_for(name: str) -> OpenAICompatibleAdapter:
    try:
        return _ADAPTERS[name]()
    except KeyError as error:
        raise ValueError(f"unsupported model pool adapter: {name}") from error


def _neon_limit_block(status: int, body: dict[str, Any]) -> bool:
    return status == 429 and body.get("error_code") == "REQUEST_LIMIT_EXCEEDED"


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
