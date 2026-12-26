# One image for the memory, workflow, github (and optional gateway) apps.
# Build from the repository root:
#   docker build -f deploy/runner/Dockerfile -t agentteam-backend .
#
# It carries everything the separate images carry: git, node and scip for the
# memory service's code index, and the docker CLI,
# compose and buildx for the workflow's sandbox and app checks.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ARG TARGETARCH

WORKDIR /app
# MALLOC_ARENA_MAX: glibc otherwise gives every thread its own arena, and this
# process serves sync routes and run bodies from worker threads.
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2 \
    PATH=/opt/scip-python-env/bin:/app/.venv/bin:$PATH

RUN set -eux; \
    case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      amd64|x86_64) scip_arch=amd64 ;; \
      arm64|aarch64) scip_arch=arm64 ;; \
      *) echo "unsupported architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl git nodejs npm; \
    npm install --global @sourcegraph/scip-python@0.6.6; \
    uv venv --seed --python 3.12 /opt/scip-python-env; \
    curl -fsSL "https://github.com/scip-code/scip/releases/download/v0.10.0/scip-linux-${scip_arch}.tar.gz" -o /tmp/scip.tar.gz; \
    tar -xzf /tmp/scip.tar.gz -C /usr/local/bin scip; \
    chmod +x /usr/local/bin/scip; \
    rm -rf /tmp/scip.tar.gz /var/lib/apt/lists/* /root/.npm

# Same source as services/workflow/Dockerfile: app checks need compose and buildx too.
COPY --from=docker:29-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker:29-cli /usr/local/libexec/docker/cli-plugins/ /usr/local/libexec/docker/cli-plugins/

COPY pyproject.toml uv.lock agentteam.yaml ./
COPY packages/ packages/
COPY services/ services/
COPY deploy/__init__.py deploy/__init__.py
COPY deploy/runner/ deploy/runner/

# Tests are not part of the runtime image.
RUN rm -rf services/*/tests deploy/runner/tests \
 && uv sync --frozen --package agentteam-backend --no-dev

EXPOSE 8001 8002 8003 8004
HEALTHCHECK --interval=15s --timeout=5s --retries=3 CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8002/healthz', timeout=3)"]
# Absolute path: /opt/scip-python-env/bin is first on PATH (scip-python needs that
# Python) and has none of the project packages.
CMD ["/app/.venv/bin/python", "-m", "deploy.runner.main"]
