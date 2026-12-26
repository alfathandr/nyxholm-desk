#!/usr/bin/env bash
# Mencatat memori tiap container dan sisa memori server ke ukuran.csv. Dijalankan cron tiap 5 menit selama masa uji.
#
#   ./scripts/ukur.sh           catat satu baris per container
#   ./scripts/ukur.sh ringkas   terendah, rata-rata, dan tertinggi dari semua catatan, dalam MiB
set -euo pipefail
cd "$(dirname "$0")/.."
berkas="${UKURAN:-ukuran.csv}"

if [[ "${1:-}" = ringkas ]]; then
  [[ -s "$berkas" ]] || { echo "belum ada catatan di $PWD/$berkas" >&2; exit 1; }
  echo "dari $(head -n 1 "$berkas" | cut -d, -f1) sampai $(tail -n 1 "$berkas" | cut -d, -f1)"
  awk -F, '{ n[$2]++; s[$2] += $3; if (!($2 in lo) || $3 < lo[$2]) lo[$2] = $3; if ($3 > hi[$2]) hi[$2] = $3 }
    END { for (k in n) printf "%-24s terendah %6.0f  rata-rata %6.0f  tertinggi %6.0f  (%d catatan)\n", k, lo[k], s[k] / n[k], hi[k], n[k] }' "$berkas" | sort
  exit 0
fi

waktu="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
mapfile -t nama < <(docker ps --filter label=com.docker.compose.project=nyxholm-desk --format '{{.Names}}' | sort)
[[ ${#nama[@]} -gt 0 ]] || { echo "stack nyxholm-desk tidak berjalan" >&2; exit 1; }
{
  docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' "${nama[@]}" | awk -v w="$waktu" '
    { v = $2; f = 1; if (v ~ /GiB$/) f = 1024; else if (v ~ /KiB$/) f = 1 / 1024; else if (v ~ /[0-9]B$/) f = 1 / 1048576
      sub(/[A-Za-z]+$/, "", v); printf "%s,%s,%.1f\n", w, $1, v * f }'
  awk -v w="$waktu" '/^MemAvailable:/ { printf "%s,server_tersedia,%.1f\n", w, $2 / 1024 }' /proc/meminfo
} >> "$berkas"
