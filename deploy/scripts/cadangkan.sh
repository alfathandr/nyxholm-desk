#!/usr/bin/env bash
# Mencadangkan seluruh database (pengguna, skema, isi) menjadi satu berkas terenkripsi, lalu menyalinnya ke luar VPS.
# Yang ada di VPS hanya kunci publik, jadi berkas cadangan tidak bisa dibuka dari VPS. Kunci privat disimpan pemilik.
# Dijalankan setiap hari lewat cron. Gagal di langkah mana pun membuat skrip keluar dengan kode bukan nol.
#
# Kedua nilai wajib di bawah dibaca dari .env bila tidak diberikan lewat lingkungan.
#
# CADANGAN_KUNCI   kunci publik age, diawali age1 (wajib)
# CADANGAN_TUJUAN  tujuan rclone di luar VPS, misalnya r2:nyxholm-cadangan (wajib)
# CADANGAN_DIR     folder lokal (bawaan: deploy/cadangan), disimpan 7 hari. Di tujuan 30 hari
# PG_JALANKAN      cara menjalankan pg_dump (bawaan: docker compose exec -T desk-db)
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
value() { if [[ -f .env ]]; then sed -n "s/^$1=//p" .env | tail -n 1; fi; }
CADANGAN_KUNCI="${CADANGAN_KUNCI:-$(value CADANGAN_KUNCI)}"
CADANGAN_TUJUAN="${CADANGAN_TUJUAN:-$(value CADANGAN_TUJUAN)}"
: "${CADANGAN_KUNCI:?isi dengan kunci publik age}" "${CADANGAN_TUJUAN:?isi dengan tujuan rclone}"
[[ "$CADANGAN_KUNCI" == age1* ]] || { echo "CADANGAN_KUNCI harus kunci publik (age1...)" >&2; exit 2; }
PG="${PG_JALANKAN-docker compose exec -T desk-db}"
dir="${CADANGAN_DIR:-cadangan}"
mkdir -p "$dir"
berkas="$dir/nyxholm-$(date -u +%Y%m%dT%H%M%SZ).sql.gz.age"
trap 'rm -f "$berkas.sebagian"' EXIT

isi() {
  # Pengguna beserta hash kata sandinya, kecuali superuser yang selalu dibuat oleh server baru.
  # shellcheck disable=SC2086
  $PG pg_dumpall -U postgres --roles-only </dev/null | sed -E '/^(CREATE|ALTER) ROLE postgres[ ;]/d'
  # shellcheck disable=SC2086
  $PG pg_dump -U postgres --create nyxholm </dev/null
}
isi | gzip | age -r "$CADANGAN_KUNCI" > "$berkas.sebagian"
mv "$berkas.sebagian" "$berkas"
rclone copyto "$berkas" "$CADANGAN_TUJUAN/$(basename "$berkas")"
rclone check -q "$dir" "$CADANGAN_TUJUAN" --one-way --include "$(basename "$berkas")"
find "$dir" -name 'nyxholm-*.sql.gz.age' -mtime +7 -delete
rclone delete "$CADANGAN_TUJUAN" --min-age 30d --include 'nyxholm-*.sql.gz.age'
# Dibaca halaman kesehatan admin dan detak.sh. Cadangannya sudah aman, jadi gagal mencatat tidak menggagalkan skrip.
# shellcheck disable=SC2086
$PG psql -X -q -U postgres -d nyxholm -v ON_ERROR_STOP=1 -c "INSERT INTO app.backups (finished_at, bytes)
  VALUES ($(date +%s), $(stat -c %s "$berkas")) ON CONFLICT (finished_at) DO NOTHING" </dev/null ||
  echo "peringatan: cadangan berhasil, tetapi waktunya tidak tercatat di database" >&2
echo "cadangan: $berkas ($(stat -c %s "$berkas") byte), tersalin ke $CADANGAN_TUJUAN" >&2
