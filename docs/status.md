# Status

Diperbarui: 24 Desember 2026.

| Fase | Isi | Status |
|---|---|---|
| 0 | Pemeriksaan, pemetaan, dokumen | Selesai |
| 1 | Fondasi: kerangka, token, komponen, klien API, mock | Selesai dikerjakan, menunggu konfirmasi pemilik |
| 2 | Login dan sesi | Belum mulai |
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
| Jaringan | `app.alfathandr.tech` sekarang ada di daftar host yang diizinkan. Belum dipanggil |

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

## Belum diuji

- Gateway dan engine asli belum dijalankan di sesi ini. Kontrak dibaca dari kode.
- `GET /v1/public/trading/chart` produksi belum dipanggil di sesi mana pun.
- Perilaku service worker lama terhadap `/nyxtrade` disimpulkan dari kode, belum dari browser.

## Perintah

| Perintah | Kegunaan |
|---|---|
| `pnpm lint`, `pnpm typecheck`, `pnpm test`, `pnpm build` | Pemeriksaan wajib |
| `pnpm e2e --trace off` | Banding piksel semua komponen dengan desain (3 tema, 390 dan 960 px), interaksi chart, axe |
| `pnpm galeri` | Galeri TSX di `/galeri.html`, desain asli di `/asli/galeri.html`, port 4400 |
| `pnpm mock` | Mock API di port 4401, skenario di `tests/mock/server.ts` |
| `NYX_GATEWAY_URL=http://127.0.0.1:4401 pnpm dev` | Aplikasi dengan mock, dibuka lewat `localhost`. Host selain localhost ditolak |

## Sisa kerja berikutnya (Fase 2)

1. Alur sesi: `auth/refresh`, `auth/status`, passkey, device login, logout, refresh sebelum kedaluwarsa, dan penanganan `refresh_race`.
2. Layar Masuk untuk empat ukuran sesuai desain.
3. Uji ke gateway e2e dari repo lama yang dibangun ke folder di luar clone-nya.
4. Uji dua aplikasi yang terbuka bersamaan, dan pastikan token tidak ada di penyimpanan browser.
