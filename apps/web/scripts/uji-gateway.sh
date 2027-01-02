#!/usr/bin/env bash
# Test e2e dengan gateway, pengawas engine, dan PostgreSQL asli, di depan Exness tiruan. Skema dan pengguna database
# yang dibuat di sini dihapus lagi setelahnya.
# Butuh: go, psql, hasil `pnpm build`, venv di apps/trading-engine/.venv, dan PostgreSQL di TEST_DATABASE_URL
# (bawaannya sama dengan test gateway) dengan pengguna yang boleh membuat pengguna database.
set -euo pipefail
cd "$(dirname "$0")/.."
url="${TEST_DATABASE_URL:-postgresql://uji:uji@127.0.0.1:5433/uji}"
kerja="$(mktemp -d)"
skema="e2e_$$_$RANDOM"
proses=()
sql() { psql "$url" -Xq -v ON_ERROR_STOP=1 "$@"; }
bersih() {
  for p in "${proses[@]}"; do kill "$p" 2>/dev/null || true; done
  wait "${proses[@]}" 2>/dev/null || true
  # Hanya engine yang tercatat di skema ini, supaya database yang dipakai bersama tetap utuh.
  for e in $(sql -Atc "SELECT 'engine_' || translate(id, '-_', '') FROM (
    SELECT user_id AS id FROM $skema.engines UNION SELECT id FROM $skema.exness_accounts) e" 2>/dev/null); do
    sql -c "DROP SCHEMA IF EXISTS $e CASCADE" -c "DROP OWNED BY $e" -c "DROP ROLE $e" 2>/dev/null || true
  done
  sql -c "DROP SCHEMA IF EXISTS $skema CASCADE" 2>/dev/null || true
  rm -rf "$kerja"
}
trap bersih EXIT

(cd ../gateway && go build -o "$kerja/gateway" ./cmd/gateway)
sql -c "CREATE SCHEMA $skema"
umask 077
echo "$url?search_path=$skema" >"$kerja/url"
echo "$url" >"$kerja/penyedia"
head -c 32 /dev/urandom | base64 >"$kerja/kek"
head -c 32 /dev/urandom | base64 | tr -d '/+=\n' >"$kerja/token"
mkdir "$kerja/data"
export NYX_ENV=dev NYX_APP_ORIGIN=http://localhost:3100 NYX_KEK_FILE="$kerja/kek" NYX_DATABASE_URL_FILE="$kerja/url"
export NYX_ENGINES_HOST=127.0.0.1 NYX_TRADING_EGRESS_PROXY_ADDR=127.0.0.1:4481
export NYX_ENGINES_DATABASE_URL_FILE="$kerja/penyedia" NYX_ENGINES_TOKEN_FILE="$kerja/token"
NYX_UJI_PASSWORD="uji-$(head -c 12 /dev/urandom | base64 | tr -d '/+=')-uji"
export NYX_UJI_PASSWORD NYX_UJI_SUP_LOG="$kerja/pengawas.log"
"$kerja/gateway" admin pemilik@example.com Pemilik <<<"$NYX_UJI_PASSWORD"

cd ../trading-engine
.venv/bin/python -m tests.fake_exness 4600 >"$kerja/exness.log" 2>&1 &
proses+=($!)
NYX_GATEWAY_INTERNAL_URL=http://127.0.0.1:4481 TRADING_DATA_DIR="$kerja/data" EXN_DISCOVERY_BASE_URL=http://127.0.0.1:4600 \
  .venv/bin/python -m tests.direct_supervisor >"$NYX_UJI_SUP_LOG" 2>&1 &
proses+=($!)
cd ../web
if ! NYX_GATEWAY_BIN="$kerja/gateway" pnpm exec playwright test --trace off "$@"; then
  tail -n 40 "$NYX_UJI_SUP_LOG" "$kerja/exness.log"
  exit 1
fi
