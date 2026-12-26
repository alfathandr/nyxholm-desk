#!/usr/bin/env bash
# Dijalankan di VPS (oleh workflow deploy atau manual): ./scripts/deploy.sh sha-<commit>
# Alur: pull -> up -> tunggu sehat -> kembali otomatis ke tag sebelumnya bila gagal.
# Hanya menyentuh stack nyxholm-desk. Engine ikut dinyalakan ulang, jadi bot berhenti sebentar. Stop loss tetap ada di Exness.
set -euo pipefail
cd "$(dirname "$0")/.."

TAG="${1:?pakai: scripts/deploy.sh <tag>, misalnya sha-<commit> atau latest}"
[[ "$TAG" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || { echo "tag tidak valid: $TAG" >&2; exit 1; }
[[ -f .env ]] || { echo ".env tidak ada di $PWD (salin dari .env.example, lalu isi APP_HOST)" >&2; exit 1; }
value() { sed -n "s/^$1=//p" .env | tail -n 1; }
HOST="$(value APP_HOST)"
[[ -n "$HOST" ]] || { echo "APP_HOST di .env masih kosong" >&2; exit 1; }
case "$HOST" in app.alfathandr.tech | trade.alfathandr.tech) echo "APP_HOST tidak boleh $HOST, alamat itu masih dipakai Nyxholm" >&2; exit 1 ;; esac
for f in postgres_password kek app_database_url penyedia_database_url engines_token; do
  [[ -s "secrets/$f" ]] || { echo "secrets/$f belum ada. Jalankan scripts/siapkan.sh dulu" >&2; exit 1; }
done
PREV="$(value NYXTRADE_TAG)"

set_tag() {
  if grep -q '^NYXTRADE_TAG=' .env; then sed -i "s|^NYXTRADE_TAG=.*|NYXTRADE_TAG=$1|" .env; else printf '\nNYXTRADE_TAG=%s\n' "$1" >> .env; fi
}
up() { docker compose up -d --remove-orphans --wait --wait-timeout "${DEPLOY_TUNGGU:-180}"; }

# Pull dulu. Bila gagal, .env dan container yang sedang berjalan tidak berubah.
NYXTRADE_TAG="$TAG" docker compose pull --quiet
set_tag "$TAG"
if up; then
  echo "OK: $TAG berjalan"
  # Simpan lima image terakhir untuk kembali cepat. Image yang sedang dipakai tidak bisa terhapus.
  for c in nyxholm_desk_web nyxholm_desk_gateway nyxholm_desk_engine; do
    repo="$(docker inspect -f '{{.Config.Image}}' "$c")"; repo="${repo%:*}"
    docker image ls "$repo" --format '{{.Repository}}:{{.Tag}}' | tail -n +6 | xargs -r docker image rm >/dev/null 2>&1 || true
  done
else
  echo "GAGAL: $TAG tidak sehat. Log:" >&2
  docker compose logs --tail 40 >&2 || true
  if [[ -n "$PREV" && "$PREV" != "$TAG" ]]; then
    echo "kembali ke $PREV" >&2
    set_tag "$PREV"
    if up; then echo "kembali ke $PREV selesai" >&2; else echo "kembali ke $PREV JUGA gagal, periksa manual" >&2; fi
  fi
  exit 1
fi
