#!/usr/bin/env bash
# Persiapan pertama di VPS, sebelum deploy.sh: membuat berkas rahasia, menyalakan PostgreSQL, lalu membuat skemanya.
# Aman dijalankan ulang: rahasia dan skema yang sudah ada tidak diubah. Butuh sudo untuk mengatur pemilik berkas.
#
#   ./scripts/siapkan.sh            persiapan pertama
#   ./scripts/siapkan.sh rahasia    hanya berkas rahasia dan PostgreSQL kosong, sebelum pulihkan.sh di server baru
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mode="${1:-semua}"
[[ "$mode" =~ ^(semua|rahasia)$ ]] || { echo "pakai: scripts/siapkan.sh [rahasia]" >&2; exit 2; }
[[ -f .env ]] || { echo ".env tidak ada di $PWD (salin dari .env.example, lalu isi APP_HOST)" >&2; exit 1; }
docker network inspect proxy_net >/dev/null 2>&1 || { echo "jaringan proxy_net tidak ada. Traefik harus sudah berjalan di sana" >&2; exit 1; }
akar() { if [[ $EUID -eq 0 ]]; then "$@"; else sudo "$@"; fi; }

mkdir -p secrets
buat() { # nama uid perintah...
  if [[ -s "secrets/$1" ]]; then echo "$1: sudah ada, tidak diubah" >&2; return; fi
  "${@:3}" | tr -d '\n' > "secrets/$1.baru"
  akar chown "$2:$2" "secrets/$1.baru"
  akar chmod 400 "secrets/$1.baru"
  mv "secrets/$1.baru" "secrets/$1"
  echo "$1: dibuat" >&2
}
# KEK baru tidak bisa membuka kredensial di database lama.
if [[ ! -s secrets/kek && $mode = semua ]] && docker volume inspect nyxholm_desk_db >/dev/null 2>&1; then
  echo "secrets/kek hilang, padahal database sudah ada. Kembalikan salinan KEK lama, jangan membuat yang baru" >&2
  exit 1
fi
if [[ $mode = rahasia ]]; then
  for f in kek app_database_url penyedia_database_url engines_token; do
    [[ -s "secrets/$f" ]] || { echo "secrets/$f belum ada. Kembalikan dari simpanan Anda dulu" >&2; exit 1; }
    akar chown 65532:65532 "secrets/$f"
    akar chmod 400 "secrets/$f"
  done
fi
buat kek 65532 openssl rand -base64 32
buat postgres_password 999 openssl rand -hex 32

# Tag hanya dipakai service lain, tetapi Compose memeriksanya untuk seluruh berkas.
export NYXTRADE_TAG="${NYXTRADE_TAG:-persiapan}"
docker compose up -d --wait --wait-timeout 120 desk-db
[[ $mode = semua ]] || { echo "PostgreSQL kosong siap dipulihkan" >&2; exit 0; }
./scripts/buat-skema.sh app
./scripts/buat-skema.sh penyedia
akar chmod 400 secrets/app_database_url secrets/penyedia_database_url secrets/engines_token
echo "siap. Simpan salinan folder secrets di luar VPS, terutama kek" >&2
