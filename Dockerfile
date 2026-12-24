# syntax=docker/dockerfile:1.7
# Next.js standalone di atas Node distroless: tanpa shell, non-root, filesystem baca saja saat berjalan.
FROM node:22-trixie-slim AS build
RUN corepack enable
WORKDIR /app
COPY package.json pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY next.config.ts tsconfig.json ./
COPY src ./src
COPY public ./public
# Kosong berarti aplikasi di root host. Lihat docs/deploy.md.
ARG NYXTRADE_BASE_PATH=""
ENV NEXT_TELEMETRY_DISABLED=1 NYXTRADE_BASE_PATH=$NYXTRADE_BASE_PATH
RUN pnpm build

FROM gcr.io/distroless/nodejs22-debian13:nonroot
WORKDIR /app
ARG NYXTRADE_BASE_PATH=""
ENV NYXTRADE_BASE_PATH=$NYXTRADE_BASE_PATH NODE_ENV=production PORT=3000 HOSTNAME=0.0.0.0 NEXT_TELEMETRY_DISABLED=1
COPY --from=build /app/.next/standalone ./
COPY --from=build /app/.next/static ./.next/static
COPY --from=build /app/public ./public
USER 65532:65532
EXPOSE 3000
HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=5 \
  CMD ["/nodejs/bin/node", "-e", "fetch('http://127.0.0.1:3000'+(process.env.NYXTRADE_BASE_PATH||'')+'/login').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"]
CMD ["server.js"]
