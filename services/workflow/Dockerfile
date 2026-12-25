FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# The docker CLI talks to the host daemon over the mounted socket, so the
# sandbox can create containers that run the repository's tests. App checks also
# need compose and buildx to start whole apps, and git to handle their source.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git \
 && rm -rf /var/lib/apt/lists/*
COPY --from=docker:29-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker:29-cli /usr/local/libexec/docker/cli-plugins/ /usr/local/libexec/docker/cli-plugins/

WORKDIR /app
ENV UV_LINK_MODE=copy PYTHONPATH=/app PATH=/app/.venv/bin:$PATH

COPY pyproject.toml uv.lock ./
COPY agentteam.yaml ./
COPY packages/ packages/
COPY services/memory/ services/memory/
COPY services/workflow/ services/workflow/

RUN uv sync --frozen --package agentteam-workflow --no-dev

EXPOSE 8002
CMD ["hypercorn", "services.workflow.app.main:app", "--bind", "0.0.0.0:8002"]
