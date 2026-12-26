#!/usr/bin/env bash
# Menyiapkan PostgreSQL untuk gateway. Dijalankan sekali untuk tiap nama:
#   app       skema dan pengguna milik gateway
#   penyedia  pengguna yang dipakai gateway untuk membuat skema engine_<id> tiap pengguna, tanpa bisa membaca isinya
# Kata sandinya acak dan hanya ditulis ke berkas rahasia deploy/secrets/<nama>_database_url. "penyedia" sekaligus
# membuat deploy/secrets/engines_token untuk pengawas engine. Aman dijalankan ulang: yang sudah punya berkas tidak diubah.
#
#   ./scripts/buat-skema.sh app
#   ./scripts/buat-skema.sh penyedia
#
# PG_JALANKAN   cara menjalankan psql (bawaan: docker compose exec -T postgres)
# DB_HOST       alamat server di dalam URL (bawaan: postgres:5432)
# RAHASIA_DIR   folder berkas rahasia (bawaan: deploy/secrets)
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
nama="${1:-}"
[[ "$nama" =~ ^(app|penyedia)$ ]] || { echo "nama: app atau penyedia" >&2; exit 2; }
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

if [[ $nama = app ]]; then
  hak="NOCREATEROLE"
  isi="GRANT CONNECT ON DATABASE $DB TO $nama;
CREATE SCHEMA IF NOT EXISTS $nama AUTHORIZATION $nama;
ALTER ROLE $nama IN DATABASE $DB SET search_path = $nama;"
else
  hak="CREATEROLE"
  isi="GRANT CONNECT, CREATE ON DATABASE $DB TO $nama WITH GRANT OPTION;"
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
ALTER ROLE $nama LOGIN NOSUPERUSER NOCREATEDB $hak NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 25 PASSWORD '$sandi';
$isi
COMMIT;
SQL
printf 'postgresql://%s:%s@%s/%s' "$nama" "$sandi" "${DB_HOST:-postgres:5432}" "$DB" > "$berkas.baru"
mv "$berkas.baru" "$berkas"
milik=("$berkas")
if [[ $nama = penyedia && ! -s "$dir/engines_token" ]]; then
  openssl rand -hex 32 > "$dir/engines_token"
  milik+=("$dir/engines_token")
fi
# Kontainer berjalan sebagai uid 65532 dan membaca rahasia lewat bind mount.
if [[ "${NYX_SKIP_CHOWN:-}" != 1 ]]; then
  if [[ $EUID -eq 0 ]]; then chown 65532:65532 "${milik[@]}"; else sudo chown 65532:65532 "${milik[@]}"; fi
fi
echo "$nama: selesai dibuat, URL di $berkas" >&2
