#!/usr/bin/env bash
# Dijalankan di VPS (oleh workflow deploy atau manual): ./scripts/deploy.sh sha-<commit>
# Alur: pull -> up -> tunggu sehat -> kembali otomatis ke tag sebelumnya bila gagal.
# Hanya menyentuh stack nyxholm-desk. Service yang image-nya tidak berubah tidak dinyalakan ulang, jadi perubahan
# tampilan saja tidak menghentikan bot. Bila engine ikut berubah, bot berhenti sebentar. Stop loss tetap ada di Exness.
# PostgreSQL tidak pernah ikut diperbarui di sini. Lihat docs/deploy.md bagian 10.
set -euo pipefail
cd "$(dirname "$0")/.."

TAG="${1:?pakai: scripts/deploy.sh <tag>, misalnya sha-<commit> atau latest}"
[[ "$TAG" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || { echo "tag tidak valid: $TAG" >&2; exit 1; }
[[ -f .env ]] || { echo ".env tidak ada di $PWD (salin dari .env.example, lalu isi APP_HOST)" >&2; exit 1; }
value() { sed -n "s/^$1=//p" .env | tail -n 1; }
HOST="$(value APP_HOST)"
[[ -n "$HOST" ]] || { echo "APP_HOST di .env masih kosong" >&2; exit 1; }
case "$HOST" in app.alfathandr.tech) echo "APP_HOST tidak boleh $HOST, alamat itu masih dipakai Nyxholm" >&2; exit 1 ;; esac
for f in postgres_password kek app_database_url penyedia_database_url engines_token; do
  [[ -s "secrets/$f" ]] || { echo "secrets/$f belum ada. Jalankan scripts/siapkan.sh dulu" >&2; exit 1; }
done

LAYANAN=(web gateway engine)
set_value() {
  if grep -q "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else printf '\n%s=%s\n' "$1" "$2" >> .env; fi
}
set_tags() { # tag, lalu tag web, gateway, dan engine
  set_value NYXTRADE_TAG "$1"; set_value WEB_TAG "$2"; set_value GATEWAY_TAG "$3"; set_value ENGINE_TAG "$4"
}
up() { docker compose up -d --remove-orphans --wait --wait-timeout "${DEPLOY_TUNGGU:-180}"; }
berjalan() { docker inspect -f "$2" "nyxholm_desk_$1" 2>/dev/null || true; }

PREV="$(value NYXTRADE_TAG)"
LAMA=("$PREV" "$(value WEB_TAG)" "$(value GATEWAY_TAG)" "$(value ENGINE_TAG)")

# Pull dulu. Bila gagal, .env dan container yang sedang berjalan tidak berubah.
NYXTRADE_TAG="$TAG" WEB_TAG="$TAG" GATEWAY_TAG="$TAG" ENGINE_TAG="$TAG" \
  docker compose pull --quiet desk-web desk-gateway desk-engine

BARU=("$TAG") ganti=() tetap=()
for s in "${LAYANAN[@]}"; do
  image="$(berjalan "$s" '{{.Config.Image}}')"; tag="$TAG"
  if [[ -n "$image" && "$(berjalan "$s" '{{.Image}}')" = "$(docker image inspect -f '{{.Id}}' "${image%:*}:$TAG" 2>/dev/null)" ]]; then
    tag="${image##*:}"; tetap+=("$s")
  else
    ganti+=("$s")
  fi
  BARU+=("$tag")
done
echo "diganti: ${ganti[*]:-tidak ada}. Isinya sama: ${tetap[*]:-tidak ada}"

set_tags "${BARU[@]}"
if up; then
  echo "OK: $TAG berjalan"
  # Simpan lima image terakhir untuk kembali cepat. Tag yang sedang dipakai dilewati: bila image-nya punya tag lain,
  # Docker akan melepas tag itu walaupun containernya berjalan.
  for s in "${LAYANAN[@]}"; do
    image="$(berjalan "$s" '{{.Config.Image}}')"
    docker image ls "${image%:*}" --format '{{.Repository}}:{{.Tag}}' | tail -n +6 | grep -vxF "$image" |
      xargs -r docker image rm >/dev/null 2>&1 || true
  done
else
  echo "GAGAL: $TAG tidak sehat. Log:" >&2
  docker compose logs --tail 40 >&2 || true
  if [[ -n "$PREV" && "$PREV" != "$TAG" ]]; then
    echo "kembali ke $PREV" >&2
    set_tags "${LAMA[@]}"
    if up; then echo "kembali ke $PREV selesai" >&2; else echo "kembali ke $PREV JUGA gagal, periksa manual" >&2; fi
  fi
  exit 1
fi
