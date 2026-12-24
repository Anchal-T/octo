"""Agent Team public gateway: a read-only feed of the bot's real work.

There are GET routes only: no Restate handlers, no store, no GitHub, XTDB or
ledger writes, and no model calls. The feed is assembled from the github and
workflow services' read APIs and cached in memory.
"""

import logging
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
from agentteam_contracts import PublicFeed
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .feed import FeedCache, assemble_feed
from .settings import GatewaySettings, SettingsError

logger = logging.getLogger(__name__)

FEED_MAX_LIMIT = 50
FEED_DEFAULT_LIMIT = 20


def _utc_now() -> datetime:
    return datetime.now(UTC)


def create_app(
    settings: GatewaySettings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], datetime] = _utc_now,
    monotonic: Callable[[], float] = time.monotonic,
) -> FastAPI:
    settings = settings or GatewaySettings.from_env()
    http = httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(settings.upstream_timeout_s),
        follow_redirects=False,
        trust_env=False,
    )
    cache = FeedCache(
        lambda: assemble_feed(http, settings, clock),
        cache_s=settings.cache_s,
        refresh_timeout_s=settings.upstream_timeout_s * 2,
        monotonic=monotonic,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await http.aclose()

    app = FastAPI(
        title="Agent Team public gateway",
        description="Read-only public feed of Agent Team's issues, PRs and evidence.",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_methods=["GET"],
        allow_headers=[],
        allow_credentials=False,
        max_age=600,
    )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _error: RequestValidationError):
        return JSONResponse(status_code=422, content={"error": "invalid_request"})

    @app.exception_handler(Exception)
    async def internal_error(_request: Request, error: Exception):
        logger.error("unhandled gateway error (%s)", type(error).__name__)
        return JSONResponse(status_code=500, content={"error": "internal_error"})

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get(
        "/v1/public/feed",
        response_model=PublicFeed,
        responses={503: {"description": 'No feed yet: {"error": "feed_unavailable"}'}},
    )
    async def public_feed(
        limit: int = Query(default=FEED_DEFAULT_LIMIT, ge=1, le=FEED_MAX_LIMIT),
    ):
        feed = await cache.get()
        if feed is None:
            return JSONResponse(
                status_code=503,
                content={"error": "feed_unavailable"},
                headers={"Cache-Control": "no-store"},
            )
        body = feed.model_copy(update={"items": feed.items[:limit]})
        return JSONResponse(
            content=body.model_dump(mode="json"),
            headers={"Cache-Control": f"public, max-age={int(settings.cache_s)}"},
        )

    return app


try:
    app = create_app()
except SettingsError as error:
    print(str(error), file=sys.stderr)
    raise SystemExit(2) from error
