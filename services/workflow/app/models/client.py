import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

import httpx
from agentteam_common import Settings, stable_id
from agentteam_contracts import ModelCallRequest, ModelOutcome
from pydantic import ValidationError

from .adapters import adapter_for
from .budget import prompt_tokens_for_bytes, supports_strict_prompt
from .ledger import Ledger, Reservation
from .pools import Pin, Pool
from .store import Store

logger = logging.getLogger(__name__)

_PROVIDER_ERROR_BODY_MAX_BYTES = 2048
# Daily-budget reservations used to reserve the whole per-role `max_tokens`
# for every call. Observed generations are 40-175 tokens (max 175 in the P1
# slice), so reserving 1,024-1,500 output tokens per call inflated the ledger
# by ~3x and made the run pause with most of the daily budget unused. This is
# only a local budgeting estimate: the provider still enforces its own quota
# and the real request keeps its full `sampling["max_tokens"]`.
OUTPUT_RESERVE_TOKENS = 256
_PROVIDER_SECRET_FIELD_RE = re.compile(
    r"(?i)([\"']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|password|secret|authorization)[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)"
)
_PROVIDER_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]+")


def retry_fits(
    *, remaining_s: float, retry_after_s: float, expected_generation_s: float
) -> bool:
    return retry_after_s + expected_generation_s <= remaining_s


class ModelClient:
    def __init__(
        self,
        settings: Settings,
        ledger: Ledger,
        store: Store,
        http: httpx.Client,
        now: Callable[[], datetime],
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.authority = settings.validate_model_config()
        self.settings = settings
        self.ledger = ledger
        self.store = store
        self.http = http
        self.now = now
        self.monotonic = monotonic
        self.sleep = sleep

    def call(
        self, request: ModelCallRequest, *, retry_refused: bool = False
    ) -> ModelOutcome:
        pin = self.authority.pin_for(request.role, model=request.model)
        pool = self.authority.pool_for(pin)
        with ExitStack() as stack:
            slot: bool | OSError
            try:
                slot = stack.enter_context(self.store.try_provider_slot(pool.pool))
            except OSError as error:
                slot = error
            return self._call(request, slot, retry_refused=retry_refused)

    def _call(
        self, request: ModelCallRequest, slot: bool | OSError, *, retry_refused: bool
    ) -> ModelOutcome:
        pin = self.authority.pin_for(request.role, model=request.model)
        pool = self.authority.pool_for(pin)
        adapter = adapter_for(pool.adapter)
        strict = self.settings.models_budget_mode == "strict"
        sampling_json, sampling, payload_sha256, prompt_tokens = _payload_identity(
            request, pin, strict=strict, pool=pool
        )
        request_id = stable_id(
            "mc",
            f"{request.run_id}|{request.step}|{request.role}|{pin.model}|{payload_sha256}",
        )
        overall_started = self._now()
        call_started_mono = self.monotonic()
        if pin.pool != "groq" and not self.authority.key_for(pool):
            return self._uncalled_outcome(
                request,
                request_id,
                pin,
                "failed",
                "provider_key_missing",
                f"no API key is configured for model pool {pin.pool!r}",
                overall_started,
            )
        output_reserve = (
            sampling["max_tokens"]
            if strict
            else min(pin.max_tokens, OUTPUT_RESERVE_TOKENS)
        )
        tokens_est = prompt_tokens + output_reserve

        if (
            request.sampling.max_tokens is not None
            and request.sampling.max_tokens > pin.max_tokens
        ):
            return self._uncalled_outcome(
                request,
                request_id,
                pin,
                "failed",
                "max_tokens_exceeded",
                "requested max_tokens exceeds the configured role limit",
                overall_started,
            )
        if request.source == "user_feedback" and request.taint >= 2:
            return self._uncalled_outcome(
                request,
                request_id,
                pin,
                "failed",
                "taint_refused",
                "provider is not allowed to receive this taint level",
                overall_started,
            )
        if strict and not supports_strict_prompt(
            request.messages, tools=request.tools, tool_choice=request.tool_choice
        ):
            return self._uncalled_outcome(
                request,
                request_id,
                pin,
                "failed",
                "unsupported_strict_prompt",
                "strict token admission requires text-only system, user and assistant messages",
                overall_started,
            )
        if prompt_tokens > pin.prompt_token_cap or (
            pool.tpm is not None and tokens_est > pool.tpm
        ):
            return self._uncalled_outcome(
                request,
                request_id,
                pin,
                "failed",
                "prompt_too_long",
                "estimated prompt exceeds the configured token cap",
                overall_started,
            )

        if isinstance(slot, OSError):
            return self._ledger_error(request, request_id, pin, slot, overall_started)
        if not slot:
            try:
                with self.store.connection() as connection:
                    completion = self.store.recorded_outcome(
                        connection, request_id, retry_refused=retry_refused
                    )
            except (sqlite3.Error, OSError, ValidationError) as error:
                return self._ledger_error(
                    request, request_id, pin, error, overall_started
                )
            if completion is not None:
                return self._cached(completion, 0, role=request.role, provider=pin.pool)
            return self._in_flight(
                request,
                request_id,
                pin,
                Reservation(status="pool_busy", retry_in=self.ledger.pool_timeout_s),
                overall_started,
            )

        retry_count = 0
        in_call_retries = 0
        while True:
            started = self._now()
            try:
                reservation = self.ledger.reserve(
                    request_id=request_id,
                    request=request,
                    pin=pin,
                    pool=pool,
                    payload_sha256=payload_sha256,
                    sampling_json=sampling_json,
                    tokens_est=tokens_est,
                    now=started,
                    retry_refused=retry_refused,
                )
            except (sqlite3.Error, OSError, ValidationError) as error:
                return self._ledger_error(
                    request, request_id, pin, error, overall_started
                )

            if reservation.status == "cached":
                return self._cached(
                    reservation.completion,
                    reservation.retry_ordinal,
                    role=request.role,
                    provider=pin.pool,
                )
            if reservation.status in ("in_flight", "pool_busy"):
                return self._in_flight(request, request_id, pin, reservation, started)
            if reservation.status == "quota_exhausted":
                return self._quota_exhausted(
                    request,
                    request_id,
                    pin,
                    reservation,
                    started,
                )

            ordinal = reservation.retry_ordinal
            retry_count = max(retry_count, ordinal - 1)
            if reservation.status == "outcome_unknown":
                outcome = self._result(
                    "failed",
                    request,
                    request_id,
                    pin,
                    retry_count=retry_count,
                    error_code="provider_outcome_unknown",
                    reason="previous provider call may have been sent",
                )
                self._record_without_attempt(
                    outcome,
                    role=request.role,
                    decision="outcome_unknown",
                    retry_ordinal=ordinal,
                )
                return outcome

            try:
                claimed = self.store.mark_sent(
                    request_id=request_id, retry_ordinal=ordinal
                )
            except (sqlite3.Error, OSError) as error:
                return self._ledger_error(
                    request, request_id, pin, error, overall_started, ordinal
                )
            if not claimed:
                continue

            try:
                response = self._send(request, pin, sampling, pool, call_started_mono)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                return self._throttled_reserved(
                    request,
                    request_id,
                    pin,
                    retry_count,
                    ordinal,
                    overall_started,
                    started,
                    retry_in=5.0,
                    error_code="provider_unavailable",
                )
            except httpx.TransportError:
                return self._fail_reserved(
                    request,
                    request_id,
                    pin,
                    retry_count,
                    ordinal,
                    overall_started,
                    started,
                    error_code="provider_outcome_unknown",
                    reason="provider connection failed after send may have started",
                )
            except httpx.HTTPError:
                return self._fail_reserved(
                    request,
                    request_id,
                    pin,
                    retry_count,
                    ordinal,
                    overall_started,
                    started,
                    error_code="provider_unavailable",
                    reason="provider request failed",
                )
            except Exception:  # noqa: BLE001 — settle any failure after reservation.
                return self._fail_reserved(
                    request,
                    request_id,
                    pin,
                    retry_count,
                    ordinal,
                    overall_started,
                    started,
                    error_code="provider_processing_error",
                    reason="provider request could not be processed",
                )

            try:
                status = response.status_code
                finished = self._now()
                body = _json_object(response)
                quota = adapter.quota(body, response, finished)
                terminal = adapter.terminal_failure(status, body, response)
            except Exception:  # noqa: BLE001 — settle any failure after reservation.
                return self._fail_reserved(
                    request,
                    request_id,
                    pin,
                    retry_count,
                    ordinal,
                    overall_started,
                    started,
                    error_code="provider_processing_error",
                    reason="provider response could not be processed",
                )
            if quota is not None:
                outcome = self._result(
                    "quota_exhausted",
                    request,
                    request_id,
                    pin,
                    retry_count=retry_count,
                    started=overall_started,
                    finished=finished,
                    retry_at=quota[0],
                    scope=quota[1],
                    http_status=status,
                    error_code="quota_exhausted",
                )
                self._finish(
                    outcome,
                    ordinal,
                    "throttled",
                    role=request.role,
                    decision="quota_exhausted",
                    started=started,
                    finished=finished,
                    retry_at=quota[0],
                    retry_at_source=quota[2],
                    scope=quota[1],
                )
                return outcome

            if terminal is not None:
                # A provider-side account block (e.g. no credits) that no wait
                # clears: fail now instead of throttling. The attempt is settled
                # as `throttled`, like a quota stop, so it is counted against the
                # pool but never replayed as this request's stored result; once
                # the account is fixed, the next call reaches the provider again.
                outcome = self._result(
                    "failed",
                    request,
                    request_id,
                    pin,
                    retry_count=retry_count,
                    started=overall_started,
                    finished=finished,
                    http_status=status,
                    error_code=terminal[0],
                    reason=terminal[1],
                )
                self._finish(
                    outcome,
                    ordinal,
                    "throttled",
                    role=request.role,
                    decision="failed",
                    started=started,
                    finished=finished,
                    http_status=status,
                    error_code=outcome.error_code,
                )
                return outcome

            if status in (429, 503):
                retry_after_raw, retry_after = adapter.retry_after(
                    body, response, finished
                )
                if retry_after is None:
                    retry_after = 5.0
                elapsed = max(0.0, self.monotonic() - call_started_mono)
                remaining = max(0.0, pin.timeout_s - elapsed)
                can_retry = in_call_retries == 0 and retry_fits(
                    remaining_s=remaining,
                    retry_after_s=retry_after,
                    expected_generation_s=pin.expected_generation_s,
                )
                if can_retry:
                    throttled = self._result(
                        "throttled",
                        request,
                        request_id,
                        pin,
                        retry_count=retry_count + 1,
                        started=overall_started,
                        finished=finished,
                        retry_in=retry_after,
                        http_status=status,
                    )
                    self._finish(
                        throttled,
                        ordinal,
                        "throttled",
                        role=request.role,
                        decision="retry_in_call",
                        started=started,
                        finished=finished,
                        retry_after_raw=retry_after_raw,
                        retry_in=retry_after,
                        wait_s=retry_after,
                    )
                    self.sleep(retry_after)
                    in_call_retries += 1
                    continue

                outcome = self._result(
                    "throttled",
                    request,
                    request_id,
                    pin,
                    retry_count=retry_count,
                    started=overall_started,
                    finished=finished,
                    retry_in=retry_after,
                    http_status=status,
                )
                self._finish(
                    outcome,
                    ordinal,
                    "throttled",
                    role=request.role,
                    decision="throttled",
                    started=started,
                    finished=finished,
                    retry_after_raw=retry_after_raw,
                    retry_in=retry_after,
                )
                return outcome

            if status == 408 or status >= 500:
                retry_after_raw, retry_after = adapter.retry_after(
                    body, response, finished
                )
                if retry_after is None:
                    retry_after = 5.0
                error_code = _provider_error_code(status)
                outcome = self._result(
                    "throttled",
                    request,
                    request_id,
                    pin,
                    retry_count=retry_count,
                    started=overall_started,
                    finished=finished,
                    retry_in=retry_after,
                    http_status=status,
                    error_code=error_code,
                )
                self._finish(
                    outcome,
                    ordinal,
                    "throttled",
                    role=request.role,
                    decision="provider_retry",
                    started=started,
                    finished=finished,
                    http_status=status,
                    retry_after_raw=retry_after_raw,
                    retry_in=retry_after,
                    error_code=error_code,
                )
                return outcome

            if status < 200 or status >= 300:
                tool_message = adapter.tool_call_failure(body, bool(request.tools))
                tool_error = (
                    " ".join(
                        _provider_error_body(
                            tool_message, *self.authority.configured_keys()
                        ).split()
                    )[:512]
                    if status == 400 and tool_message
                    else None
                )
                outcome = self._result(
                    "failed",
                    request,
                    request_id,
                    pin,
                    retry_count=retry_count,
                    started=overall_started,
                    finished=finished,
                    http_status=status,
                    error_code="tool_call_validation_failed"
                    if tool_error
                    else _provider_error_code(status),
                    provider_error_body=(
                        _provider_error_body(
                            response.text, *self.authority.configured_keys()
                        )
                        if tool_error
                        else None
                    ),
                    reason=(
                        tool_error
                        if tool_error
                        else f"provider rejected the model call; response body: "
                        f"{_provider_error_body(response.text, *self.authority.configured_keys())}"
                        if status == 400 and response.text
                        else "provider rejected the model call"
                    ),
                )
                state = (
                    "refused"
                    if 400 <= status < 500 and status not in (408, 429)
                    else "failed"
                )
                self._finish(
                    outcome,
                    ordinal,
                    state,
                    role=request.role,
                    decision="failed",
                    started=started,
                    finished=finished,
                    http_status=status,
                    error_code=outcome.error_code,
                )
                return outcome

            try:
                completed = _completion_fields(body)
            except Exception:  # noqa: BLE001 — settle any failure after reservation.
                return self._fail_reserved(
                    request,
                    request_id,
                    pin,
                    retry_count,
                    ordinal,
                    overall_started,
                    started,
                    error_code="provider_processing_error",
                    reason="provider completion could not be processed",
                    http_status=status,
                )
            if completed is None:
                outcome = self._result(
                    "failed",
                    request,
                    request_id,
                    pin,
                    retry_count=retry_count,
                    started=overall_started,
                    finished=finished,
                    http_status=status,
                    error_code="invalid_provider_response",
                    reason="provider response did not contain a completion",
                )
                self._finish(
                    outcome,
                    ordinal,
                    "failed",
                    role=request.role,
                    decision="failed",
                    started=started,
                    finished=finished,
                    http_status=status,
                    error_code=outcome.error_code,
                )
                return outcome

            model_reported, text, tool_calls, tokens_in, tokens_out = completed
            if model_reported != pin.model:
                outcome = self._result(
                    "failed",
                    request,
                    request_id,
                    pin,
                    retry_count=retry_count,
                    started=overall_started,
                    finished=finished,
                    model_reported=model_reported,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    http_status=status,
                    error_code="model_mismatch",
                    reason="provider served a model other than the configured pin",
                )
                self._finish(
                    outcome,
                    ordinal,
                    "failed",
                    role=request.role,
                    decision="failed",
                    started=started,
                    finished=finished,
                    http_status=status,
                    error_code="model_mismatch",
                    model_reported=model_reported,
                )
                return outcome

            outcome = self._result(
                "completed",
                request,
                request_id,
                pin,
                retry_count=retry_count,
                started=overall_started,
                finished=finished,
                model_reported=model_reported,
                text=text,
                tool_calls=tool_calls,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                http_status=status,
            )
            # Strict mode always settles complete reported usage. In the default
            # mode only external pools do, so their `tpd` cap guards real spend
            # (reasoning tokens are part of completion_tokens); the built-in
            # Groq pool keeps its frozen P1 estimate-only accounting.
            token_charge = (
                _reported_token_charge(body, tokens_in, tokens_out)
                if strict or pool.pool != "groq"
                else None
            )
            decision = (
                "usage_over_reservation"
                if token_charge is not None and token_charge > tokens_est
                else "completed"
            )
            try:
                self.store.complete_attempt(
                    outcome=outcome,
                    payload_sha256=payload_sha256,
                    sampling_json=sampling_json,
                    retry_ordinal=ordinal,
                    tokens_accounted=token_charge,
                    log_row=self._log_row(
                        outcome,
                        role=request.role,
                        decision=decision,
                        retry_ordinal=ordinal,
                        started=started,
                        finished=finished,
                        http_status=status,
                    ),
                )
            except (sqlite3.Error, OSError, ValidationError) as error:
                return self._ledger_error(
                    request, request_id, pin, error, overall_started, ordinal
                )
            except Exception:  # noqa: BLE001 — settle any failure after reservation.
                return self._fail_reserved(
                    request,
                    request_id,
                    pin,
                    retry_count,
                    ordinal,
                    overall_started,
                    started,
                    error_code="provider_processing_error",
                    reason="provider completion could not be persisted",
                    http_status=status,
                )
            self._log(outcome, decision=decision, retry_ordinal=ordinal)
            return outcome

    def _send(
        self,
        request: ModelCallRequest,
        pin: Pin,
        sampling: dict[str, Any],
        pool: Pool,
        call_started_mono: float,
    ) -> httpx.Response:
        remaining = max(0.1, pin.timeout_s - (self.monotonic() - call_started_mono))
        body = {
            "model": pin.model,
            "messages": request.messages,
            **sampling,
        }
        if request.tools is not None:
            body["tools"] = request.tools
        if request.tool_choice is not None:
            body["tool_choice"] = request.tool_choice
        body.update(pool.extra_fields)
        return self.http.post(
            f"{pool.base_url}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {self.authority.key_for(pool)}"},
            timeout=remaining,
            follow_redirects=False,
        )

    def _throttled_reserved(
        self,
        request: ModelCallRequest,
        request_id: str,
        pin: Pin,
        retry_count: int,
        retry_ordinal: int,
        overall_started: datetime,
        attempt_started: datetime,
        *,
        retry_in: float,
        error_code: str,
    ) -> ModelOutcome:
        finished = self._now()
        outcome = self._result(
            "throttled",
            request,
            request_id,
            pin,
            retry_count=retry_count,
            started=overall_started,
            finished=finished,
            retry_in=retry_in,
            error_code=error_code,
        )
        self._finish(
            outcome,
            retry_ordinal,
            "throttled",
            role=request.role,
            decision="provider_retry",
            started=attempt_started,
            finished=finished,
            retry_in=retry_in,
            error_code=error_code,
        )
        return outcome

    def _fail_reserved(
        self,
        request: ModelCallRequest,
        request_id: str,
        pin: Pin,
        retry_count: int,
        retry_ordinal: int,
        overall_started: datetime,
        attempt_started: datetime,
        *,
        error_code: str,
        reason: str,
        http_status: int | None = None,
    ) -> ModelOutcome:
        finished = self._now()
        outcome = self._result(
            "failed",
            request,
            request_id,
            pin,
            retry_count=retry_count,
            started=overall_started,
            finished=finished,
            http_status=http_status,
            error_code=error_code,
            reason=reason,
        )
        self._finish(
            outcome,
            retry_ordinal,
            "failed",
            role=request.role,
            decision=(
                "outcome_unknown"
                if error_code == "provider_outcome_unknown"
                else "failed"
            ),
            started=attempt_started,
            finished=finished,
            http_status=http_status,
            error_code=error_code,
        )
        return outcome

    def _uncalled_outcome(
        self,
        request: ModelCallRequest,
        request_id: str,
        pin: Pin,
        outcome_name: str,
        error_code: str,
        reason: str,
        decided_at: datetime,
    ) -> ModelOutcome:
        outcome = self._result(
            outcome_name,
            request,
            request_id,
            pin,
            started=None,
            finished=None,
            decided_at=decided_at,
            error_code=error_code,
            reason=reason,
        )
        self._record_without_attempt(outcome, role=request.role, decision="failed")
        return outcome

    def _cached(
        self,
        completion: ModelOutcome | None,
        retry_ordinal: int,
        *,
        role: str = "triager",
        provider: str | None = None,
    ) -> ModelOutcome:
        if completion is None:
            raise RuntimeError("cached reservation is missing its completion")
        if completion.provider is None and provider is not None:
            completion = completion.model_copy(update={"provider": provider})
        self._record_without_attempt(
            completion,
            role=role,
            decision="stored",
            retry_ordinal=max(retry_ordinal, completion.retry_count + 1),
        )
        return completion

    def _in_flight(
        self,
        request: ModelCallRequest,
        request_id: str,
        pin: Pin,
        reservation: Reservation,
        decided_at: datetime,
    ) -> ModelOutcome:
        outcome = self._result(
            "throttled",
            request,
            request_id,
            pin,
            retry_in=reservation.retry_in or 5.0,
            retry_count=max(0, reservation.retry_ordinal - 1),
            decided_at=decided_at,
            error_code=(
                "provider_pool_busy" if reservation.status == "pool_busy" else None
            ),
        )
        self._record_without_attempt(
            outcome,
            role=request.role,
            decision=reservation.status,
            retry_ordinal=reservation.retry_ordinal,
        )
        return outcome

    def _quota_exhausted(
        self,
        request: ModelCallRequest,
        request_id: str,
        pin: Pin,
        reservation: Reservation,
        decided_at: datetime,
    ) -> ModelOutcome:
        outcome = self._result(
            "quota_exhausted",
            request,
            request_id,
            pin,
            retry_at=reservation.retry_at,
            scope=reservation.scope,
            retry_count=max(0, reservation.retry_ordinal - 1),
            decided_at=decided_at,
            error_code="quota_exhausted",
        )
        self._record_without_attempt(
            outcome,
            role=request.role,
            decision=(
                "provider_block"
                if reservation.retry_at_source == "ledger"
                else "quota_exhausted"
            ),
            retry_at_source=reservation.retry_at_source or "config",
            retry_at=reservation.retry_at,
            scope=reservation.scope,
        )
        return outcome

    def _ledger_error(
        self,
        request: ModelCallRequest,
        request_id: str,
        pin: Pin,
        error: Exception,
        started: datetime,
        retry_ordinal: int = 0,
    ) -> ModelOutcome:
        decided_at = self._now()
        outcome = self._result(
            "ledger_unavailable",
            request,
            request_id,
            pin,
            started=started,
            finished=decided_at,
            decided_at=decided_at,
            error_code="ledger_unavailable",
            reason="model ledger or completion store is unavailable",
        )
        _emit_log(
            logging.WARNING,
            outcome,
            decision="ledger_unavailable",
            retry_ordinal=retry_ordinal,
            error_type=type(error).__name__,
        )
        return outcome

    def _finish(
        self,
        outcome: ModelOutcome,
        retry_ordinal: int,
        state: str,
        *,
        decision: str,
        started: datetime,
        finished: datetime,
        **extra: Any,
    ) -> None:
        row = self._log_row(
            outcome,
            decision=decision,
            retry_ordinal=retry_ordinal,
            started=started,
            finished=finished,
            **extra,
        )
        try:
            self.store.finish_attempt(
                outcome=outcome,
                retry_ordinal=retry_ordinal,
                state=state,
                log_row=row,
            )
        except (sqlite3.Error, OSError) as error:
            logger.warning(
                "model_call_store_failure",
                extra={
                    "model_pinned": outcome.model_pinned,
                    "error_type": type(error).__name__,
                },
            )
        self._log(outcome, decision=decision, retry_ordinal=retry_ordinal)

    def _record_without_attempt(
        self, outcome: ModelOutcome, *, decision: str, **extra: Any
    ) -> None:
        row = self._log_row(outcome, decision=decision, **extra)
        try:
            self.store.append_log(row)
        except (sqlite3.Error, OSError) as error:
            logger.warning(
                "model_call_store_failure",
                extra={
                    "model_pinned": outcome.model_pinned,
                    "error_type": type(error).__name__,
                },
            )
        self._log(outcome, decision=decision, retry_ordinal=row["retry_ordinal"])

    def _log_row(
        self,
        outcome: ModelOutcome,
        *,
        decision: str,
        retry_ordinal: int | None = None,
        started: datetime | None = None,
        finished: datetime | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        return {
            "request_id": outcome.request_id,
            "run_id": outcome.run_id,
            "step": outcome.step,
            "role": extra.get("role", "triager"),
            "model_pinned": outcome.model_pinned,
            "model_reported": extra.get("model_reported", outcome.model_reported),
            "outcome": outcome.outcome,
            "decision": decision,
            "retry_ordinal": retry_ordinal or outcome.retry_count + 1,
            "http_status": extra.get("http_status", outcome.http_status),
            "retry_after_raw": extra.get("retry_after_raw"),
            "retry_at": _iso(extra.get("retry_at", outcome.retry_at)),
            "retry_in": extra.get("retry_in", outcome.retry_in),
            "retry_at_source": extra.get("retry_at_source"),
            "scope": extra.get("scope", outcome.scope),
            "wait_s": extra.get("wait_s"),
            "started_at": _iso(started or outcome.started_at),
            "finished_at": _iso(finished or outcome.finished_at),
            "decided_at": _iso(outcome.decided_at),
            "error_code": extra.get("error_code", outcome.error_code),
        }

    def _log(self, outcome: ModelOutcome, *, decision: str, retry_ordinal: int) -> None:
        _emit_log(logging.INFO, outcome, decision=decision, retry_ordinal=retry_ordinal)

    def _result(
        self,
        outcome_name: str,
        request: ModelCallRequest,
        request_id: str,
        pin: Pin,
        *,
        started: datetime | None = None,
        finished: datetime | None = None,
        decided_at: datetime | None = None,
        **fields: Any,
    ) -> ModelOutcome:
        return ModelOutcome(
            outcome=outcome_name,
            request_id=request_id,
            decided_at=decided_at or self._now(),
            model_pinned=pin.model,
            provider=pin.pool,
            run_id=request.run_id,
            step=request.step,
            started_at=started,
            finished_at=finished,
            **fields,
        )

    def _now(self) -> datetime:
        value = self.now()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("ModelClient.now must return a timezone-aware datetime")
        return value.astimezone(UTC)


def _payload_identity(
    request: ModelCallRequest,
    pin: Pin,
    *,
    strict: bool = False,
    pool: Pool | None = None,
) -> tuple[str, dict[str, Any], str, int]:
    sampling = request.sampling.model_dump(mode="json", exclude_none=True)
    sampling["max_tokens"] = sampling.get("max_tokens") or pin.max_tokens
    if pool is not None:
        # Fields the pinned model rejects are dropped here, so the stored
        # sampling, the identity hash and the sent body all match.
        for field_name in pool.omit_sampling.get(pin.model, ()):
            sampling.pop(field_name, None)
    prompt_payload: dict[str, Any] = {"messages": request.messages}
    if request.tools is not None:
        prompt_payload["tools"] = request.tools
    if request.tool_choice is not None:
        prompt_payload["tool_choice"] = request.tool_choice
    prompt_json = json.dumps(
        prompt_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    prompt_tokens = prompt_tokens_for_bytes(
        len(prompt_json.encode("utf-8")), len(request.messages), strict=strict
    )
    payload_identity = {**prompt_payload, "sampling": sampling}
    if pool is not None and pool.pool != "groq":
        payload_identity["provider_pool"] = {
            "name": pool.pool,
            "base_url": pool.base_url,
            "adapter": pool.adapter,
            "extra_fields": pool.extra_fields,
        }
    payload_json = json.dumps(
        payload_identity,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    payload_sha256 = sha256(payload_json.encode("utf-8")).hexdigest()
    sampling_json = json.dumps(sampling, sort_keys=True, separators=(",", ":"))
    return sampling_json, sampling, payload_sha256, prompt_tokens


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _completion_fields(
    body: dict[str, Any],
) -> tuple[str, str | None, list[dict[str, Any]], int, int] | None:
    model = body.get("model")
    choices = body.get("choices")
    if not isinstance(model, str) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    if not isinstance(message, dict):
        return None
    usage = body.get("usage")
    if usage is None:
        usage = {}
    if not isinstance(usage, dict):
        return None
    content = message.get("content")
    if isinstance(content, list):
        # Some gateways (e.g. Neon AI Gateway for Gemini or reasoning Claude)
        # return typed blocks; keep only the `text` blocks.
        if any(not isinstance(block, dict) for block in content):
            return None
        text = "".join(
            block["text"]
            for block in content
            if block.get("type") == "text" and isinstance(block.get("text"), str)
        )
        content = text or None
    if content is not None and not isinstance(content, str):
        return None
    tool_calls = message.get("tool_calls") or []
    if not isinstance(tool_calls, list) or any(
        not isinstance(tool_call, dict) for tool_call in tool_calls
    ):
        return None
    if not (content and content.strip()) and not tool_calls:
        return None
    prompt_tokens = usage.get("prompt_tokens", 0)
    completion_tokens = usage.get("completion_tokens", 0)
    prompt_tokens = 0 if prompt_tokens is None else prompt_tokens
    completion_tokens = 0 if completion_tokens is None else completion_tokens
    max_sqlite_integer = 2**63 - 1
    if any(
        type(value) is not int or value < 0 or value > max_sqlite_integer
        for value in (prompt_tokens, completion_tokens)
    ):
        return None
    if prompt_tokens + completion_tokens > max_sqlite_integer:
        return None
    return model, content, tool_calls, prompt_tokens, completion_tokens


def _reported_token_charge(
    body: dict[str, Any], tokens_in: int, tokens_out: int
) -> int | None:
    usage = body.get("usage")
    if (
        isinstance(usage, dict)
        and type(usage.get("prompt_tokens")) is int
        and type(usage.get("completion_tokens")) is int
    ):
        total = tokens_in + tokens_out
        reported_total = usage.get("total_tokens", total)
        if type(reported_total) is int and reported_total == total:
            return total
    return None


def _provider_error_code(status: int) -> str:
    return f"provider_http_{status}"


def _provider_error_body(body: str, *keys: str) -> str:
    redacted = body
    for key in keys:
        redacted = redacted.replace(key, "[REDACTED]")
    redacted = _PROVIDER_SECRET_FIELD_RE.sub(r'\1"[REDACTED]"', redacted)
    redacted = _PROVIDER_BEARER_RE.sub(r"\1[REDACTED]", redacted)
    encoded = redacted.encode("utf-8")
    if len(encoded) <= _PROVIDER_ERROR_BODY_MAX_BYTES:
        return redacted

    marker = " [... provider error body truncated]"
    content_limit = _PROVIDER_ERROR_BODY_MAX_BYTES - len(marker.encode("utf-8"))
    prefix = encoded[:content_limit].decode("utf-8", errors="ignore").rstrip()
    return prefix + marker


def _log_extra(
    outcome: ModelOutcome, *, decision: str, retry_ordinal: int
) -> dict[str, Any]:
    return {
        "request_id": outcome.request_id,
        "run_id": outcome.run_id,
        "step": outcome.step,
        "model_pinned": outcome.model_pinned,
        "model_reported": outcome.model_reported,
        "outcome": outcome.outcome,
        "decision": decision,
        "retry_ordinal": retry_ordinal,
        "started_at": _iso(outcome.started_at),
        "finished_at": _iso(outcome.finished_at),
        "decided_at": _iso(outcome.decided_at),
        "retry_count": outcome.retry_count,
        "retry_at": _iso(outcome.retry_at),
        "retry_in": outcome.retry_in,
        "http_status": outcome.http_status,
        "scope": outcome.scope,
        "error_code": outcome.error_code,
        "reason": outcome.reason,
    }


def _emit_log(
    level: int,
    outcome: ModelOutcome,
    *,
    decision: str,
    retry_ordinal: int,
    **additional: Any,
) -> None:
    fields = {
        **_log_extra(outcome, decision=decision, retry_ordinal=retry_ordinal),
        **additional,
    }
    logger.log(
        level,
        "model_call %s",
        json.dumps(fields, sort_keys=True, separators=(",", ":")),
        extra=fields,
    )


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z") if value else None
