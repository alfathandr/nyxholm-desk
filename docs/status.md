# Status

| Fase | Isi | Status |
|---|---|---|
| 0 | Repo dan rencana | Selesai, disetujui 26 Desember 2026 |
| 1 | Salin engine dan gateway, CI | Selesai |
| 2 | Pangkas: shadow, demo sim, Hyper Scalper, modul di luar trading | Selesai |
| 3 | PostgreSQL | Selesai |
| 4 | Login, role, halaman Pengguna | Selesai |
| 5 | Engine per pengguna, akun Exness, tampilan admin | Selesai |
| 6 | Koneksi Hermes dan OpenWA, notifikasi per pengguna | Selesai |
| 7 | Uji di `trade.alfathandr.tech` dengan akun demo | Terpasang otomatis dari `main`, terakhir `70ea0cc` (30 Desember 2026). Masa uji belum dinyatakan selesai: hasil `cocokkan` dan `ukur.sh` belum tercatat di sini |
| 8 | Pindah ke akun real | Belum |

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
| `apps/web/src/components/trading/backtest/__fixtures__` | Contoh data milik test backtest engine. Sudah dihapus di Fase 2 |

## Fase 2

### Yang dihapus

| Bagian | Isi |
|---|---|
| Mode | Shadow dan demo sim, di web, gateway, engine, dan `openapi.yaml`. Simulator hanya tersisa di `apps/trading-engine/tests/sim_broker.py` sebagai broker tiruan |
| Bot | Hyper Scalper |
| Engine | Lab backtest, `research`, `mcp`, dan AI lewat CLI atau SSH |
| Gateway | Semua modul di luar trading, chat Hermes umum, AI umum, webhook WhatsApp masuk, salinan audit ke Drive dan R2, `cmd/e2e` |

`POST /python-bots/{bot}/backtest` tetap ada karena Rekomendasi Entry memakainya.

### Yang berubah

| Hal | Sekarang |
|---|---|
| Mode engine | `none` (belum ada akun) atau `real` (terhubung ke akun Exness, demo maupun real di Exness). Mengikuti akun yang terpasang, jadi `PUT /trading/mode` dan `/trading/demo/*` tidak ada lagi |
| Mode bot | `off` atau `live`. Menyalakan bot selalu lewat konfirmasi |
| Tanpa akun | Chart, harga, dan Rekomendasi Entry berjalan. Saldo dan order dijawab 409 `no_exness_account`. Aplikasi menampilkan "Hubungkan akun Exness" dan mengunci order, chat, dan bot |
| Ganti akun | Akun real minta persetujuan uang sungguhan. Akun demo Exness tidak |
| Galeri desain | Bot dan mode yang dihapus dibuang dari data contoh kedua sisi sebelum dibandingkan. Berkas di `docs/desain` tidak diubah |

Label Demo atau Real menurut jenis akun menyusul di Fase 5.

## Fase 3

Cara pakai, cadangan, dan pemulihan ada di `docs/postgres.md`.

| Bagian | Sekarang |
|---|---|
| Engine | `app/db.py` memberi antarmuka yang sama seperti `sqlite3`, jadi pemanggilnya tetap. Yang diubah hanya SQL khusus SQLite |
| Gateway | Driver pgx, migrasi dan sqlc dipindah ke PostgreSQL. `NYX_DATA_DIR` diganti `NYX_DATABASE_URL_FILE` |
| Satu penulis | Transaksi tulis di skema yang sama saling menunggu, seperti di SQLite. Baca lalu tulis yang dulu di luar transaksi (batas risiko, setelan Autopilot, status bot, patokan harian, gagal login, rotasi token sesi) dipindah ke dalamnya |
| Migrasi database lama | Dihapus, karena database ini baru. Isi awal, kolom, tipe, dan indeks dibandingkan otomatis dengan database SQLite baru dan hasilnya sama |
| Status sistem | Komponen `sqlite` menjadi `database` |

Database kini proses terpisah yang bisa mati sendiri, jadi ini ikut diperbaiki:

| Masalah | Perbaikan |
|---|---|
| Kill switch berhenti sebelum menutup posisi bila database mati | Posisi tetap ditutup dan pending order dibatalkan. Kegagalan catatannya dilaporkan |
| Tugas bot berhenti selamanya bila database mati sebentar, termasuk penjagaan posisinya | Siklus berikutnya tetap berjalan |
| Gagal database dijawab 500 | 503 `database_unavailable`. Web memperlakukannya sebagai hasil tidak pasti: posisi dan order dimuat ulang, order tidak dikirim ulang |

Test order bersamaan ada di `apps/trading-engine/tests/test_database.py`. Test itu sudah dibuktikan gagal ketika kunci penulis atau kunci entry dilepas.

## Fase 4

Admin dibuat, atau passwordnya direset, dengan satu perintah di server. Password diketik setelahnya dan tidak pernah menjadi argumen. Perintah lengkap di container ditulis di Fase 7 bersama compose.

```bash
gateway admin <email> [nama]
```

| Bagian | Sekarang |
|---|---|
| Login | Email dan password, Argon2id. Passkey, perangkat lain, step-up, dan Cloudflare Access dihapus dari gateway dan web |
| Sesi | Access token 15 menit di memori, cookie refresh 30 hari bila diingat, 7 hari bila tidak |
| Percobaan gagal | Jeda mulai 30 detik setelah lima kali, berlipat sampai satu jam. Dihitung per email dan per IP. Perangkat yang pernah masuk punya hitungan sendiri, jadi orang lain tidak bisa mengunci pemilik email |
| Hak akses | Satu tabel aturan di gateway. Rute tanpa aturan membuat gateway menolak menyala |
| Halaman Pengguna | Hanya admin: buat akun, pilih bot, reset password, nonaktifkan |
| Halaman Akun | Perangkat yang masuk, cabut satu atau semua, ganti password |
| Tampilan role `user` | Tanpa AI, tanpa notifikasi, dan hanya bot yang diizinkan |
| Belum punya engine | Penjelasan, tautan ke chart, dan halaman Akun. Tidak ada endpoint trading yang dipanggil |

Bukti DoD:

| Syarat | Test |
|---|---|
| Setiap endpoint untuk admin, user, dan tamu | `apps/gateway/internal/server/access_test.go`: 156 rute dipanggil oleh lima jenis pemanggil. Yang ditolak tidak pernah sampai ke engine |
| Pembatas percobaan | `login_test.go` di gateway, dan `apps/web/e2e/gateway` di browser dengan gateway asli |
| Pencabutan sesi | Sama, untuk keluar, ganti password, reset, dan nonaktif. WebSocket yang terbuka ikut diputus paling lama 15 detik kemudian |

Yang sengaja belum ada:

| Hal | Dikerjakan |
|---|---|
| Notifikasi dan daftar kejadian hanya untuk admin | Fase 6 |
| `CF-Connecting-IP` dipercaya sebagai alamat pengunjung, jadi gateway hanya boleh terjangkau lewat tunnel Cloudflare | Fase 7 |

## Fase 5

| Bagian | Sekarang |
|---|---|
| Engine | Satu proses per pengguna, dijalankan satu pengawas di satu container. Yang mati dinyalakan lagi sendiri. Yang lain tidak ikut berhenti |
| Pemilihan engine | Gateway mengambilnya dari sesi login. Tiap proses punya token, folder data, skema, dan pengguna database sendiri. Engine `user` tidak menerima alamat dan kunci AI |
| Engine pertama | Dibuat otomatis saat pengguna menambahkan akun Exness pertamanya |
| Memori | Sekitar 97 MB per engine saat diukur, batasnya 512 MB. Bila memori server tidak cukup, engine baru tidak dinyalakan dan alasannya tampil di halaman Pengguna |
| Akun Exness | Tambah, tes koneksi, ganti API key, pilih, dan hapus di halaman Akun. Kunci yang ditolak Exness tidak disimpan. Satu nomor akun hanya pada satu pengguna |
| Riwayat | Terpisah per akun Exness. Kembali ke akun lama memunculkan riwayatnya lagi |
| Tampilan admin | Saldo, ekuitas, PnL hari ini, posisi, dan keadaan engine tiap pengguna, dan halaman detail yang hanya bisa dilihat. Pengguna diberi tahu bahwa admin bisa melihat datanya |
| Izin bot dicabut, atau pengguna dinonaktifkan | Botnya dihentikan tanpa menutup posisi. Admin diperingatkan bila pengguna nonaktif masih punya posisi |
| Label akun | Demo atau Real, selalu terlihat |
| Rugi harian di layar bot | Dihitung dari akun, seperti yang dipakai penjaga risiko di engine |

Kesalahan bawaan yang ikut diperbaiki:

| Masalah | Perbaikan |
|---|---|
| Order yang pasti ditolak broker tetap tercatat menggantung, sehingga engine mengunci trading saat menyala ulang | Dicatat sebagai ditolak. Hasil yang benar-benar tidak pasti tetap mengunci |
| API secret berbentuk PEM rusak saat ditempel ke kolom satu baris | Bentuknya disusun ulang sebelum disimpan |

Bukti DoD ada di `apps/web/e2e/gateway/dua-akun.spec.ts`: browser, gateway, pengawas, dan dua proses engine asli di depan Exness tiruan.

| Syarat | Yang diperiksa |
|---|---|
| Dua pengguna, data tidak tercampur | Saldo, order, posisi, dan riwayat masing-masing. Menutup posisi milik orang lain ditolak |
| Satu engine dimatikan | Prosesnya dihentikan paksa. Pemiliknya mendapat 502, pengguna lain tetap dilayani, lalu engine itu menyala lagi dengan posisi utuh |
| Ganti akun dan kembali | Riwayat akun baru kosong, dan riwayat lama muncul lagi sama persis |

Yang belum ada:

| Hal | Keterangan |
|---|---|
| Jenis akun Exness diperiksa otomatis | API Exness tidak menyebutkannya, jadi label Demo atau Real mengikuti pilihan saat akun ditambahkan |

## Fase 6

| Bagian | Sekarang |
|---|---|
| Lot dan risiko (D8) | Pengguna mengatur batas akun, lot, dan risiko tiap bot yang diizinkan dari halaman Bot |
| Koneksi, admin saja | OpenWA: alamat, API key, tes, dan sesi pengirim. Hermes: beberapa profil dengan alamat, API key, model, tes, dan pilihan profil yang dipakai. Kunci disegel dan tidak dikirim balik ke browser |
| Notifikasi, setiap pengguna | Nomor WhatsApp sendiri, jenis notifikasi, dan pesan uji di halaman Akun. Pesan uji hanya ke nomor yang tersimpan |
| Penerima | Ditentukan gateway dari pemilik engine yang mengirim event, bukan dari isi event. Daftar penerima lama dihapus |
| Lonceng | Tampil untuk semua pengguna, berisi event akunnya sendiri, dan menandai pesan yang gagal dikirim |
| Komposer pesan AI dan tautan chart publik | Hanya untuk event milik admin |
| Akses mentah ke OpenWA dari browser | Dihapus |

Yang ikut diperbaiki:

| Masalah | Perbaikan |
|---|---|
| Gateway membuang `maxTotalPositions` dan `maxTotalLots` saat batas risiko disimpan | Keduanya ditambahkan ke kontrak API |
| Menghapus profil Hermes yang sedang dipakai membuat AI menunjuk profil yang sudah tidak ada | Kembali ke profil bawaan |
| Menu akun tetap terbuka setelah pindah halaman dan menutupi isi layar | Menutup sendiri |

Bukti DoD:

| Syarat | Test |
|---|---|
| Notifikasi hanya sampai ke pemilik akun | `apps/web/e2e/gateway/koneksi.spec.ts`: dua pengguna, dua engine asli, OpenWA dan Hermes tiruan. Order pengguna hanya mengirim ke nomornya, order admin hanya ke nomor admin. Juga `trading_notifications_test.go` di gateway |
| `user` tidak bisa memicu panggilan AI | `TestUsersNeverReachTheAI` memanggil semua rute sebagai `user` dengan Hermes tiruan, dan tidak satu pun sampai. Hal yang sama diperiksa di e2e setelah order |
| Layanan mati | OpenWA dimatikan di tengah e2e: posisi tetap bisa ditutup dan kegagalan kirim tercatat |

Yang perlu diketahui:

| Hal | Keterangan |
|---|---|
| Kepemilikan nomor WhatsApp tidak diverifikasi | Pengguna bisa mengisi nomor siapa pun. Pesan uji dibatasi satu per 30 detik |
| Satu batas kirim untuk semua pengguna | 30 pesan per menit, supaya nomor pengirim tidak diblokir WhatsApp |
| Pengiriman ulang | Bila gagal, engine mencoba sampai tiga kali. Satu kejadian bisa tampil lebih dari sekali di lonceng |

## Fase 7

Pemasangan dijalankan pemilik dengan `docs/deploy.md`. DoD fase ini baru bisa diperiksa setelah bot berjalan di akun demo Exness.

| Bagian | Isi |
|---|---|
| `deploy/docker-compose.yml` | PostgreSQL, gateway, pengawas engine, dan web. Nama service berawalan `desk-`, karena Nyxholm lama memanggil `gateway` di jaringan yang sama |
| Akses | Hanya permintaan dari Cloudflare yang diterima. Database dan engine tidak terjangkau dari luar, dan engine tidak punya jalan langsung ke internet |
| `siapkan.sh` | Rahasia, PostgreSQL, dan skema. Menolak membuat KEK baru bila database lama masih ada |
| `deploy.sh` dan workflow deploy | Tiga image dengan satu tag, kembali otomatis bila gagal. Tetap manual, karena setiap pemasangan menyalakan ulang engine |
| `python -m app.cocokkan` | Membandingkan lot, harga buka, dan hasil tiap trade bot dengan riwayat Exness |
| `ukur.sh` | Mencatat memori tiap container dan server |

Bukti sejauh ini:

| Yang diperiksa | Cara |
|---|---|
| Seluruh stack di belakang Traefik: 403 di luar Cloudflare, login lewat HTTPS, engine menyala, rollback, cadangan, lalu pemulihan ke server kosong | `deploy/scripts/uji-stack.sh`, ikut berjalan di CI |
| `cocokkan` cocok saat catatan sama, dan menunjuk selisih saat hasilnya diubah | `tests/test_cocokkan.py`, dan sekali secara manual dengan engine asli di depan Exness tiruan |
| Memori tanpa akun Exness aktif | Engine 84 MB, gateway 143 MB, PostgreSQL 61 MB, web 48 MB. Bukan ukuran pemakaian sungguhan |

## Audit terhadap dokumentasi Exness

Kode dibandingkan dengan dokumentasi resmi di `https://www.exness-api.com` (panduan dan `openapi/trading.public.yaml`). Tiruan Exness di test dulu menyimpang dari kontrak itu, jadi kesalahan di bawah tidak tertangkap. Sekarang tiruannya mengikuti kontrak, dan tiap perbaikan punya test di `tests/test_exness_contract.py` atau `tests/test_cocokkan.py`.

| Masalah | Perbaikan |
|---|---|
| Riwayat Exness urut dari yang terlama, engine menganggapnya terbaru dulu. Setelah 50 deal dalam 7 hari, deal terbaru tidak terlihat | Engine membaca seluruh rentang, menyimpannya, lalu mengurutkan dan memberi halaman sendiri |
| Hasil order datang sebagai daftar `orders`, `positions`, `deals`. Engine mencari satu `position`, jadi pemilik posisi dan harga isi tidak terikat | Daftar itu dibaca, termasuk pending order yang terisi sendiri |
| Penutupan, perubahan, dan pembatalan yang ditolak setelah diterima tetap dilaporkan berhasil | Engine menunggu hasil akhirnya, dan alasan penolakan sampai ke layar |
| Stop Loss pada posisi di instrumen lain dibulatkan dengan digit instrumen aktif | Instrumen diambil dari posisinya |
| Alasan penutupan (Stop Loss, Take Profit, stop out) tidak pernah dikirim di deal | Dibaca dari order di balik deal itu |
| Jadwal margin tinggi (HMR) tidak pernah terbaca karena nama event berbeda | `hmr_snapshot` dan `hmr_update` dibaca, dan berlaku menurut jam UTC |
| Swap terhitung dua kali di ekuitas | Dihitung sekali, karena Exness langsung memotong saldo |
| Daftar posisi bisa lama tidak dimuat ulang bila satu event terlewat | Dibaca ulang paling lama tiap 30 detik, dan setiap kali tersambung lagi |
| Rentang riwayat 7 hari ditulis tetap | Mengikuti batas dari `GET /limits` bila lebih pendek |
| `cocokkan` menganggap biaya swap sebagai selisih hasil | Dihitung sebagai biaya |
| Host alternatif resmi `*.exness-api.com` ditolak gateway | Diizinkan |

## Order manual, daftar sendiri, dan kode WhatsApp

Permintaan pemilik, 27 Desember 2026.

| Fitur Exness | Di aplikasi |
|---|---|
| Market, Limit, Stop, dengan atau tanpa Stop Loss dan Take Profit | Ya, di semua instrumen |
| Ubah dan batalkan pending order | Panel, atau digeser di chart |
| Pasang, geser, dan hapus Stop Loss serta Take Profit | Label di chart, atau panel |
| Tutup sebagian, Close By | Panel tutup posisi |
| Riwayat order | Riwayat, tab Order |
| Syarat instrumen: jam, swap, margin, langkah lot | Tautan Syarat di tiket |
| Leverage, tipe eksekusi, deposit demo, batas permintaan | Halaman Akun |
| Tutup untung, tutup rugi, tutup semua | Tiga tombol di daftar posisi. Dikerjakan engine satu per satu, dan yang gagal dilaporkan |
| Trailing Stop | Tidak ada di API Exness, jadi dijalankan engine. Berhenti bila server mati |
| Stop limit, OCO, masa berlaku order | Tidak ada di API Exness, tidak ditampilkan |

| Batas order manual | Keadaan |
|---|---|
| Jumlah order dan posisi, jam trading, jeda, rugi harian | Dihapus untuk order manual. Bot dan AI tetap memakainya |
| Lot per order, spread, risiko bila ada Stop Loss | Tetap, dan diubah pengguna sendiri di Batas risiko. Total lot hanya menahan bot dan AI |
| Margin, lot minimum, jarak level, batas permintaan | Dari Exness, tidak bisa dilepas |
| Kill switch | Tetap menahan order sampai direset |

| Akun | Keadaan |
|---|---|
| Daftar | Halaman `/daftar`. Akun pertama di database menjadi admin, dikunci dalam satu transaksi supaya dua pendaftar bersamaan tidak sama-sama menjadi admin |
| Lupa password | Halaman `/lupa-password`: kode 6 digit ke WhatsApp, berlaku 10 menit, lima percobaan |
| Ganti password | Dengan kode WhatsApp atau password sekarang. Perangkat lain dikeluarkan |
| Nomor WhatsApp | Diisi saat mendaftar, diganti di halaman Akun. Kepemilikannya tidak diverifikasi |
| Batas | Daftar 5 per jam per IP. Kode 3 per jam dan 6 per hari per akun, 10 per jam per IP |

Yang perlu diketahui:

- Siapa pun yang tahu alamatnya bisa mendaftar, dan yang pertama menjadi admin. Pemilik mendaftar segera setelah pemasangan.
- Kode hanya terkirim setelah admin menyambungkan OpenWA. Sebelum itu password admin direset dengan `gateway admin <email>`.
- Order cepat bawaannya tanpa Stop Loss. Sakelar "SL dan TP otomatis di order cepat" ada di setelan Terminal.

## Bot impor, jadwal, dan batas risiko

Permintaan pemilik, 27 Desember 2026 (D19).

| Bagian | Isi |
|---|---|
| Format | JSON berisi aturan entry dan exit dari indikator yang disediakan. Tidak ada kode yang dijalankan. Pemeriksanya menjelaskan setiap kesalahan dalam Bahasa Indonesia, dan pesannya bisa disalin ke AI |
| Panduan | Tombol "Salin panduan untuk AI" dan "Unduh panduan" di halaman Bot, dibuat dari aturan yang sama dengan pemeriksanya |
| Izin | Sakelar "Impor bot sendiri" per pengguna di halaman Pengguna. Diperiksa gateway. Mencabutnya mematikan bot impor pengguna itu |
| Batas | 5 tersimpan dan 2 aktif bersamaan, diperiksa engine |
| Pemilik | Tersimpan di database milik pembuatnya. Pengguna lain tidak punya jalan ke sana. Admin membaca aturan dan PnL tiap bot di halaman akun pengguna |
| Jadwal | Hari dan jam WIB untuk setiap bot dan AI Autopilot. Di luar jadwal tidak ada entry baru, posisi yang terbuka tetap dijaga |
| Preset modal | $10, $20, $50, $100, atau angka sendiri. Mengisi angka risiko yang masih bisa diubah |
| Batas risiko | Setiap batas akun dan bot punya sakelar sendiri. Menyalakan bot tidak lagi mewajibkan batas rugi harian |

Yang perlu diketahui:

- Pemeriksa JSON hanya memeriksa bentuk, bukan apakah strateginya untung.
- Batas milik Exness (margin, lot minimum, jarak level) tidak bisa dimatikan.
- Preset AI Autopilot tidak disimpan di server. Layar mengenalinya dari angka risikonya.

## Jurnal trading

Permintaan pemilik, 27 Desember 2026 (D20). Engine: `app/journal.py`. Web: `/jurnal`, dan untuk admin `/pengguna/{id}/jurnal`.

| Bagian | Isi |
|---|---|
| Tercatat sendiri | Setiap posisi yang ditutup: entry, exit, lot, biaya, hasil bersih, lama, sesi, cara tutup, pembuat, dan alasan entry dari bot atau AI |
| Selama posisi terbuka | Stop Loss dan Take Profit pertama, setiap perubahannya, serta harga terbaik dan terburuk. Dibaca sekali per detik |
| Dihitung | R, win rate, profit factor, rata-rata, penurunan terdalam, deret menang dan kalah, dan hasil per pembuat, instrumen, arah, sesi, hari, jam, cara tutup, dan tag |
| Temuan | Kalimat dari angka yang sudah terjadi, mulai 5 trade. Contohnya Stop Loss yang digeser menjauh atau masuk lagi setelah rugi |
| Diisi pengguna | Catatan, nilai eksekusi, dan tag per trade, serta catatan harian. Semuanya opsional dan tidak ada di alur order |
| Unduh | CSV sesuai rentang dan saringan |
| Pemisahan | Per akun Exness. Ganti akun mengganti jurnal, dan kembali ke akun lama memunculkannya lagi |

Yang perlu diketahui:

- Exness hanya menjawab riwayat 7 hari ke belakang. Trade yang lebih tua dari itu saat akun pertama dihubungkan tidak bisa masuk jurnal.
- Stop Loss awal, harga terbaik, dan harga terburuk hanya ada bila engine menyala saat posisi terbuka. Bila tidak tercatat, layar mengatakannya, dan R tidak dihitung.
- Harga terbaik dan terburuk dibaca per detik, jadi lonjakan yang lebih singkat bisa terlewat.
- Perbandingan "masuk lagi setelah rugi" hanya melihat trade di rentang yang dipilih.

## Alat bantu dan pembersihan

Permintaan pemilik, 27 Desember 2026 (D21).

Dihapus karena tidak pernah dipakai layar: Mandates, Experiments, Proposals, Season, preset, blackout, dan rollback bot lama, serta telemetry dan statistik harga. Order book tetap ada.

| Fitur | Isi | Kode |
|---|---|---|
| Alarm harga | Dipasang dari ikon lonceng di chart, digeser, atau dihapus. Berbunyi sekali di layar dan WhatsApp mengikuti harga Bid, juga saat aplikasi tertutup. Paling banyak 50 yang menunggu | `app/alerts.py`, `layar/alarms.tsx`, `alarm-layer.tsx` |
| Peringatan margin | Bawaannya 150%, bisa diubah atau dimatikan. Diperiksa tiap 10 detik, dan diulang sekali di batas margin call Exness | Sama |
| Margin tinggi | Mulai, selesai, dan leverage dari jadwal Exness tampil di chart dan tiket sejak 24 jam sebelumnya | `app/exness/hmr.py`, `lib/desk/alarms.ts` |
| Lot dari risiko | Pilihan Lot, Risiko dalam mata uang akun, atau Risiko % di tiket order. Lot dibulatkan ke bawah, dan ditolak dengan penjelasan bila lot terkecil sudah melebihi risikonya. Lot order cepat tidak berubah | `layar/terminal.tsx` |
| Salin bot JSON | Tombol Salin JSON di aturan bot. Penerima mengimpor salinannya sendiri | `layar/custom-bots.tsx` |
| Hapus akun pengguna | Admin saja. Skema database dan folder engine ikut dihapus setelah engine berhenti. Bila masih ada posisi terbuka, admin harus menyetujui sekali lagi | `internal/server/user_delete.go` |
| Jeda berita | Bot memang sudah menahan entry 15 menit sebelum sampai 10 menit setelah rilis. Sekarang menitnya bisa diatur dan bisa dimatikan per bot | `layar/news.tsx` |
| Uji data lampau | 7, 14, atau 30 hari atas candle asli Exness, dengan setelan bot sekarang. Berjalan di server, bisa dibatalkan, dan tidak mengirim order | `app/pybots/replay.py`, `layar/replay.tsx` |

Yang perlu diketahui:

- Menghapus akun tidak menutup posisi di Exness, dan sesudahnya tidak ada engine yang menjaga posisi itu. Catatan audit lama tetap ada.
- Jeda berita memakai kalender BLS, BEA, dan The Fed saja. Bila kalendernya tidak bisa dibaca, bot tidak menjeda, dan layar mengatakannya.
- Uji data lampau memakai spread saat uji dimulai, tanpa selisih eksekusi, swap, dan komisi. Satu posisi pada satu waktu, tanpa batas harian, jeda setelah rugi, dan jeda berita. Aturan bot diperiksa sekali per menit. Hasilnya hanya disimpan di memori engine.
- Peringatan margin bisa terlambat bila harga bergerak sangat cepat.

Alur lengkapnya diuji di `apps/web/e2e/gateway/alat-bantu.spec.ts` dengan gateway, pengawas, dan engine asli di depan Exness tiruan.

## XAGUSD, GBPUSD, dan USDJPY

Permintaan pemilik, 27 Desember 2026 (D22). Ketiganya berlaku di chart, order, alarm, jurnal, batas lot, bot, bot impor, uji data lampau, layar pantau, dan halaman tamu.

| Hal | Isi |
|---|---|
| Nilai USDJPY | Harganya bergerak dalam yen. Engine mengubahnya ke dolar dengan kurs terakhir di satu tempat (`InstrumentProfile.in_usd`), sehingga risiko, spread, margin, dan untung rugi memakai rumus yang sama dengan instrumen lain. Hasil trade yang sudah ditutup tetap angka dari Exness |
| Bot bawaan | MM Hunter dan Trend Runner bisa dipakai di sana, tetapi belum dinyalakan. Pengguna menyalakannya per instrumen di pengaturan bot |
| Ambang awal | Batas spread, jarak Stop Loss, dan ukuran zona diturunkan dari emas dan EURUSD menurut harga masing-masing. Belum disetel dari data pasar ketiganya |
| Bilah atas | Harga di bilah instrumen hanya tampil mulai lebar 1900 px. Di bawah itu tampil nama dan perubahan hari ini |

Yang perlu diketahui:

- Sebuah instrumen hanya bisa dipakai bila akun Exness itu menyediakannya.
- Jeda berita hanya memakai kalender Amerika Serikat. Keputusan Bank of England dan Bank of Japan tidak termasuk.
- Komisi XAGUSD di akun Zero belum bisa dipastikan. Sebelum ada trade pertama, perkiraannya disamakan dengan emas.

Diuji di `tests/test_new_instruments.py` (engine) dan `apps/web/e2e/gateway/instrumen.spec.ts` (order dari browser sampai engine asli).

## Belum diuji

- OpenWA dan Hermes sungguhan. Semua test memakai tiruan lokal.
- Cadangan ke penyimpanan luar yang sebenarnya. Uji pemulihan memakai folder lokal sebagai tujuan rclone.
- Memori dan PostgreSQL 512 MB dengan bot aktif dan data berbulan-bulan.
- Cloudflare dan Traefik milik VPS, sertifikat sungguhan, serta pengelola password di ponsel.
- Exness sungguhan, termasuk batas permintaan per IP. Semua test memakai broker tiruan.
- Penggabungan fitur dari `nyxholm-trading` baru dicoba dengan perubahan buatan di clone sementara.

## Multi-akun paralel, analisa uji lampau, WhatsApp per akun, Hermes penuh, dan tautan tamu

Permintaan pemilik, 28 Desember 2026.

| Fitur | Ringkasan | Kode utama |
|---|---|---|
| Bot berjalan paralel di semua akun Exness | Satu proses engine per akun Exness yang aktif (`account_engines`), plus engine cadangan untuk admin yang belum punya akun. Mengganti akun aktif hanya memindahkan tampilan layar; bot di akun lain tetap berjalan di latar belakang. Daftar akun menampilkan `engineState` dan `runningBots`. | `migrations/0037_account_engines.sql`, `internal/engines/engines.go`, `internal/owner/owner.go`, `internal/tradingx/connect_proxy.go`, `internal/server/trading_accounts.go`, `internal/server/engine_owner.go`, `internal/server/user_delete.go`, `src/components/akun/exness.tsx` |
| Analisa uji data lampau | Setiap trade ditandai kondisi market (`ADX`/squeeze), volatilitas (`ATR ratio`), sesi, hari WIB, dan jam WIB. Hasil uji memuat `analytics` (`byMarketCondition`, `byVolatility`, `bySession`, `byDayOfWeek`, `byHourWib`, `bySide`, `byOutcome`, `holding`, `highlights` dan catatan Bahasa Indonesia) serta tampilan tab di layar uji. | `apps/trading-engine/app/pybots/lab.py`, `apps/trading-engine/app/pybots/replay.py`, `src/lib/api/types/bots.ts`, `src/components/layar/replay.tsx` |
| WhatsApp per akun Exness (banyak nomor) | Tabel `exness_notification_settings` menyimpan status, kategori, dan hingga 10 nomor WhatsApp per akun Exness (dengan migrasi otomatis dari `notification_settings`). Pengiriman event dan pesan uji menuju semua nomor milik akun terkait. | `migrations/0036_account_wa_notifications.sql`, `internal/tradingx/notification_settings.go`, `internal/server/trading_notifications.go`, `internal/server/trading_events.go`, `src/lib/api/connections.ts`, `src/components/akun/notifications.tsx` |
| Hermes menguasai aplikasi & halaman `/hermes` | Halaman khusus admin (`/hermes`) dengan status profil Hermes, OpenWA, ringkasan semua akun Exness, streaming SSE, dan eksekusi aksi aplikasi penuh (akun, bot bawaan dan impor, uji data lampau, risiko, kill switch, order/posisi, AI Autopilot, alarm, notifikasi WhatsApp per akun, instrumen, jurnal). | `internal/server/hermes_control.go`, `internal/server/hermes.go`, `src/lib/api/hermes-chat.ts`, `src/components/layar/hermes-screen.tsx`, `src/app/(pemilik)/(layar)/hermes/page.tsx`, `src/components/layar/shell.tsx` |
| Tautan chart tamu di akhir WhatsApp | `Features.GuestChartURL()` memakai `/tamu` pada `AppOrigin` (bawaan `https://trade.alfathandr.tech/tamu`) dan ditambahkan di akhir semua notifikasi WhatsApp (admin maupun pengguna biasa) serta pesan uji. | `internal/server/trading_public.go`, `internal/server/trading_events.go`, `internal/server/trading_notifications.go` |

### Bukti verifikasi

- Gateway (`apps/gateway`):
  - `go build ./...` lulus.
  - `go test -v ./internal/engines` (PostgreSQL 16 lokal): 5/5 lulus.
  - `go test ./internal/tradingx` (termasuk `TestNormalizePhonesAndPerAccountSettings`): lulus.
  - `go test -v ./internal/server -run 'TestPasswordAndNumberInTheAccountPage|TestNotificationsReachOnlyTheOwnerOfTheAccount|TestGuestChartURL|TestExtractHermesActions|TestAppendPublicChartLink'`: 5/5 lulus.
  - Catatan: `internal/store/store_test.go:TestOpenRefusesABadURLWithoutQuotingIt` gagal (masalah bawaan sebelum perubahan ini, tidak diubah).
- Trading Engine (`apps/trading-engine`):
  - `python3 -m py_compile app/pybots/lab.py app/pybots/replay.py` lulus.
  - Uji logika `_analyse_replay` terisolasi lulus (ringkasan, highlight kondisi market/sesi/hari/jam WIB, deret menang/kalah).
  - `pytest tests/test_replay.py` penuh belum dijalankan di mesin ini karena paket dev `time-machine` belum terpasang di Python sistem.
- Web (`apps/web`):
  - `pnpm exec next typegen && pnpm exec tsc --noEmit && pnpm test`: 22/22 berkas, 218/218 test lulus.
  - `pnpm build`: lulus (17 rute termasuk `/hermes`).


## Optimasi koneksi, Fase 1: uji data lampau dan kuota candle Exness

Semua permintaan candle berbagi satu kuota per akun Exness. Sebelumnya siapa cepat dia dapat, dan satu gangguan sesaat menggagalkan seluruh uji data lampau.

| Hal | Sekarang |
|---|---|
| Antrean kuota | Berprioritas: chart di layar, lalu bot dan order, lalu uji data lampau, lalu polling harga latar. Polling latar tidak menunggu dan tidak mengambil jatah terakhir |
| Uji data lampau | 503, 502, timeout, dan putus jaringan dicoba lagi. Candle yang sudah tertutup disimpan di memori engine (paling banyak 150.000) dan dipakai uji berikutnya |
| Harga instrumen tidak aktif | Bid dan ask diambil dengan satu permintaan (`price_type=both`), bukan dua |
| `GET /candles` | Candle tidak menunggu H1 dan pivot harian lebih dari 0,3 detik. Yang terlambat memakai nilai terakhir, atau kosong pada tampilan pertama |
| Ganti instrumen aktif | Gagal dengan HTTP 400 bila harga instrumen tujuan terakhir berasal dari REST. Sudah diperbaiki |
| Layar uji | Bila 0 trade, alasan bot tidak entry ditampilkan |

### Bukti

Diukur di Exness tiruan lokal dengan kuota candle 2 per detik, latensi 60 ms, 503 pada permintaan kesembilan, dan hanya XAUUSD yang bergerak. Bukan VPS atau Exness asli.

| Ukuran | Hasil |
|---|---|
| Uji 7, 14, 30 hari | Selesai tanpa galat: 35 sampai 36, 55, dan 100 sampai 118 detik |
| Candle M5 setelah ganti instrumen, chart meminta lebih dulu | 0,39 detik |
| Sama, didahului 7 permintaan chart kecil | 0,4 sampai 2,1 detik (sebelumnya 1,1 sampai 3,2). Target di bawah 1 detik belum tercapai untuk urutan ini |
| `pytest` engine | 950 lulus, 1 gagal (`test_multi_instrument`, sudah gagal di `1efb342`) |
| Web: lint, typecheck, unit, build | Lulus, 222 test |
| `pnpm e2e` | 224 lulus, 20 gagal. Test yang sama gagal di `1efb342`. Dijalankan sebelum perbaikan ganti instrumen dan `/candles`, yang hanya mengubah engine |
| `scripts/uji-gateway.sh` | 11 lulus, 2 gagal (`dua-akun`, `koneksi`), keduanya gagal di `1efb342`. Dijalankan sebelum perubahan `/candles` |

7 baris terlalu panjang di `lab.py` dan `runtime.py` dari sebelumnya juga dirapikan.

### Workflow

Atas permintaan pemilik (28 Desember 2026), `ci.yml` dihapus dan `deploy.yml` berjalan otomatis setiap push ke `main`. Langkah pasang dan health check dulu bergantung pada `inputs.pasang`, yang kosong saat dipicu push, jadi syaratnya ikut diubah. Pemicu otomatis ini belum pernah berjalan. Tidak ada lagi test otomatis sebelum pemasangan.

## Optimasi koneksi, Fase 2: candle berjalan dari engine

Sebelumnya browser menghitung candle berjalan dari candle REST ditambah harga Bid terakhir saja. Puncak harga hilang pada tick berikutnya, dan chart berhenti bila REST terlambat lebih dari satu candle.

| Hal | Sekarang |
|---|---|
| Engine | Menyusun candle M1 sampai H4 dari setiap tick, untuk instrumen aktif dan yang dialirkan. Pesan tick membawa candle sebelumnya dan yang berjalan (`bars`, `barsEpoch`) |
| Browser | Menggabungkannya dengan candle REST: High dan Low hanya melebar, candle selesai memakai Close dari REST, candle baru dibuka tanpa menunggu REST |
| Ganti akun | Candle engine dan browser dikosongkan |

REST tetap diambil tiap 15 detik sebagai pencocokan.

Bukti: di engine asli dengan Exness tiruan, 159 tick selama 80 detik melewati satu pergantian menit tanpa High turun atau Low naik, dan candle sebelumnya ikut terkirim. Penggabungan di browser diuji dengan unit test (225 lulus). Belum dilihat di layar dengan Exness asli.

## Optimasi koneksi, Fase 3: chart halus

DoD (beban ponsel sekitar 25% dan tanpa frame di atas 50 ms) **belum tercapai**.

| Hal | Sekarang |
|---|---|
| Tick instrumen lain | Tidak menggambar ulang terminal lagi (`useInstrument`) |
| Render | React Compiler aktif (`reactCompiler` di `next.config.ts`) |
| Cache `status` | Diperbarui sekali per detik. Harga order di tiket memakai tick langsung |
| Gerak candle | Di tablet dan desktop candle terakhir bergerak 150 ms ke harga baru. Hanya gambar, mati bila "kurangi gerak" aktif. Di ponsel tidak dipakai karena terlalu berat |

Diukur di Chromium tanpa GPU, CPU ponsel diperlambat 6 kali, 7 instrumen mengalir:

| Ponsel | Sebelum | Sesudah |
|---|---|---|
| Main thread | 90% | 40% |
| Frame terlama | 200 ms | 133 ms (di antara pengukuran 83 sampai 133) |
| Frame di atas 50 ms per 6 detik | 52 | 7 |

Tanpa tick sama sekali sudah 18%. Sisa frame panjang berasal dari tick instrumen yang dibuka, yang masih menggambar ulang seluruh terminal. Langkah berikutnya bila masih terasa di HP asli: memecah `terminal.tsx` supaya harga hanya menggambar ulang bagian yang memakainya.

Desktop (24%, tanpa frame panjang) sudah lancar sebelum dan sesudah. e2e web dan gateway: tidak ada kegagalan baru.

## Optimasi koneksi, Fase 4: ketahanan koneksi

| Hal | Sekarang |
|---|---|
| Pembaca tick | Tidak menunggu bot lebih dari 50 ms. Tick yang belum diproses bot diantrekan berurutan, paling banyak 20 |
| Database | Kueri di jalur tick, loop autopilot, dan loop bot Python dijalankan di luar event loop |
| Posisi dan order | Dikirim lewat WebSocket saat Exness mengabarkan perubahan. Polling order saat socket terbuka menjadi 60 detik |
| Browser ke server | Engine mengirim denyut tiap 3 detik. Tanpa pesan 8 detik, browser menyambung ulang |
| Engine ke Exness | Ping 4 detik, batas balasan 4 detik (sebelumnya 10 dan 10) |

Bukti, semuanya di engine asli dengan Exness tiruan:

| Uji | Sebelum | Sesudah |
|---|---|---|
| Database diperlambat 0,3 dtk per kueri: jeda harga median dan terburuk | 6,95 dan 18,19 dtk | 0,45 dan 1,07 dtk |
| Koneksi ke Exness dibekukan 3 kali | tidak diukur | pulih dalam 7,5 sampai 9,5 dtk |
| Koneksi browser dibekukan 3 kali | tidak terdeteksi | tersambung ulang dalam 9,1 sampai 9,3 dtk |

Batasan:
- Uji database lambat dilakukan tanpa posisi terbuka dan tanpa bot menyala. Saat keduanya aktif masih ada kueri sinkron di jalur order dan penjagaan posisi.
- Ping 4 detik lebih peka. Bila VPS sering sibuk sampai event loop tertahan lebih dari 4 detik, log akan menunjukkan sambung ulang `keepalive ping timeout`.
- Exness yang tetap membalas ping tetapi berhenti mengirim harga masih baru disambung ulang setelah 45 detik, supaya pasar tutup tidak memicu sambung ulang terus.

## Konfirmasi pola candle bertingkat

Dipasang 30 Desember 2026 (`70ea0cc`), baru dicatat di sini 2 Januari 2027. Pola candle dinilai dari beberapa faktor (kualitas candle, tren dan timeframe besar, regime, volume, momentum, lokasi, ruang target, sesi dan spread). Hanya skor 70 ke atas (Grade A) dan 85 ke atas (Grade A+) yang terkonfirmasi di chart. Apakah batas itu memang lebih baik baru bisa dilihat di rapor sinyal.

## Fase A: membuktikan strategi

Permintaan pemilik, 2 Januari 2027. DoD: setiap sinyal dan bot punya angka hasil setelah biaya, jumlah sampel, dan keterangan bila sampelnya belum cukup.

| Bagian | Sekarang | Kode |
|---|---|---|
| Rapor sinyal | Halaman `/rapor`: Rekomendasi Entry dan pola candle dinilai atas 7, 14, atau 30 hari candle asli, per sesi, grade, timeframe, dan jenis pola. Dihitung di server, tanpa order | `app/pybots/signals.py`, `layar/rapor.tsx` |
| Biaya | Spread, komisi akun (atau daftar tarif bila akun tidak mengirimnya), dan selisih harga saat Stop Loss kena yang diukur dari trade bot di akun itu, minimal 5 trade | `app/pybots/evaluate.py` |
| Riwayat uji | Hasil uji disimpan di database dan bisa dibandingkan, lengkap dengan setelan yang dipakai | `app/ledger/store.py`, `layar/hasil.tsx` |
| Dua periode | Setiap hasil dibagi menjadi bagian awal dan akhir. Untung di awal lalu rugi di akhir ditandai mungkin hanya cocok dengan masa lalu | Sama |
| Uji dan sungguhan | Hasil uji bot dibandingkan dengan trade live di rentang yang sama. Selisihnya baru disebut bermasalah bila melebihi yang wajar karena kebetulan | Sama |

Yang tidak dihitung dan ditulis di layar: swap (Exness tidak menyebut satuannya), spread masa lalu (memakai spread saat uji), dan riwayat dinding order book.

## Fase B: keandalan

DoD: server atau engine yang mati diketahui dalam hitungan menit, dan perubahan tampilan tidak mengganggu bot.

| Bagian | Sekarang |
|---|---|
| Pemantau dari luar | `deploy/scripts/detak.sh` mengirim kabar tiap menit. **Pemilik perlu membuat akunnya dan mengisi `PANTAU_URL`**, lihat `docs/deploy.md` bagian 8 |
| Deploy per bagian | Image diberi nama menurut isinya. Yang isinya sama tidak dibangun lagi, dan containernya tidak dinyalakan ulang |
| Test di PR | `ci.yml` kembali, hanya untuk pull request dan tidak menahan deploy |
| Kesehatan server | Halaman `/kesehatan` untuk admin: memori, umur cadangan, ukuran database, dan tiap engine (sambung ulang Exness, umur harga, menyala ulang) |

Cacat aplikasi yang ditemukan dari test lama dan diperbaiki:

| Cacat | Perbaikan |
|---|---|
| Legenda chart menutupi label order, sehingga Stop Loss dan Take Profit di bawahnya tidak bisa digeser | Label selalu di atas legenda |
| Kode klien API ikut termuat di halaman tamu | Pembaca gambar dipindah ke `src/lib/chat-images.ts` |
| Kartu setup pola menutupi label SL di layar 360 px | Di chart kecil hanya faktor yang belum lolos yang disebut |
| Tombol "Tambah nomor" menimpa isian di layar 320 px | Turun ke baris berikutnya |
| Kolom chat kosong terkadang setinggi dua baris | Satu baris selama kosong |
| Uji pemulihan dan test gateway masih menganggap satu engine per pengguna | Mengikuti satu engine per akun Exness |

### Bukti

Semua di mesin uji dengan Exness tiruan, 2 Januari 2027.

| Pemeriksaan | Sebelum | Sesudah |
|---|---|---|
| `pytest` engine | 959 lulus, 1 gagal | 981 lulus |
| `go test -race ./...` gateway | lulus | lulus |
| Unit web | 234 lulus | 238 lulus |
| `pnpm e2e` | 215 lulus, 29 gagal | lulus di CI, ketiga bagian (`24e679f`) |
| `scripts/uji-gateway.sh` | 11 lulus, 2 gagal | 13 lulus |
| `uji-pemulihan.sh` | gagal | 65 tabel sama persis |
| `uji-stack.sh` | belum dijalankan | lulus: deploy web saja mengganti satu container, proses engine tetap sama, rollback kembali, engine mati dikabarkan pada pemeriksaan kedua |

### Belum diuji

- Pembuatan dan pemakaian ulang image di GitHub Actions dan GHCR. Yang sudah dibuktikan hanya bahwa tag baru menunjuk image yang sama di registry lokal.
- Pemantau luar sungguhan. Test memakai penerima lokal.
- Rapor sinyal dengan candle Exness asli, termasuk lamanya dan pemakaian kuota candle.

### Konfirmasi instrumen aktif

Keputusan pemilik, 2 Januari 2027: konfirmasi dikembalikan. Membuka instrumen hanya melihatnya ("Hanya dilihat", Buy dan Sell nonaktif), dan "Jadikan aktif" adalah langkah terpisah dengan konfirmasi. Sejak `e37b514` membuka instrumen langsung mengaktifkannya. Yang dipertahankan dari `e37b514`: instrumen bisa diganti walau masih ada posisi atau pending order, yang tidak ikut berubah.
