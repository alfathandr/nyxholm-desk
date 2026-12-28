# syntax=docker/dockerfile:1.7
# Multi-target Dockerfile untuk membangun seluruh komponen Nyxholm Desk dari root repo:
#   docker build --target gateway -t nyxholm-desk-gateway .
#   docker build --target trading-engine -t nyxholm-desk-trading-engine .
#   docker build --target web -t nyxholm-desk-web .
#
# Semua target berjalan non-root (UID/GID 65532:65532) dan kompatibel dengan filesystem read-only.

# -----------------------------------------------------------------------------
# 1. Gateway (Go 1.27.4 static binary -> distroless/static)
# -----------------------------------------------------------------------------
FROM golang:1.27.4-bookworm AS gateway-build
WORKDIR /src/apps/gateway
COPY apps/gateway/go.mod apps/gateway/go.sum ./
RUN go mod download
COPY apps/gateway ./
ARG VERSION=dev
RUN CGO_ENABLED=0 GOFLAGS=-trimpath go build -ldflags "-s -w" -o /out/gateway ./cmd/gateway

FROM gcr.io/distroless/static-debian12:nonroot AS gateway
COPY --from=gateway-build /out/gateway /gateway
USER 65532:65532
EXPOSE 8080 8091
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=5 \
  CMD ["/gateway", "healthcheck"]
ENTRYPOINT ["/gateway"]

# -----------------------------------------------------------------------------
# 2. Trading Engine (Python 3.12 supervisor + per-user engine processes)
# -----------------------------------------------------------------------------
FROM python:3.12-slim-trixie AS engine-build
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY apps/trading-engine/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

FROM python:3.12-slim-trixie AS trading-engine
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    TMPDIR="/tmp" \
    HOME="/tmp" \
    TRADING_DATA_DIR="/data" \
    TRADING_HTTP_HOST="0.0.0.0"

# UID/GID 65532:65532 agar /run/secrets/* (mode 400) dan /data dapat dibaca/ditulis.
RUN groupadd --gid 65532 nonroot \
    && useradd --uid 65532 --gid 65532 --home-dir /tmp --no-create-home --shell /usr/sbin/nologin nonroot \
    && mkdir -p /app /data \
    && chown 65532:65532 /data

WORKDIR /app
COPY --from=engine-build /opt/venv /opt/venv
COPY apps/trading-engine/app /app/app

ARG GIT_COMMIT=""
ARG BUILD_TIME=""
ENV GIT_COMMIT="$GIT_COMMIT" \
    BUILD_TIME="$BUILD_TIME"

USER 65532:65532
# Satu port per pengguna mulai 8101, ditentukan oleh gateway di jaringan internal.
EXPOSE 8101-8199
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
  CMD ["python", "-m", "app.healthcheck"]
ENTRYPOINT ["python", "-m", "app.supervisor"]

# -----------------------------------------------------------------------------
# 3. Web (Next.js standalone -> distroless/nodejs22)
# -----------------------------------------------------------------------------
FROM node:22-trixie-slim AS web-build
RUN corepack enable
WORKDIR /app
COPY apps/web/package.json apps/web/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY apps/web/next.config.ts apps/web/tsconfig.json ./
COPY apps/web/src ./src
COPY apps/web/public ./public
ARG NYXTRADE_BASE_PATH=""
ARG NYXTRADE_BUILD=""
ENV NEXT_TELEMETRY_DISABLED=1 \
    NYXTRADE_BASE_PATH="$NYXTRADE_BASE_PATH" \
    NYXTRADE_BUILD="$NYXTRADE_BUILD"
RUN pnpm build

FROM gcr.io/distroless/nodejs22-debian13:nonroot AS web
WORKDIR /app
ARG NYXTRADE_BASE_PATH=""
ENV NYXTRADE_BASE_PATH="$NYXTRADE_BASE_PATH" \
    NODE_ENV=production \
    PORT=3000 \
    HOSTNAME=0.0.0.0 \
    NEXT_TELEMETRY_DISABLED=1
COPY --from=web-build /app/.next/standalone ./
COPY --from=web-build /app/.next/static ./.next/static
COPY --from=web-build /app/public ./public
USER 65532:65532
EXPOSE 3000
HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=5 \
  CMD ["/nodejs/bin/node", "-e", "fetch('http://127.0.0.1:3000'+(process.env.NYXTRADE_BASE_PATH||'')+'/login').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"]
CMD ["server.js"]
