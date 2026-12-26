#!/usr/bin/env bash
# Test e2e dengan gateway asli dan PostgreSQL, di skema sementara yang dihapus lagi setelahnya.
# Butuh: go, psql, hasil `pnpm build`, dan PostgreSQL di TEST_DATABASE_URL (bawaannya sama dengan test gateway).
set -euo pipefail
cd "$(dirname "$0")/.."
url="${TEST_DATABASE_URL:-postgresql://uji:uji@127.0.0.1:5433/uji}"
kerja="$(mktemp -d)"
skema="e2e_$$_$RANDOM"
bersih() {
  psql "$url" -Xqc "DROP SCHEMA IF EXISTS $skema CASCADE" 2>/dev/null || true
  rm -rf "$kerja"
}
trap bersih EXIT

(cd ../gateway && go build -o "$kerja/gateway" ./cmd/gateway)
psql "$url" -Xqc "CREATE SCHEMA $skema"
umask 077
echo "$url?search_path=$skema" >"$kerja/url"
head -c 32 /dev/urandom | base64 >"$kerja/kek"
export NYX_ENV=dev NYX_APP_ORIGIN=http://localhost:3100 NYX_KEK_FILE="$kerja/kek" NYX_DATABASE_URL_FILE="$kerja/url"
NYX_UJI_PASSWORD="uji-$(head -c 12 /dev/urandom | base64 | tr -d '/+=')-uji"
export NYX_UJI_PASSWORD
"$kerja/gateway" admin pemilik@example.com Pemilik <<<"$NYX_UJI_PASSWORD"
NYX_GATEWAY_BIN="$kerja/gateway" pnpm exec playwright test --trace off "$@"
