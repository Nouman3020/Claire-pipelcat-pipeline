# syntax=docker/dockerfile:1.7
# Claire: one image for local, staging and production.
# Build: docker compose build      Run: docker compose up

FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock* ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-dev --no-install-project $( [ -f uv.lock ] && echo --locked )
COPY claire ./claire
RUN --mount=type=cache,target=/root/.cache/uv uv sync --no-dev $( [ -f uv.lock ] && echo --locked )

FROM python:3.12-slim AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 claire
WORKDIR /app
COPY --from=build --chown=claire:claire /app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
RUN mkdir -p /data/recordings /data/records && chown -R claire:claire /data
USER claire
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=3 \
    CMD curl -fsS http://localhost:8000/health || exit 1
# --timeout-graceful-shutdown: on deploy, live calls get up to 30 min to finish (see docs/DEPLOY.md)
CMD ["uvicorn", "claire.server.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--timeout-graceful-shutdown", "1800", "--no-access-log"]
