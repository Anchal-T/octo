import math
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Literal, NamedTuple

import httpx

_QUOTA_SCOPES = {
    "minute_requests",
    "minute_tokens",
    "day_requests",
    "day_tokens",
    "day_spend",
    "week_requests",
}


class TerminalFailure(NamedTuple):
    """A provider stop that no wait clears: fail now instead of throttling."""

    error_code: str
    reason: str


# Fixed reasons: provider messages carry account details and console URLs, so
# none of their text is echoed.
_NEON_CREDITS = TerminalFailure(
    "provider_credits_required",
    "Neon AI Gateway credit balance is below the required minimum; add credits",
)
_NEON_PLAN = TerminalFailure(
    "provider_plan_required",
    "Neon AI Gateway is not enabled for this account; add a payment card and "
    "buy credits",
)
_NEON_LIMIT_BLOCKED = TerminalFailure(
    "provider_limit_blocked",
    "Neon AI Gateway request limit has no usable Retry-After; it will not clear "
    "on its own",
)
_NO_RETRY = TerminalFailure(
    "provider_no_retry",
    "provider asked not to retry this request (X-Should-Retry: false); for an "
    "upstream timeout reduce max_tokens or input size",
)
# Neon's per-minute limits say "retry once the current minute resets".
_NEON_MINUTE_RESET_S = 60.0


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
        self, body: dict[str, Any], response: httpx.Response
    ) -> TerminalFailure | None:
        """Return the stop for a provider block that no wait clears."""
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


class _NeonVerdict(NamedTuple):
    kind: Literal["terminal", "minute_limit", "day_spend"]
    terminal: TerminalFailure | None = None
    # The parsed `Retry-After` header: seconds, or an aware HTTP date.
    retry_after: float | datetime | None = None


class NeonAdapter(OpenAICompatibleAdapter):
    """Neon AI Gateway account blocks and no-retry upstream errors.

    Every hook reads one classification (`_classify`), so the client may call
    them in any order. Source: https://neon.com/docs/ai-gateway/troubleshooting
    and https://neon.com/docs/ai-gateway/chat-completions#error-handling.
    """

    def quota(
        self, body: dict[str, Any], response: httpx.Response, now: datetime
    ) -> tuple[datetime, str, str] | None:
        verdict = self._classify(body, response)
        if verdict is None:
            return super().quota(body, response, now)
        if verdict.kind == "day_spend" and verdict.retry_after is not None:
            seconds = _seconds_until(verdict.retry_after, now)
            return now + timedelta(seconds=seconds), "day_spend", "header"
        return None

    def retry_after(
        self, body: dict[str, Any], response: httpx.Response, now: datetime
    ) -> tuple[str | None, float | None]:
        verdict = self._classify(body, response)
        if verdict is None or verdict.kind != "minute_limit":
            return super().retry_after(body, response, now)
        raw = response.headers.get("retry-after")
        if verdict.retry_after is None:
            return raw, _NEON_MINUTE_RESET_S
        return raw, _seconds_until(verdict.retry_after, now)

    def terminal_failure(
        self, body: dict[str, Any], response: httpx.Response
    ) -> TerminalFailure | None:
        verdict = self._classify(body, response)
        return verdict.terminal if verdict is not None else None

    @staticmethod
    def _classify(
        body: dict[str, Any], response: httpx.Response
    ) -> _NeonVerdict | None:
        """Neon's handling of one response; `None` keeps the parent behavior
        (e.g. an upstream 429 with `Retry-After`, or a transient 503)."""
        status = response.status_code
        unavailable = _unavailable_reason(body)
        if status in (403, 429) and unavailable == "credits_required":
            return _NeonVerdict("terminal", _NEON_CREDITS)
        if status == 403 and unavailable == "paid_plan_required":
            return _NeonVerdict("terminal", _NEON_PLAN)
        if status == 429 and body.get("error_code") == "REQUEST_LIMIT_EXCEEDED":
            message = body.get("message")
            message = message.lower() if isinstance(message, str) else ""
            retry_after = _parse_retry_after(response.headers.get("retry-after"))
            if "per minute" in message:
                return _NeonVerdict("minute_limit", retry_after=retry_after)
            # Neon: a block without `Retry-After` lasts until someone resolves it.
            if retry_after is None:
                return _NeonVerdict("terminal", _NEON_LIMIT_BLOCKED)
            if "daily spend limit" in message:
                return _NeonVerdict("day_spend", retry_after=retry_after)
            return None
        # Neon sends this on upstream timeouts: each retry re-runs the whole
        # slow generation.
        should_retry = response.headers.get("x-should-retry", "")
        if (status == 408 or status >= 500) and should_retry.strip().lower() == "false":
            return _NeonVerdict("terminal", _NO_RETRY)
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


def _unavailable_reason(body: dict[str, Any]) -> Any:
    # Quota blocks use a flat body; gateway-generated errors use the OpenAI
    # `{"error": {...}}` envelope.
    reason = body.get("unavailable_reason")
    error = body.get("error")
    if reason is None and isinstance(error, dict):
        reason = error.get("unavailable_reason")
    return reason


def _retry_after_seconds(value: str | None, now: datetime) -> float | None:
    parsed = _parse_retry_after(value)
    return None if parsed is None else _seconds_until(parsed, now)


def _parse_retry_after(value: str | None) -> float | datetime | None:
    """A `Retry-After` value as seconds or an aware HTTP date; None if unusable."""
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
    return retry_at


def _seconds_until(retry_after: float | datetime, now: datetime) -> float:
    if isinstance(retry_after, datetime):
        return max(0.0, (retry_after - now).total_seconds())
    return retry_after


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
