# Status

Diperbarui: 24 Desember 2026.

| Fase | Isi | Status |
|---|---|---|
| 0 | Pemeriksaan, pemetaan, dokumen | Selesai dikerjakan, menunggu konfirmasi pemilik |
| 1 | Fondasi: kerangka, token, komponen, klien API, mock | Belum mulai |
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
| Chromium | Terpasang di `/opt/pw-browsers`, dipakai lewat Playwright. Belum dijalankan |
| Jaringan | `app.alfathandr.tech` tidak ada di daftar host yang diizinkan |

Versi utama yang disamakan dengan web lama: Next 16.4.6, React 19.3.1, TypeScript 6.0.3, Vitest 5.1.0, Playwright 1.65.1, `lightweight-charts` 5.3, `@tabler/icons-react` 3.52.0.

## Keputusan

| No | Keputusan | Alasan |
|---|---|---|
| K1 | Satu host dengan path sendiri | `integrasi.md` bagian 1 |
| K2 | Chat dianggap aksi tulis | Chat mengeksekusi order di server, `integrasi.md` bagian 5 nomor 3 |
| K3 | Teks kill switch di desain diganti | Kill switch menutup posisi, `integrasi.md` bagian 5 nomor 4 |
| K4 | `QuickOrder` ditambah baris Stop Loss | Backend mewajibkan SL, desain tidak menampilkannya |
| K5 | Bias, keyakinan, tren, dan dampak kalender disembunyikan | Tidak dikirim backend |
| K6 | `buka-di-sini.html` dari zip tidak disalin | Tidak ada di daftar folder yang diminta |

## Menunggu jawaban pemilik

| No | Pertanyaan | Rekomendasi | Dipakai sampai dijawab |
|---|---|---|---|
| 1 | Path aplikasi | `/nyxtrade` | `/nyxtrade`, disimpan di satu konstanta |
| 2 | Buy dan Sell cepat pada akun `real`: langsung, tekan-tahan, atau dialog | Tekan-tahan | Tekan-tahan |
| 3 | Ikon PWA berupa huruf "N" dari wordmark | Boleh | Belum dibuat (Fase 5) |
| 4 | Halaman tamu dirilis dulu dengan data yang ada, atau menunggu backend | Rilis dulu: satu instrumen aktif, tanpa lot, PnL, nama bot, dan chat | Belum dikerjakan (Fase 6) |
| 5 | Tombol "Stop bot": kill switch, atau hanya menghentikan bot | Dua pilihan di dialog: "Hentikan bot" (`pause-all` dan `autopilot/stop`, posisi tetap terbuka) dan "Kill switch" (semua posisi ditutup) | Nonaktif sampai Fase 4 |
| 6 | Chat AI pada akun `real` | Terkunci sampai backend punya mode baca saja (KB-12) | Terkunci |

## Belum diuji

- Gateway dan engine asli belum dijalankan di sesi ini. Kontrak dibaca dari kode.
- `GET /v1/public/trading/chart` produksi belum dipanggil karena host-nya diblokir jaringan sesi.
- Perilaku service worker lama terhadap `/nyxtrade` disimpulkan dari kode, belum dari browser.

## Sisa kerja berikutnya (Fase 1)

1. Kerangka Next.js dengan `basePath`, TypeScript strict, lint, Vitest, Playwright.
2. Token, font, dan komponen design system ke TSX, dengan galeri khusus dev.
3. Klien API bertipe, urutan baca error, dan idempotency.
4. Mock REST, SSE, dan WS: normal, data basi, putus, ditolak risk guard, sesi habis.
