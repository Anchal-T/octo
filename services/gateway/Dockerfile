FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

WORKDIR /app
ENV UV_LINK_MODE=copy PYTHONPATH=/app PATH=/app/.venv/bin:$PATH

COPY pyproject.toml uv.lock ./
COPY packages/ packages/
COPY services/gateway/ services/gateway/

RUN uv sync --frozen --package agentteam-gateway --no-dev

# Read-only public feed; it holds no secrets and needs no volumes.
USER nobody
EXPOSE 8004
HEALTHCHECK --interval=15s --timeout=5s --retries=3 CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8004/healthz', timeout=3)"]
CMD ["hypercorn", "services.gateway.app.main:app", "--bind", "0.0.0.0:8004"]
