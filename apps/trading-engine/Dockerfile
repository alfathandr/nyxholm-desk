# syntax=docker/dockerfile:1.7
# Nyxholm trading-engine: hardened non-root (UID/GID 65532:65532), read-only rootfs compatible.
FROM python:3.12-slim-trixie AS build

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY apps/trading-engine/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

FROM python:3.12-slim-trixie AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    TMPDIR="/tmp" \
    HOME="/tmp" \
    TRADING_DATA_DIR="/data" \
    TRADING_HTTP_HOST="0.0.0.0"

# Match distroless/gen-secrets.sh non-root UID/GID 65532:65532 so /run/secrets/* (mode 400) and /data are readable/writable.
RUN groupadd --gid 65532 nonroot \
    && useradd --uid 65532 --gid 65532 --home-dir /tmp --no-create-home --shell /usr/sbin/nologin nonroot \
    && mkdir -p /app /data \
    && chown 65532:65532 /data

WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY apps/trading-engine/app /app/app

# Shown by GET /v1/trading/python-bots/health and /capabilities.
ARG GIT_COMMIT=""
ARG BUILD_TIME=""
ENV GIT_COMMIT="$GIT_COMMIT" BUILD_TIME="$BUILD_TIME"

USER 65532:65532
# One port per user from 8101 on, assigned by the gateway. Reachable on the internal network only.
EXPOSE 8101-8199

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s CMD ["python", "-m", "app.healthcheck"]
ENTRYPOINT ["python", "-m", "app.supervisor"]
