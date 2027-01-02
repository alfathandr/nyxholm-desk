#!/usr/bin/env bash
# Kabar ke pemantau di luar VPS. Dijalankan cron tiap menit.
#   semua baik        memanggil PANTAU_URL
#   ada masalah       memanggil PANTAU_URL/fail, setelah dua kali berturut-turut, supaya deploy tidak dianggap gangguan
#   VPS mati          tidak ada kabar, dan pemantaunya sendiri yang memberi tahu
# Yang dikirim hanya jenis masalahnya, tanpa nama pengguna, nomor akun, atau saldo.
# Tanpa PANTAU_URL hasilnya hanya dicetak. Keluar dengan kode 1 bila ada masalah.
#
# PANTAU_URL       dibaca dari .env bila tidak diberikan lewat lingkungan
# ENGINE_DIAM      detik tanpa jawaban sampai sebuah engine dianggap bermasalah (bawaan 180)
# CADANGAN_JAM     umur cadangan terlama dalam jam (bawaan 26). Hanya diperiksa bila CADANGAN_TUJUAN terisi
# DISK_PERSEN      isi disk tertinggi (bawaan 90)
set -euo pipefail
cd "$(dirname "$0")/.."
exec 9>.detak.kunci
flock -n 9 || exit 0
value() { if [[ -f .env ]]; then sed -n "s/^$1=//p" .env | tail -n 1; fi; }
PANTAU_URL="${PANTAU_URL:-$(value PANTAU_URL)}"
masalah=()

for s in db gateway engine web; do
  keadaan="$(timeout 10 docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "nyxholm_desk_$s" 2>/dev/null || echo 'tidak ada')"
  case "$keadaan" in "running healthy" | "running starting" | "running ") ;; *) masalah+=("container $s: $keadaan") ;; esac
done

# Ditulis pengawas engine setiap beberapa detik: id, keadaan, dan detik sejak engine terakhir menjawab.
if isi="$(timeout 15 docker compose exec -T desk-engine cat /data/.supervisor </dev/null 2>/dev/null)"; then
  diam="$(awk -v batas="${ENGINE_DIAM:-180}" '$2 != "no_memory" && $3 > batas' <<<"$isi" | wc -l)"
  memori="$(awk '$2 == "no_memory"' <<<"$isi" | wc -l)"
  if [[ $diam -gt 0 ]]; then masalah+=("engine tidak menjawab: $diam"); fi
  if [[ $memori -gt 0 ]]; then masalah+=("engine tidak menyala karena memori habis: $memori"); fi
else
  masalah+=("keadaan engine tidak terbaca")
fi

if [[ -n "$(value CADANGAN_TUJUAN)" ]]; then
  jam="$(timeout 15 docker compose exec -T desk-db psql -X -U postgres -d nyxholm -Atc \
    "SELECT floor((extract(epoch FROM now()) - max(finished_at)) / 3600) FROM app.backups" </dev/null 2>/dev/null || echo gagal)"
  case "$jam" in
    gagal) masalah+=("umur cadangan tidak terbaca") ;;
    "") masalah+=("belum ada cadangan yang tercatat") ;;
    *) if [[ $jam -ge ${CADANGAN_JAM:-26} ]]; then masalah+=("cadangan terakhir $jam jam lalu"); fi ;;
  esac
fi

disk="$(df -P . | awk 'NR == 2 { sub("%", "", $5); print $5 }')"
if [[ $disk -ge ${DISK_PERSEN:-90} ]]; then masalah+=("disk terisi $disk%"); fi

kirim() { # akhiran alamat, isi
  [[ -n "$PANTAU_URL" ]] || return 0
  # Alamatnya lewat stdin, supaya tidak terlihat di daftar proses.
  printf 'url = "%s%s"\n' "${PANTAU_URL%/}" "$1" |
    curl -fsS -o /dev/null --max-time 10 --retry 2 --data-raw "$2" --config - || echo "pemantau tidak bisa dihubungi" >&2
}
if [[ ${#masalah[@]} -eq 0 ]]; then
  rm -f .detak.gagal
  kirim "" "baik"
  exit 0
fi
teks="$(printf '%s\n' "${masalah[@]}")"
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) ${teks//$'\n'/; }" >&2
if [[ -e .detak.gagal ]]; then kirim /fail "$teks"; else : > .detak.gagal; fi
exit 1
