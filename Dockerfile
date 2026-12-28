# syntax=docker/dockerfile:1.9
# nginx (port 80, image cache) in front of granian (the app), both run by supervisord.
ARG PYTHON_IMAGE=python:3.14-slim-trixie

FROM ghcr.io/astral-sh/uv:0.13.7 AS uv

FROM ${PYTHON_IMAGE} AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
# Dependencies only; the project goes in later, in the final stage. Re-runs when uv.lock or
# pyproject.toml changes (a ruff/pytest config edit too, ~9 s with a warm uv cache).
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

FROM ${PYTHON_IMAGE}
# libexpat1: needed by kaleido's Chromium, missing from the slim base.
RUN apt-get update \
 && apt-get install -y --no-install-recommends nginx supervisor libexpat1 \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /var/cache/nginx  # the cache; a writable volume in ECS
WORKDIR /app
# Layer order: least often changed and biggest first, so a small edit makes only small layers new
# (fewer bytes to build, push to ECR, and pull on each ECS deploy).
# The dependency venv (~940 MB): new only when the installed deps change (uv.lock), not on a src/,
# nginx or pyproject.toml config edit. BuildKit keys COPY on file content, not mtime, so a re-run
# deps step with the same packages still reuses this layer (measured on a line-length edit).
COPY --from=builder --chown=root:root /app/.venv /app/.venv
COPY nginx/ /etc/nginx/
COPY supervisord.conf /etc/supervisor/supervisord.conf
# The project alone, on top of the deps (already installed, uv skips them): a src/ edit makes only this
# small layer new. Installed, not just copied, so importlib.metadata still finds the version (logs.py).
# --refresh-package: uv's cache keys a local wheel on pyproject.toml only, so a src/ edit was left out.
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=/src/pyproject.toml \
    --mount=type=bind,source=uv.lock,target=/src/uv.lock \
    --mount=type=bind,source=README.md,target=/src/README.md \
    --mount=type=bind,source=src,target=/src/src \
    cd /src && UV_PROJECT_ENVIRONMENT=/app/.venv UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    uv sync --locked --no-dev --no-editable --compile-bytecode \
        --refresh-package thumbnail-generation-api
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MPLBACKEND=agg \
    MPLCONFIGDIR=/tmp/matplotlib \
    OPENBLAS_NUM_THREADS=1 \
    MALLOC_ARENA_MAX=2 \
    MALLOC_MMAP_THRESHOLD_=1048576 \
    MALLOC_TRIM_THRESHOLD_=1048576 \
    LOG_FORMAT=JSON
COPY entrypoint.sh /entrypoint.sh
# OPENBLAS_NUM_THREADS: numpy starts a thread per host CPU at import (0.3 s of 0.9), unused here.
# MALLOC_*: give freed memory back to the system (glibc kept it after a burst, measured).
# Fail the build, not the deploy, on an import error or a broken nginx config. /tmp ships empty.
RUN MPLCONFIGDIR=/var/tmp/build-check python -c "import app.api.app" \
 && python -m app.api.nginx_cors > /tmp/nginx_cors.conf && nginx -t \
 && rm -r /var/tmp/build-check /tmp/nginx_cors.conf /tmp/nginx.pid
# Set by release.yml, answered by GET /version. Last, so a new release rebuilds no other layer.
ARG APP_VERSION=
ARG COMMIT_SHA=
ENV APP_VERSION=${APP_VERSION} \
    COMMIT_SHA=${COMMIT_SHA}
# The ECS task and its load balancer use port 80.
EXPOSE 80
# bash, not python: starting python every 10 s was most of the idle CPU.
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
    CMD ["bash", "-c", "exec 3<>/dev/tcp/127.0.0.1/80 && printf 'GET %s/health HTTP/1.0\\r\\n\\r\\n' \"$BASE_PATH\" >&3 && read -r _ status _ <&3 && [ \"$status\" = 200 ]"]
CMD ["/entrypoint.sh"]
