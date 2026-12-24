# Status

Diperbarui: 24 Desember 2026.

| Fase | Isi | Status |
|---|---|---|
| 0 | Pemeriksaan, pemetaan, dokumen | Selesai |
| 1 | Fondasi: kerangka, token, komponen, klien API, mock | Selesai |
| 2 | Login dan sesi | Selesai |
| 3 | Semua layar, baca saja | Selesai |
| 4 | Aksi di akun `real` dan `demo_sim` | Selesai dikerjakan, menunggu konfirmasi dan daftar uji pemilik di `deploy.md` |
| 5 | PWA | Belum mulai |
| 6 | Tamu dan berbagi gambar | Tamu menunggu backend (K14). Berbagi gambar belum mulai |
| 7 | Siap rilis | Belum mulai |

## Lingkungan sesi

| Alat | Versi atau keadaan |
|---|---|
| Node | 22.24.0 |
| pnpm | 10.28.0 |
| Go | 1.27.5 |
| Python | 3.13.18, dengan `uv` |
| Docker | Daemon 29.10.2, berhasil dinyalakan manual dengan `dockerd`. Image berhasil dibangun dan dijalankan |
| Chromium | Terpasang di `/opt/pw-browsers`, dipakai lewat Playwright |
| Jaringan | `app.alfathandr.tech` sekarang ada di daftar host yang diizinkan. `GET /v1/public/trading/chart` dipanggil sekali pada 24 Desember 2026: aktif, 300 candle, bentuknya sesuai kontrak |

Versi utama yang disamakan dengan web lama: Next 16.4.6, React 19.3.1, TypeScript 6.0.3, Vitest 5.1.0, Playwright 1.65.1, `lightweight-charts` 5.4, `@tabler/icons-react` 3.52.0.

## Keputusan

| No | Keputusan | Alasan |
|---|---|---|
| K1 | Aplikasi di root, tanpa `/nyxtrade` | Keputusan pemilik, 24 Desember 2026. Path diatur saat build lewat `NYXTRADE_BASE_PATH`, bawaannya kosong. Host yang dipakai masih harus dipilih, lihat di bawah |
| K2 | Chat AI dipakai apa adanya, termasuk eksekusi order di akun `real` | Keputusan pemilik, 24 Desember 2026. Aturannya ada di backend |
| K3 | Teks kill switch di desain diganti | Kill switch menutup posisi, `integrasi.md` bagian 5 nomor 4 |
| K4 | `QuickOrder` ditambah baris Stop Loss | Backend mewajibkan SL, desain tidak menampilkannya |
| K5 | Bias, keyakinan, tren, dan dampak kalender disembunyikan | Tidak dikirim backend |
| K7 | Frontend menyesuaikan backend dan desain. Tidak ada fitur tambahan | Keputusan pemilik, 24 Desember 2026 |
| K8 | Galeri memakai pratinjau di `docs/desain` dengan bundel TSX, bukan rute aplikasi | Data pembandingnya sama persis, dan kode galeri tidak bisa ikut ke produksi |
| K9 | Log penutupan posisi di `recentLogs` (`providerLabel: system`, `status: ok`) tidak tampil sebagai keputusan AI | Engine mencatatnya untuk semua posisi, termasuk yang ditutup manual |
| K10 | Akun `real` dan `demo_sim` sama-sama berfungsi penuh | Keputusan pemilik, 24 Desember 2026 |
| K11 | Buy dan Sell cepat langsung terkirim saat ditekan, juga di akun `real` | Keputusan pemilik. SL dan TP terlihat di bawah tombol sebelum ditekan |
| K12 | Ikon PWA: tulisan "Nyxholm" putih di latar gelap bergradien, dari desain | Keputusan pemilik. Dikerjakan di Fase 5 |
| K13 | "Stop bot" di rail dan "Hentikan semua bot" membuka dialog "Hentikan bot" berisi "Hentikan bot saja" dan "Tutup semua posisi" | Pemilik menyerahkan pilihan kata. Yang kedua menjalankan kill switch dan akibatnya ditulis di dialog |
| K14 | Halaman tamu menunggu backend | Keputusan pemilik |
| K15 | Tombol Keluar ada di menu pemilih akun | Pemilik menyerahkan letaknya |
| K16 | Dua tingkat kunci tombol | Membuka order dan "SL ke entry" terkunci saat offline, harga basi, atau sambungan putus. Menutup posisi, mengubah SL dan TP, membatalkan order, menghentikan bot, dan chat hanya terkunci saat offline atau sesi Access habis, karena menahannya menambah risiko |
| K17 | Tidak ada pengulangan otomatis. Bila jawaban hilang, posisi dan order diperiksa sampai tiga kali. Tekan lagi dalam 2 menit memakai `Idempotency-Key` yang sama | Exness mengenali kunci yang sama. Simulator tidak, jadi pemeriksaan daftar tetap perlu |
| K18 | Tiket Limit atau Stop tidak pernah berubah sendiri menjadi market | Ditemukan saat uji dengan engine asli: izin pending berubah saat tiket terbuka |
| K6 | `buka-di-sini.html` dari zip tidak disalin | Tidak ada di daftar folder yang diminta |

## Menunggu jawaban pemilik

Host untuk aplikasi di root. Backend hanya menerima satu origin, `https://app.alfathandr.tech` (`integrasi.md` bagian 1).

| Pilihan | Login | Yang perlu dilakukan |
|---|---|---|
| A. `app.alfathandr.tech/nyxtrade` | Jalan sekarang | Tidak ada. Nilai bawaan `deploy/.env.example` |
| B. Host sendiri di root, misalnya `trade.alfathandr.tech` | Ditolak sampai backend menerima host itu | KB-15, diputuskan dan dikerjakan pemilik |

Root di `app.alfathandr.tech` tidak ditawarkan karena menutup Nyxholm lama.

## Belum diuji

- Exness sungguhan. Mode `real` diuji dengan gateway dan engine asli yang tersambung ke Exness tiruan lokal: REST dan WebSocket ditiru dari kontrak di `apps/trading-engine/tests`. Perilaku broker asli seperti slippage, requote, dan batas permintaan bisa berbeda.
- Order yang dibuka sendiri oleh bot dan AI Autopilot. Saklar, mode, dan status sudah diuji di engine asli, tetapi tidak ada sinyal yang sampai membuka posisi.
- Chat dengan AI sungguhan. Engine asli menjawab lewat aplikasi, tetapi tanpa penyedia AI.
- Traefik sungguhan. Label di compose belum pernah dibaca Traefik.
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
NYXTRADE_BASE_PATH=/nyxtrade pnpm build && NYX_GATEWAY_BIN="$KERJA/gateway-e2e" NYX_LAMA_DIR="$KERJA/lama/apps/web" pnpm e2e --trace off
```

`scripts/satu-origin.mjs` menjalankan ketiganya di `http://localhost:3100` dengan pembagian path seperti Traefik.

Aplikasi harus di-build dengan `NYXTRADE_BASE_PATH=/nyxtrade` karena berbagi origin dengan web lama.

Trading memakai `cmd/gateway` mode dev dan salinan engine dari `git archive`. Kode engine tidak diubah. Untuk `demo_sim`, harga buatan dimasukkan lewat `market_data.publish_tick` dari skrip luar. Untuk `real`, skrip luar mengisi `_exness_transport` dengan `httpx.MockTransport` dan `_ws_connect` dengan WebSocket tiruan, seperti test engine sendiri, lalu dua akun berkunci palsu didaftarkan di gateway lokal. Gateway perlu `NYX_TRADING_EGRESS_PROXY_ADDR=127.0.0.1:8091` dan engine `NYX_TRADING_AI_BRIDGE_URL=http://127.0.0.1:8091`. Tidak ada panggilan ke Exness.

## Penyimpanan lokal

`nyxtrade.gambar.{simbol}` untuk gambar di chart, `nyxtrade.chart` untuk pilihan indikator. Tidak ada data akun atau token.

## Sisa kerja berikutnya (Fase 5)

1. Pilihan host dari pemilik, karena menentukan `start_url`, `scope`, dan service worker.
2. Manifest, ikon sesuai K12, service worker, halaman offline, dan banner pembaruan.
