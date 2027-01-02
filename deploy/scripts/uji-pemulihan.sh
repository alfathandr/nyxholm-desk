#!/usr/bin/env bash
# Uji nyata cadangan dan pemulihan, tanpa Docker: dua server PostgreSQL sementara, gateway dan engine asli.
#   server A: skema dibuat dengan buat-skema.sh, gateway dan engine mengisi data, lalu dicadangkan
#   server B: kosong, dipulihkan dari cadangan, isinya dibandingkan, lalu dipakai lagi oleh gateway dan engine
# Butuh: PostgreSQL 16, go, age, rclone, dan apps/trading-engine/.venv
set -euo pipefail
akar="$(cd "$(dirname "$0")/../.." && pwd)"
export PATH="${PG_BIN:-/usr/lib/postgresql/16/bin}:$PATH"
kerja="$(mktemp -d /var/tmp/uji-pemulihan.XXXXXX)"
chmod 755 "$kerja"
sbg=(); if [[ $EUID -eq 0 ]]; then sbg=(runuser -u postgres --); fi

bersih() {
  for s in a b; do
    if [[ -d "$kerja/$s" ]]; then "${sbg[@]}" pg_ctl -D "$kerja/$s" -m immediate stop >/dev/null 2>&1 || true; fi
  done
  rm -rf "$kerja"
}
trap bersih EXIT
gagal() { echo "GAGAL: $*" >&2; exit 1; }

nyalakan() { # folder port
  install -d -m 700 "$kerja/$1"
  if [[ $EUID -eq 0 ]]; then chown postgres "$kerja/$1"; fi
  "${sbg[@]}" initdb -D "$kerja/$1" -U postgres --auth-local=trust --auth-host=scram-sha-256 --locale=C.UTF-8 >/dev/null
  "${sbg[@]}" pg_ctl -D "$kerja/$1" -l "$kerja/$1/log" -w \
    -o "-p $2 -c listen_addresses=127.0.0.1 -c unix_socket_directories=$kerja/$1 -c max_connections=60" start >/dev/null
}
pakai() { export PGHOST="$kerja/$1" PGPORT="$2" PG_JALANKAN="${sbg[*]} env PGHOST=$kerja/$1 PGPORT=$2"; }

isi_tabel() { # sidik jari setiap tabel di setiap skema
  $PG_JALANKAN psql -X -U postgres -d nyxholm -At <<'SQL'
SELECT format('SELECT %L, count(*), md5(coalesce(string_agg(t::text, E''\n'' ORDER BY t::text), '''')) FROM %I.%I t;',
              schemaname || '.' || tablename || ' milik ' || tableowner, schemaname, tablename)
FROM pg_tables WHERE (schemaname = 'app' AND tablename <> 'backups') OR schemaname LIKE 'engine\_%' ORDER BY 1 \gexec
SQL
}
gateway() { # berkas url; menyalakan gateway asli, meminta daftar engine seperti pengawas, lalu mematikannya
  env NYX_ENV=dev NYX_HTTP_ADDR=127.0.0.1:18081 NYX_APP_ORIGIN=http://localhost:3000 \
    NYX_KEK_FILE="$kerja/kek" NYX_DATABASE_URL_FILE="$1" \
    NYX_ENGINES_HOST=127.0.0.1 NYX_TRADING_EGRESS_PROXY_ADDR=127.0.0.1:18082 \
    NYX_ENGINES_DATABASE_URL_FILE="$RAHASIA_DIR/penyedia_database_url" NYX_ENGINES_TOKEN_FILE="$RAHASIA_DIR/engines_token" \
    "$kerja/gateway" >"$kerja/gateway.log" 2>&1 &
  local pid=$! ok=0
  for _ in $(seq 1 50); do
    if curl -fsS -o /dev/null http://127.0.0.1:18081/healthz 2>/dev/null; then ok=1; break; fi
    sleep 0.2
  done
  if [[ $ok = 1 ]]; then
    curl -fsS -X POST -H "Authorization: Bearer $(cat "$RAHASIA_DIR/engines_token")" -d '{}' \
      http://127.0.0.1:18082/internal/engines/sync > "$kerja/engines.json" || ok=0
  fi
  kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null || true
  [[ $ok = 1 ]] || { cat "$kerja/gateway.log" >&2; gagal "gateway tidak menyala"; }
}
berkas_engine() { # menulis URL database tiap engine dari jawaban gateway ke folder rahasia
  python3 - "$kerja/engines.json" "$RAHASIA_DIR" <<'PY'
import json, sys
for e in json.load(open(sys.argv[1]))["engines"]:
    open(f"{sys.argv[2]}/engine_{'admin' if e['ai'] else 'teman'}_database_url", "w").write(e["databaseUrl"])
PY
}
engine() { # berkas url, kode python yang memakai "store"
  (cd "$akar/apps/trading-engine" && .venv/bin/python - "$1" <<PY
import sys
from app.ledger.store import TradingStore
store = TradingStore(open(sys.argv[1]).read())
$2
PY
  )
}

(cd "$akar/apps/gateway" && go build -o "$kerja/gateway" ./cmd/gateway)
openssl rand -base64 32 > "$kerja/kek"
age-keygen -o "$kerja/kunci.txt" 2>/dev/null
export NYX_SKIP_CHOWN=1 RAHASIA_DIR="$kerja/rahasia" DB_HOST=127.0.0.1:15441
export CADANGAN_KUNCI CADANGAN_TUJUAN="$kerja/luar" CADANGAN_DIR="$kerja/cadangan"
CADANGAN_KUNCI="$(age-keygen -y "$kerja/kunci.txt")"

nyalakan a 15441; pakai a 15441
for s in app penyedia; do "$akar/deploy/scripts/buat-skema.sh" "$s"; done
"$akar/deploy/scripts/buat-skema.sh" app 2>&1 | grep -q "tidak diubah" || gagal "buat-skema tidak aman diulang"
gateway "$RAHASIA_DIR/app_database_url"
[[ "$(cat "$kerja/engines.json")" = '{"engines":[],"removed":[]}' ]] || gagal "engine ada sebelum ada pengguna"
psql -X -q "$(cat "$RAHASIA_DIR/app_database_url")" <<'SQL'
INSERT INTO users (id, email, name, role, password_hash, created_at) VALUES
  ('0000-a', 'pemilik@example.com', '', 'admin', '', 1), ('0000-b', 'teman@example.com', '', 'user', '', 2);
INSERT INTO exness_accounts (id, alias, account_id, sealed_api_key, sealed_api_secret, created_at, updated_at, user_id)
  VALUES ('x', 'Teman', '1001', '', '', 0, 0, '0000-b');
SQL
gateway "$RAHASIA_DIR/app_database_url"
berkas_engine
# Admin tanpa akun memakai engine atas namanya sendiri, selebihnya satu engine per akun Exness.
admin=engine_0000a; teman=engine_x
for s in engine_admin engine_teman; do
  engine "$RAHASIA_DIR/${s}_database_url" "
for i in range(50): store.append_audit('uji', {'i': i, 'teks': 'é \u20ac % \' \\\\\\\\ baris\nbaru', 'siapa': '$s'})
store.update_risk_limits(store.get_risk_limits().model_copy(update={'max_daily_loss_usd': '7.25'}))"
done

# Tiap pengguna hanya melihat skemanya sendiri, dan tidak bisa membuka database lain.
url="$(cat "$RAHASIA_DIR/engine_teman_database_url")"
for sql in "SELECT 1 FROM $admin.audit_ledger" "SELECT 1 FROM app.kv" "CREATE TABLE public.x ()" "CREATE SCHEMA x" "SET ROLE $admin"; do
  if psql -X -q "$url" -c "$sql" >/dev/null 2>&1; then gagal "engine_teman boleh: $sql"; fi
done
for sql in "SELECT 1 FROM $admin.audit_ledger" "SELECT 1 FROM app.users" "SET ROLE $admin"; do
  if psql -X -q "$(cat "$RAHASIA_DIR/penyedia_database_url")" -c "$sql" >/dev/null 2>&1; then gagal "penyedia boleh: $sql"; fi
done
psql -X -q "$url" -c "SELECT 1 FROM audit_ledger LIMIT 1" >/dev/null || gagal "engine_teman tidak bisa membaca skemanya"

"$akar/deploy/scripts/cadangkan.sh"
berkas="$(ls "$kerja"/luar/nyxholm-*.sql.gz.age)"
# Dicatat setelah selesai, jadi catatan ini tidak ikut di dalam cadangannya sendiri.
tercatat="$($PG_JALANKAN psql -X -U postgres -d nyxholm -Atc "SELECT bytes FROM app.backups WHERE finished_at > extract(epoch FROM now()) - 60")"
[[ "$tercatat" = "$(stat -c %s "$berkas")" ]] || gagal "waktu cadangan tidak tercatat: '$tercatat'"
if grep -aqE "CREATE|SCRAM|audit" "$berkas"; then gagal "isi cadangan terbaca"; fi
sebelum="$(isi_tabel)"
for t in app.schema_migrations "$admin.audit_ledger" "$teman.risk_limits"; do
  grep -qE "^$t milik ${t%%.*}\|[1-9]" <<<"$sebelum" || gagal "$t kosong atau tidak ikut dibandingkan"
done

# Cadangan yang gagal tidak boleh terlihat berhasil.
if PG_JALANKAN="false" CADANGAN_DIR="$kerja/rusak" "$akar/deploy/scripts/cadangkan.sh" 2>/dev/null; then gagal "pg_dump gagal tetapi skrip sukses"; fi
[[ -z "$(ls "$kerja/rusak")" ]] || gagal "berkas cadangan rusak tertinggal"
if "$akar/deploy/scripts/pulihkan.sh" "$berkas" "$kerja/kunci.txt" 2>/dev/null; then gagal "pemulihan menimpa database yang ada"; fi

# Server A hilang.
"${sbg[@]}" pg_ctl -D "$kerja/a" -m immediate stop >/dev/null
nyalakan b 15441; pakai b 15441
head -c "$(($(stat -c %s "$berkas") / 2))" "$berkas" > "$kerja/potong.age"
if "$akar/deploy/scripts/pulihkan.sh" "$kerja/potong.age" "$kerja/kunci.txt" 2>/dev/null; then gagal "cadangan terpotong diterima"; fi
SECONDS=0
"$akar/deploy/scripts/pulihkan.sh" "$berkas" "$kerja/kunci.txt"
echo "waktu pemulihan: ${SECONDS} detik"
diff <(echo "$sebelum") <(isi_tabel) || gagal "isi setelah pemulihan berbeda"

# Kata sandi lama tetap berlaku, rantai audit utuh, dan penomoran berlanjut.
cp "$kerja/engines.json" "$kerja/engines-lama.json"
gateway "$RAHASIA_DIR/app_database_url"
cmp "$kerja/engines-lama.json" "$kerja/engines.json" || gagal "port, token, atau URL engine berubah setelah pemulihan"
for s in engine_admin engine_teman; do
  engine "$RAHASIA_DIR/${s}_database_url" "
assert store.verify_audit_chain().valid
assert store.get_risk_limits().max_daily_loss_usd == '7.25'
n = len(store.list_audit_records())
assert store.append_audit('setelah.pulih', {}).seq == n + 1
assert {r.payload['siapa'] for r in store.list_audit_records() if r.event_type == 'uji'} == {'$s'}"
done
if psql -X -q "$(cat "$RAHASIA_DIR/engine_teman_database_url")" -c "SELECT 1 FROM $admin.audit_ledger" >/dev/null 2>&1; then
  gagal "batas antar pengguna hilang setelah pemulihan"
fi
echo "OK: $(wc -l <<<"$sebelum") tabel sama persis setelah pemulihan"
