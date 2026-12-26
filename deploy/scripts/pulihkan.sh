#!/usr/bin/env bash
# Memulihkan satu cadangan ke server PostgreSQL yang belum berisi database nyxholm.
# Bila databasenya sudah ada, skrip berhenti sebelum mengubah apa pun: data lama tidak pernah ditimpa.
#
#   ./scripts/pulihkan.sh nyxholm-<waktu>.sql.gz.age kunci-privat.txt
#
# Kata sandi database ikut pulih, jadi berkas deploy/secrets/*_database_url yang lama tetap berlaku.
set -euo pipefail
berkas="$(realpath "${1:?berkas cadangan}")"
kunci="$(realpath "${2:?berkas kunci privat age}")"
cd "$(dirname "$0")/.."
PG="${PG_JALANKAN-docker compose exec -T postgres}"
# shellcheck disable=SC2086
psql_() { $PG psql -X -q -U postgres -d postgres -v ON_ERROR_STOP=1 "$@"; }

if [[ "$(psql_ -Atc "SELECT count(*) FROM pg_database WHERE datname = 'nyxholm'" </dev/null)" != 0 ]]; then
  echo "database nyxholm sudah ada di server ini, pemulihan dibatalkan" >&2
  exit 1
fi
# Berkas dibuka penuh dulu. Unduhan yang terpotong tidak boleh menghasilkan database setengah jadi.
age -d -i "$kunci" "$berkas" | gzip -t
age -d -i "$kunci" "$berkas" | gunzip | psql_ >/dev/null
echo "pulih dari $(basename "$berkas")" >&2
