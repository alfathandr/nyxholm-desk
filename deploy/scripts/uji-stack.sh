#!/usr/bin/env bash
# Uji nyata berkas deploy: seluruh stack di belakang Traefik, dengan skrip yang sama seperti di VPS.
# Memeriksa akses hanya dari Cloudflare, login lewat HTTPS, engine, batas jaringan, cadangan, pemulihan, dan rollback.
# Butuh Docker, age, rclone, curl, python3, dan tiga image: uji-web, uji-gateway, uji-trading-engine.
# Memakai nama container dan volume yang sama dengan produksi, jadi menolak berjalan bila salah satunya sudah ada.
set -euo pipefail
akar="$(cd "$(dirname "$0")/../.." && pwd)"
PORT=18443 REG=127.0.0.1:15000 HOST=trade-uji.example.test

[[ -z "$(docker ps -aq --filter name=nyxholm)" && -z "$(docker volume ls -q --filter name=nyxholm)" ]] ||
  { echo "ada container atau volume Nyxholm di mesin ini, uji dibatalkan" >&2; exit 1; }
! docker network inspect proxy_net >/dev/null 2>&1 || { echo "jaringan proxy_net sudah ada, uji dibatalkan" >&2; exit 1; }

kerja="$(mktemp -d)"
cp -r "$akar/deploy" "$kerja/deploy"
rm -rf "$kerja/deploy/secrets" "$kerja/deploy/cadangan" "$kerja/deploy/.env"
cd "$kerja/deploy"
bersih() {
  NYXTRADE_TAG=x docker compose down -v --remove-orphans --timeout 5 >/dev/null 2>&1 || true
  docker rm -f nyxdesk_uji_traefik nyxdesk_uji_registry >/dev/null 2>&1 || true
  docker network rm proxy_net >/dev/null 2>&1 || true
  if [[ $EUID -eq 0 ]]; then rm -rf "$kerja"; else sudo rm -rf "$kerja"; fi
}
trap bersih EXIT
gagal() { echo "GAGAL: $*" >&2; docker compose logs --tail 30 >&2 || true; docker logs --tail 20 nyxdesk_uji_traefik >&2 || true; exit 1; }
langkah() { echo "== $* (${SECONDS} detik)"; }
sama() { [[ "$2" = "$3" ]] || gagal "$1: dapat '$2', seharusnya '$3'"; }
web() { curl -sk --noproxy '*' --max-time 10 --resolve "$HOST:$PORT:127.0.0.1" "$@"; }
status() { web -o /dev/null -w '%{http_code}' "$@"; }
tunggu() { # keterangan nilai perintah...
  local ada=""
  for _ in $(seq 1 60); do ada="$("${@:3}" 2>/dev/null || true)"; [[ "$ada" = "$2" ]] && return 0; sleep 1; done
  gagal "$1: dapat '$ada', seharusnya '$2'"
}

langkah "Traefik dan registry"
docker network create proxy_net >/dev/null
docker run -d --name nyxdesk_uji_registry -p "$REG:5000" registry:2 >/dev/null
docker run -d --name nyxdesk_uji_traefik --network proxy_net -p "127.0.0.1:$PORT:443" \
  -v /var/run/docker.sock:/var/run/docker.sock:ro traefik:v3.6 \
  --providers.docker=true --providers.docker.exposedbydefault=false --entrypoints.websecure.address=:443 \
  --certificatesresolvers.myresolver.acme.caserver=https://127.0.0.1:1/ --certificatesresolvers.myresolver.acme.tlschallenge=true \
  --certificatesresolvers.myresolver.acme.storage=/acme.json >/dev/null
# "rusak" berbeda hanya pada gateway, yang langsung mati saat dinyalakan.
printf 'FROM busybox:1.37\nENTRYPOINT ["false"]\n' | docker build -q -t uji-gateway-rusak - >/dev/null
tunggu registry 200 curl -s --noproxy '*' -o /dev/null -w '%{http_code}' "http://$REG/v2/"
for n in web gateway trading-engine; do
  for t in baik rusak; do
    asal="uji-$n"; if [[ $n-$t = gateway-rusak ]]; then asal=uji-gateway-rusak; fi
    docker tag "$asal" "$REG/nyxholm-desk-$n:$t"
    docker push -q "$REG/nyxholm-desk-$n:$t" >/dev/null
  done
done

langkah "siapkan.sh"
age-keygen -o "$kerja/kunci.txt" 2>/dev/null
sed -e "s|^APP_HOST=.*|APP_HOST=$HOST|" -e "s|^CADANGAN_KUNCI=.*|CADANGAN_KUNCI=$(age-keygen -y "$kerja/kunci.txt")|" \
  -e "s|^CADANGAN_TUJUAN=.*|CADANGAN_TUJUAN=$kerja/luar|" .env.example > .env
echo "NYXDESK_REGISTRY=$REG" >> .env
if ./scripts/deploy.sh baik 2>/dev/null; then gagal "deploy.sh berjalan sebelum siapkan.sh"; fi
./scripts/siapkan.sh
sidik() { find secrets -type f -printf '%f %U %m %T@\n' | sort; }
awal="$(sidik)"
./scripts/siapkan.sh 2>/dev/null
sama "siapkan.sh diulang" "$(sidik)" "$awal"
sama "izin rahasia" "$(cut -d' ' -f1-3 <<<"$awal" | tr '\n' ',')" \
  "app_database_url 65532 400,engines_token 65532 400,kek 65532 400,penyedia_database_url 65532 400,postgres_password 999 400,"

langkah "deploy.sh"
for h in app trade; do
  sed -i "s|^APP_HOST=.*|APP_HOST=$h.alfathandr.tech|" .env
  if ./scripts/deploy.sh baik 2>/dev/null; then gagal "deploy.sh menerima $h.alfathandr.tech"; fi
done
sed -i "s|^APP_HOST=.*|APP_HOST=$HOST|" .env
./scripts/deploy.sh baik

langkah "akses hanya dari Cloudflare"
tunggu "halaman dari alamat bukan Cloudflare" 403 status "https://$HOST:$PORT/login"
sama "API dari alamat bukan Cloudflare" "$(status "https://$HOST:$PORT/v1/auth/session")" 403
# Mulai dari sini mesin ini berperan sebagai Cloudflare.
echo "CLOUDFLARE_IPS=$(docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' proxy_net)/32" >> .env
./scripts/deploy.sh baik
tunggu halaman 200 status "https://$HOST:$PORT/login"
# Traefik memasukkan rute gateway sendiri, beberapa saat setelah container sehat.
tunggu "API tanpa login" 401 status "https://$HOST:$PORT/v1/users"

langkah "login lewat HTTPS"
sandi="uji-$(openssl rand -hex 12)"
docker compose exec -T desk-gateway /gateway admin pemilik@example.com Pemilik <<<"$sandi"
masuk() { # origin; menulis token ke $kerja/token
  web -o "$kerja/masuk.json" -w '%{http_code}' -c "$kerja/kuki" -H "Origin: $1" -H 'Content-Type: application/json' \
    -H 'CF-Connecting-IP: 192.0.2.9' -d "{\"email\":\"pemilik@example.com\",\"password\":\"$sandi\"}" "https://$HOST:$PORT/v1/auth/login"
}
sama "login dari situs lain" "$(masuk https://jahat.example)" 403
# Browser mengirim Origin tanpa port 443, sama seperti di produksi.
sama login "$(masuk "https://$HOST")" 200
token="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["accessToken"])' "$kerja/masuk.json")"
grep -qE "^#HttpOnly_$HOST"$'\t'"FALSE"$'\t'"/v1/auth"$'\t'"TRUE" "$kerja/kuki" || gagal "kuki sesi bukan HttpOnly, Secure, dan khusus host ini"
api() { web -H "Authorization: Bearer $token" "https://$HOST:$PORT/v1$1"; }

langkah "engine"
docker compose exec -T desk-db psql -X -q -U postgres -d nyxholm -v ON_ERROR_STOP=1 >/dev/null <<'SQL'
INSERT INTO app.exness_accounts (id, alias, account_id, sealed_api_key, sealed_api_secret, created_at, updated_at, user_id)
SELECT 'x', 'Uji', '1001', '', '', 0, 0, id FROM app.users;
SQL
keadaan() { api /users/trading | python3 -c 'import json,sys; print(json.load(sys.stdin)["items"][0]["engineState"])'; }
tunggu engine running keadaan
alamat_exness() { docker compose exec -T desk-engine python -c '
import glob
print(*{v.split("=", 1)[1] for p in glob.glob("/proc/[0-9]*/environ") for v in open(p).read().split("\0")
        if v.startswith("EXN_DISCOVERY_BASE_URL=") and "NYX_ENGINE_TOKEN=" in open(p).read()})'; }
sama "alamat Exness di proses engine" "$(alamat_exness)" https://api.exness.com
docker compose exec -T desk-engine python - <<'PY' || gagal "engine bisa keluar tanpa lewat gateway"
import socket, sys
try:
    socket.create_connection(("1.1.1.1", 443), 3)
except OSError:
    sys.exit(0)
sys.exit(1)
PY
if docker run --rm --network proxy_net busybox:1.37 nc -w 3 nyxholm_desk_db 5432 </dev/null 2>/dev/null; then gagal "database terjangkau dari proxy_net"; fi
if docker run --rm --network proxy_net busybox:1.37 nslookup gateway >/dev/null 2>&1; then gagal "nama gateway terpakai di proxy_net"; fi
# Belum ada akun Exness sungguhan, jadi yang diperiksa hanya bahwa alatnya menemukan engine.
docker compose exec -T desk-engine python -m app.cocokkan | tee "$kerja/cocok.txt" || true
grep -q '^engine ' "$kerja/cocok.txt" || gagal "cocokkan tidak menemukan engine"
./scripts/ukur.sh; ./scripts/ukur.sh; ./scripts/ukur.sh ringkas

langkah "rollback"
if DEPLOY_TUNGGU=60 ./scripts/deploy.sh rusak >"$kerja/rusak.log" 2>&1; then gagal "deploy rusak dianggap berhasil"; fi
grep -q "kembali ke baik selesai" "$kerja/rusak.log" || { cat "$kerja/rusak.log"; gagal "tidak kembali ke versi lama"; }
sama "tag setelah rollback" "$(sed -n 's/^NYXTRADE_TAG=//p' .env)" baik
tunggu "halaman setelah rollback" 200 status "https://$HOST:$PORT/login"

langkah "cadangan dan pemulihan"
./scripts/cadangkan.sh
docker compose down --timeout 20 >/dev/null 2>&1
docker volume rm nyxholm_desk_db nyxholm_desk_engine >/dev/null
cp secrets/kek "$kerja/kek" 2>/dev/null || sudo cp secrets/kek "$kerja/kek"
rm -f secrets/postgres_password
./scripts/siapkan.sh rahasia
./scripts/pulihkan.sh "$(ls "$kerja"/luar/nyxholm-*.sql.gz.age)" "$kerja/kunci.txt"
./scripts/deploy.sh baik
tunggu "login setelah pemulihan" 200 masuk "https://$HOST"
token="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["accessToken"])' "$kerja/masuk.json")"
tunggu "engine setelah pemulihan" running keadaan
docker compose down --timeout 20 >/dev/null 2>&1; docker volume create nyxholm_desk_db >/dev/null
mv -f secrets/kek "$kerja/kek-lama"
if ./scripts/siapkan.sh 2>/dev/null; then gagal "siapkan.sh membuat KEK baru untuk database lama"; fi
langkah "OK"
