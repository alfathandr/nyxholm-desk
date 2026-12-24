# Status

Diperbarui: 24 Desember 2026.

| Fase | Isi | Status |
|---|---|---|
| 0 | Pemeriksaan, pemetaan, dokumen | Selesai |
| 1 | Fondasi: kerangka, token, komponen, klien API, mock | Selesai |
| 2 | Login dan sesi | Selesai dikerjakan, menunggu konfirmasi pemilik |
| 3 | Semua layar, baca saja | Belum mulai |
| 4 | Aksi, hanya `demo_sim` | Belum mulai |
| 5 | PWA | Belum mulai |
| 6 | Tamu dan berbagi gambar | Belum mulai |
| 7 | Siap rilis | Belum mulai |

## Lingkungan sesi

| Alat | Versi atau keadaan |
|---|---|
| Node | 22.24.0 |
| pnpm | 10.28.0 |
| Go | 1.27.5 |
| Python | 3.13.18, dengan `uv` |
| Docker | Daemon 29.10.2, berhasil dinyalakan manual dengan `dockerd`. Build image belum dicoba |
| Chromium | Terpasang di `/opt/pw-browsers`, dipakai lewat Playwright |
| Jaringan | `app.alfathandr.tech` sekarang ada di daftar host yang diizinkan. `GET /v1/public/trading/chart` dipanggil sekali pada 24 Desember 2026: aktif, 300 candle, bentuknya sesuai kontrak |

Versi utama yang disamakan dengan web lama: Next 16.4.6, React 19.3.1, TypeScript 6.0.3, Vitest 5.1.0, Playwright 1.65.1, `lightweight-charts` 5.4, `@tabler/icons-react` 3.52.0.

## Keputusan

| No | Keputusan | Alasan |
|---|---|---|
| K1 | Satu host dengan path sendiri | `integrasi.md` bagian 1 |
| K2 | Chat AI dipakai apa adanya, termasuk eksekusi order di akun `real` | Keputusan pemilik, 24 Desember 2026. Aturannya ada di backend |
| K3 | Teks kill switch di desain diganti | Kill switch menutup posisi, `integrasi.md` bagian 5 nomor 4 |
| K4 | `QuickOrder` ditambah baris Stop Loss | Backend mewajibkan SL, desain tidak menampilkannya |
| K5 | Bias, keyakinan, tren, dan dampak kalender disembunyikan | Tidak dikirim backend |
| K7 | Frontend menyesuaikan backend dan desain. Tidak ada fitur tambahan | Keputusan pemilik, 24 Desember 2026 |
| K8 | Galeri memakai pratinjau di `docs/desain` dengan bundel TSX, bukan rute aplikasi | Data pembandingnya sama persis, dan kode galeri tidak bisa ikut ke produksi |
| K6 | `buka-di-sini.html` dari zip tidak disalin | Tidak ada di daftar folder yang diminta |

## Menunggu jawaban pemilik

| No | Pertanyaan | Rekomendasi | Dipakai sampai dijawab |
|---|---|---|---|
| 1 | Path aplikasi | `/nyxtrade` | `/nyxtrade`, disimpan di satu konstanta |
| 2 | Buy dan Sell cepat pada akun `real`: langsung, tekan-tahan, atau dialog | Tekan-tahan | Tekan-tahan |
| 3 | Ikon PWA berupa huruf "N" dari wordmark | Boleh | Belum dibuat (Fase 5) |
| 4 | Halaman tamu dirilis dulu dengan data yang ada, atau menunggu backend | Rilis dulu: satu instrumen aktif, tanpa lot, PnL, nama bot, dan chat | Belum dikerjakan (Fase 6) |
| 5 | Tombol "Stop bot": kill switch, atau hanya menghentikan bot | Dua pilihan di dialog: "Hentikan bot" (`pause-all` dan `autopilot/stop`, posisi tetap terbuka) dan "Kill switch" (semua posisi ditutup) | Nonaktif sampai Fase 4 |
| 6 | Letak tombol Keluar, karena desain tidak memilikinya | Di menu pemilih akun | Sementara di halaman setelah masuk |

## Belum diuji

- Trading di gateway dan engine asli. Gateway e2e hanya membuktikan login dan sesi.
- Login di `app.alfathandr.tech` di balik Cloudflare Access sungguhan. Pengalihannya baru disimulasikan.
- Passkey di perangkat fisik. Pengujian memakai authenticator virtual Chromium.
- Service worker lama saat offline di `/nyxtrade` (Fase 5). Saat online, dua aplikasi sudah diuji berdampingan dengan service worker lama aktif.

## Perintah

| Perintah | Kegunaan |
|---|---|
| `pnpm lint`, `pnpm typecheck`, `pnpm test`, `pnpm build` | Pemeriksaan wajib |
| `pnpm e2e --trace off` | Setelah `pnpm build`. Banding piksel komponen dan layar dengan desain, interaksi, login dengan mock, axe |
| `NYX_GATEWAY_BIN=... NYX_LAMA_DIR=... pnpm e2e --trace off` | Login dan sesi ke gateway asli bersama web lama. Cara membangunnya di bawah |
| `pnpm galeri` | Galeri TSX di `/galeri.html`, desain asli di `/asli/galeri.html`, port 4400 |
| `pnpm mock` | Mock API di port 4401, skenario di `tests/mock/server.ts` |
| `NYX_GATEWAY_URL=http://127.0.0.1:4401 pnpm dev` | Aplikasi dengan mock, dibuka lewat `localhost`. Host selain localhost ditolak |

## Menguji ke gateway asli

Semua keluaran build berada di luar clone repo lama. `KERJA` adalah folder kosong di luar kedua repo.

```bash
cd <clone nyxholm>/apps/gateway && go build -mod=readonly -tags e2e -o "$KERJA/gateway-e2e" ./cmd/e2e
```

```bash
mkdir "$KERJA/lama" && git -C <clone nyxholm> archive HEAD | tar -x -C "$KERJA/lama" && cd "$KERJA/lama" && pnpm install --frozen-lockfile && pnpm --dir apps/web build
```

```bash
pnpm build && NYX_GATEWAY_BIN="$KERJA/gateway-e2e" NYX_LAMA_DIR="$KERJA/lama/apps/web" pnpm e2e --trace off
```

`scripts/satu-origin.mjs` menjalankan ketiganya di `http://localhost:3100` dengan pembagian path seperti Traefik.

## Sisa kerja berikutnya (Fase 3)

1. Semua layar desain dengan data REST dan WebSocket, tombol aksi nonaktif.
2. Keadaan kosong, memuat, dan gagal di tiap panel, serta putus-sambung WebSocket.
3. Coba gateway dan engine asli mode `demo_sim` untuk mencocokkan kontrak trading.
4. Dockerfile, compose Traefik, `docs/deploy.md` awal, dan daftar uji untuk pemilik.
