# Status

| Fase | Isi | Status |
|---|---|---|
| 0 | Repo dan rencana | Selesai, disetujui 26 Desember 2026 |
| 1 | Salin engine dan gateway, CI | Selesai, menunggu konfirmasi pemilik |
| 2 | Pangkas: shadow, demo sim, Hyper Scalper, modul di luar trading | Belum |
| 3 | PostgreSQL | Belum |
| 4 | Login, role, halaman Pengguna | Belum |
| 5 | Engine per pengguna, akun Exness, tampilan admin | Belum |
| 6 | Koneksi Hermes dan OpenWA, notifikasi per pengguna | Belum |
| 7 | Uji di alamat terpisah | Belum |
| 8 | Pindah ke alamat utama dan akun real | Belum |

## Asal kode

| Folder | Asal | Commit |
|---|---|---|
| `apps/trading-engine`, `apps/gateway`, `api` | `alfathandr/nyxholm` | `0758d1b` |
| `apps/web` | `alfathandr/nyxholm-trading` | `f3bfb86` |

Hash tree git ketiga folder pertama sama persis dengan asalnya di commit `8dbccb3`. Semua perubahan setelahnya ada di commit terpisah.

## Fase 1

Kode aplikasi hanya diubah di dua tempat, keduanya di gateway:

| Berkas | Alasan |
|---|---|
| `internal/store/store.go` | Transaksi yang membaca lalu menulis bisa gagal dengan "database is locked (517)" bila ada penulis lain. Sekarang kunci tulis diambil sejak awal. Kesalahan ini juga ada di repo asal |
| `internal/server/wiring.go` | Klien kurs bisa diganti dari test. Perilaku aplikasi sama |

Selebihnya test dan berkas pendukung:

| Berkas | Alasan |
|---|---|
| `apps/trading-engine/tests/conftest.py` | 18 test gagal menjelang pasar tutup dan di luar jam sesi bot, karena memakai jam sungguhan. Sekarang setiap test mulai dari Rabu 08.00 UTC. Test baru yang butuh jam lain mengaturnya sendiri |
| `apps/trading-engine/tests/test_multi_account.py` | Broker tiruannya belum menjawab pengecekan status operasi yang sudah dipakai engine. Test ini juga gagal di repo asal |
| `apps/gateway/internal/httpapi/router_test.go` | Memeriksa bahwa "abc" tidak bocor, padahal ID permintaan acak bisa memuat huruf itu |
| `apps/gateway/internal/server/server_test.go` | Test mengambil kurs dolar sungguhan dari internet, sehingga hasilnya berbeda antara CI dan mesin tanpa internet |
| `apps/web/e2e/notif.spec.ts` | Kartu dan chart diukur di dua saat berbeda. Perbaikan ini juga perlu dibawa ke `nyxholm-trading` |
| `apps/web/src/components/trading/backtest/__fixtures__` | Contoh data milik test backtest engine. Dihapus bersama backtest di Fase 2 |

## Belum diuji

- Exness sungguhan. Semua test memakai broker tiruan.
- Penggabungan fitur dari `nyxholm-trading` baru dicoba dengan perubahan buatan di clone sementara.
- Deploy. Compose dan skrip di `deploy/` masih milik frontend lama dan ditulis ulang di Fase 7.
