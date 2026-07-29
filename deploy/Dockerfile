# One image serves the api, worker and scheduler. They share almost all of their
# dependencies, so three images would triple build time and registry size to save
# nothing — the entrypoint is what differs, and compose supplies that.

# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------
FROM python:3.13-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependency manifests first, so a source-only change reuses the cached
# dependency layer instead of reinstalling the world on every edit.
COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml               packages/core/
COPY packages/observability/pyproject.toml      packages/observability/
COPY packages/persistence/pyproject.toml        packages/persistence/
COPY packages/orchestrator/pyproject.toml       packages/orchestrator/
COPY packages/providers/pyproject.toml          packages/providers/
COPY packages/tools/pyproject.toml              packages/tools/
COPY packages/agents/pyproject.toml             packages/agents/
COPY apps/api/pyproject.toml                    apps/api/
COPY apps/worker/pyproject.toml                 apps/worker/

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace

COPY packages/ packages/
COPY apps/ apps/
COPY alembic.ini ./

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------
FROM python:3.13-slim-bookworm AS runtime

# curl is needed by the compose healthcheck. Installed deliberately rather than
# inherited, and the apt lists are removed so they do not ship in the layer.
RUN apt-get update \
    && apt-get install --no-install-recommends -y curl \
    && rm -rf /var/lib/apt/lists/*

# A non-root user, because this process executes tool calls influenced by
# third-party content. Running that as root removes the last barrier between a
# compromised tool and the container filesystem.
RUN groupadd --system --gid 1001 anyagent \
    && useradd --system --uid 1001 --gid anyagent --create-home anyagent

WORKDIR /app

COPY --from=builder --chown=anyagent:anyagent /app /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER anyagent

EXPOSE 8000

CMD ["python", "-m", "anyagent.api"]
