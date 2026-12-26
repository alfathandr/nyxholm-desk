#!/usr/bin/env bash
# Membuat satu skema PostgreSQL beserta penggunanya: "app" untuk gateway, "engine_<id>" untuk tiap engine.
# Pengguna itu hanya bisa membuka skemanya sendiri. Kata sandinya acak dan hanya ditulis ke berkas rahasia
# deploy/secrets/<skema>_database_url. Aman dijalankan ulang: skema yang sudah punya berkas tidak diubah.
#
#   ./scripts/buat-skema.sh app
#   ./scripts/buat-skema.sh engine_admin
#
# PG_JALANKAN   cara menjalankan psql (bawaan: docker compose exec -T postgres)
# DB_HOST       alamat server di dalam URL (bawaan: postgres:5432)
# RAHASIA_DIR   folder berkas rahasia (bawaan: deploy/secrets)
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
nama="${1:-}"
[[ "$nama" =~ ^(app|engine_[a-z0-9]{1,40})$ ]] || { echo "nama skema: app atau engine_<id>" >&2; exit 2; }
PG="${PG_JALANKAN-docker compose exec -T postgres}"
DB=nyxholm
dir="${RAHASIA_DIR:-secrets}"
berkas="$dir/${nama}_database_url"
mkdir -p "$dir"
if [[ -s "$berkas" ]]; then
  echo "$nama: sudah ada, tidak diubah" >&2
  exit 0
fi
# shellcheck disable=SC2086
psql_() { $PG psql -X -q -U postgres -v ON_ERROR_STOP=1 "$@"; }

if [[ "$(psql_ -d postgres -Atc "SELECT 1 FROM pg_database WHERE datname = '$DB'" </dev/null)" != 1 ]]; then
  # Teks waktu dibandingkan byte demi byte, jadi urutannya harus C.
  psql_ -d postgres -c "CREATE DATABASE $DB TEMPLATE template0 ENCODING 'UTF8' LOCALE 'C.UTF-8'" </dev/null
  psql_ -d "$DB" -c "REVOKE ALL ON DATABASE $DB FROM PUBLIC" -c "REVOKE ALL ON SCHEMA public FROM PUBLIC" </dev/null
fi

sandi="$(openssl rand -hex 32)"
# Lewat stdin, supaya kata sandi tidak terlihat di daftar proses. log_statement dimatikan untuk sesi ini.
psql_ -d "$DB" <<SQL
SET log_statement = 'none';
SET log_min_error_statement = 'panic';
SET client_min_messages = warning;
BEGIN;
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '$nama') THEN CREATE ROLE $nama; END IF;
END \$\$;
ALTER ROLE $nama LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 25 PASSWORD '$sandi';
GRANT CONNECT ON DATABASE $DB TO $nama;
CREATE SCHEMA IF NOT EXISTS $nama AUTHORIZATION $nama;
ALTER ROLE $nama IN DATABASE $DB SET search_path = $nama;
COMMIT;
SQL
printf 'postgresql://%s:%s@%s/%s' "$nama" "$sandi" "${DB_HOST:-postgres:5432}" "$DB" > "$berkas.baru"
mv "$berkas.baru" "$berkas"
# Kontainer berjalan sebagai uid 65532 dan membaca rahasia lewat bind mount.
if [[ "${NYX_SKIP_CHOWN:-}" != 1 ]]; then
  if [[ $EUID -eq 0 ]]; then chown 65532:65532 "$berkas"; else sudo chown 65532:65532 "$berkas"; fi
fi
echo "$nama: skema dan pengguna dibuat, URL di $berkas" >&2
