# Rencana backend

Disusun 26 Desember 2026 (WIB). Acuan kode: `alfathandr/nyxholm` commit `0758d1b` dan `alfathandr/nyxholm-trading` commit `f3bfb86`. Disetujui pemilik pada hari yang sama. Kemajuan tiap fase ada di `docs/status.md`.

## 1. Tujuan

Aplikasi trading yang berdiri sendiri. Nyxholm lama menjadi tempat eksperimen dan tidak disentuh. Alamat `trade.alfathandr.tech` dipakai aplikasi ini sejak Fase 7, karena pemilik sudah berhenti memakai aplikasi lama di sana.

## 2. Keputusan pemilik

| Kode | Keputusan |
|---|---|
| D1 | Gateway Go dan engine Python dari repo lama, web Next.js dari `nyxholm-trading` |
| D2 | **Salin kode yang sudah ada. Tulis ulang hanya bila memang harus berbeda** |
| D3 | Mode shadow dan demo sim dihapus. Uji coba memakai akun demo Exness |
| D4 | PostgreSQL |
| D5 | Login email dan password. Tanpa Cloudflare Access, OTP, passkey, atau verifikasi tambahan. Order langsung terkirim |
| D6 | Dua role: `admin` (pemilik) dan `user` (teman). Tidak ada batas jumlah pengguna |
| D7 | Bot yang dibawa: MM Hunter dan Trend Runner. AI Autopilot tetap ada, hanya untuk admin |
| D8 | Admin memilih bot mana yang muncul di halaman tiap pengguna. Pengguna sendiri yang menyalakan bot dan mengatur lot serta risikonya |
| D9 | Semua fitur berbiaya AI hanya untuk admin |
| D10 | Setiap pengguna memakai akun Exness sendiri |
| D11 | Admin bisa melihat saldo dan PnL pengguna untuk membantu analisa |
| D12 | Riwayat tersimpan per akun Exness. Ganti akun, riwayatnya berganti. Kembali ke akun lama, riwayatnya muncul lagi |
| D13 | Notifikasi WhatsApp dikirim ke nomor pemilik akun itu sendiri, lewat OpenWA |
| D14 | Halaman koneksi Hermes dan OpenWA hanya untuk admin |
| D15 | Halaman tamu tetap ada |
| D16 | Repo terpisah. Alamat uji terpisah diganti `trade.alfathandr.tech` oleh pemilik, 28 Desember 2026 |
| D17 | Pengguna mendaftar sendiri. Akun pertama otomatis admin, berikutnya pengguna biasa. Lupa dan ganti password memakai kode lewat OpenWA |
| D18 | Order manual tanpa batas jumlah, waktu, dan rugi harian, dan boleh tanpa Stop Loss. Aksi manual tidak memberi notifikasi, kecuali trigger yang kena |
| D19 | Pengguna yang diizinkan admin bisa mengimpor bot dari JSON: 5 tersimpan, 2 aktif bersamaan. Boleh di akun real dengan peringatan, keputusannya di pengguna. Bot impor hanya terlihat oleh pembuatnya dan admin. Semua bot dan AI bisa dijadwalkan per hari dan jam, punya preset modal, dan setiap batas risikonya bisa diatur atau dimatikan |
| D20 | Setiap akun Exness punya jurnal trading sendiri yang rinci dan mudah dibaca. Admin bisa membacanya |
| D21 | Bagian lama yang tidak dipakai layar dihapus. Ditambah: alarm harga, peringatan margin, label margin tinggi, lot dari risiko, salin bot JSON, hapus akun pengguna, pengaturan jeda berita per bot, dan uji bot di data lampau. |
| D22 | XAGUSD, GBPUSD, dan USDJPY ditambahkan langsung, tidak menunggu uji akun demo |

Anggapan yang belum dibantah pemilik: admin hanya melihat akun pengguna dan tidak bisa mengirim order di sana, halaman pengguna memberi tahu bahwa admin bisa melihat datanya, chart tamu mengambil data dari engine admin, dan riwayat dari Nyxholm lama tidak dipindahkan.

## 3. Bentuk sistem

```
Browser ── Traefik ─┬─ /      web (Next.js)
                    └─ /v1    gateway (Go) ─┬─ PostgreSQL
                                            ├─ OpenWA, Hermes
                                            └─ engine (Python)
                                               ├─ proses pengguna A ── Exness akun A
                                               ├─ proses pengguna B ── Exness akun B
                                               └─ ...
```

- **Satu proses engine per pengguna.** `TradingRuntime` memegang satu akun aktif, satu instrumen aktif, dan satu kill switch. Menjalankannya terpisah membuat kodenya bisa disalin tanpa dibongkar, dan gangguan di satu proses tidak menghentikan pengguna lain.
- **Satu container engine dengan pengawas proses.** Pengawas menyalakan proses saat pengguna menghubungkan akun, menyalakannya lagi bila mati, dan menghentikannya saat akun dilepas. Gateway tidak perlu akses ke Docker, karena akses itu setara root di VPS.
- **Gateway memilih proses dari sesi login**, bukan dari parameter permintaan. Pengguna tidak bisa menunjuk engine orang lain.
- **Tiap proses punya token internal sendiri** untuk mengambil kredensial Exness, sehingga satu proses tidak bisa mengambil kredensial pengguna lain.
- Engine tetap di jaringan internal dan keluar lewat proxy CONNECT gateway, seperti sekarang.

### Struktur folder

```
apps/web              frontend beserta dokumen dan desainnya
apps/gateway          Go
apps/trading-engine   Python
api/                  openapi.yaml, dipangkas
deploy/         compose dan skrip
docs/
```

Nama folder sama dengan repo lama, supaya perbaikan dari sana bisa disalin per commit.

Fitur dari `nyxholm-trading` digabungkan dengan `git merge -X subtree=apps/web`. Cara ini sudah diuji. Hanya `CLAUDE.md`, `README.md`, `.github`, dan `deploy` yang bentrok, karena berkas itu ada di akar repo ini. Untuk keempatnya, versi repo ini yang dipakai.

## 4. Kode yang disalin

Baris tanpa test, dihitung dari commit acuan.

| Asal | Baris | Perlakuan |
|---|---|---|
| Engine: `runtime.py`, `ledger`, `exness`, `risk`, `bot`, `pybots`, `strategies`, `schemas`, `api`, `chat`, `ai`, `market_data` | sekitar 49.700 | Disalin beserta test-nya |
| Engine: `simulator` | 2.115 | Pindah ke folder test. 34 dari 69 berkas test memakai `demo_sim` |
| Engine: `backtest`, `research`, `mcp` | sekitar 7.900 | Tidak dibawa sejauh mungkin. `runtime.py`, `bot/desk.py`, dan `ledger/season.py` (sudah dihapus, D21) masih mengimpor sebagian, jadi bagian itu dipisahkan dulu di Fase 2 |
| Gateway: `tradingx`, `server/trading*`, `exnessacct`, `crypto`, `egress`, `middleware`, `problem`, `logx`, `audit` | sekitar 13.600 | Disalin |
| Gateway: `hermesx`, `wax`, `integrations` | sekitar 6 ribu | Hanya bagian koneksi, chat, dan pengiriman pesan |
| Gateway: `auth` | 2.312 | Sesi, token, dan pembatas percobaan disalin. Passkey, perangkat, dan Access diganti email dan password |
| Gateway: mail, SSH, SFTP, vault, Drive, Cloudflare, GitHub, pendapatan, planner, monitor | - | Tidak dibawa |
| Web | seluruhnya | Disalin. Layar login, akun, dan pengaturan disesuaikan |

Aturan menyalin:
1. Commit pertama tiap bagian adalah salinan apa adanya dengan test lulus. Perubahan menyusul di commit terpisah, supaya bedanya terbaca.
2. Nama, bentuk JSON, dan path `/v1` tidak diubah tanpa alasan, supaya frontend yang ada tetap cocok.
3. Bagian yang tidak dibawa dihapus utuh beserta test-nya, bukan dimatikan dengan sakelar.

## 5. Hak akses

Diperiksa di gateway pada setiap permintaan. Layar hanya mengikuti hasilnya.

| Kemampuan | admin | user | tamu |
|---|---|---|---|
| Order manual, posisi, riwayat, kill switch di akun sendiri | Ya | Ya | Tidak |
| Akun Exness dan nomor WhatsApp sendiri | Ya | Ya | Tidak |
| MM Hunter, Trend Runner | Ya | Yang diizinkan admin | Tidak |
| Rekomendasi Entry dan indikator chart | Ya | Ya | Ya |
| AI Autopilot, chat, Rencana AI, pengawasan posisi bot oleh AI | Ya | Tidak | Tidak |
| Saldo, posisi, PnL, dan riwayat pengguna lain | Lihat saja | Tidak | Tidak |
| Kelola pengguna dan izin bot | Ya | Tidak | Tidak |
| Koneksi Hermes dan OpenWA | Ya | Tidak | Tidak |

- Pengawasan posisi bot oleh AI (`pybots/autopilot_guard.py`) memanggil AI dari dalam bot Python. Selain ditolak di gateway, proses engine milik `user` dijalankan tanpa alamat dan kunci AI, jadi tidak ada jalur yang bisa memakai biaya AI.
- Izin bot dicabut: bot berhenti membuka posisi baru, posisi yang terbuka tetap dijaga bot itu sampai tertutup.
- Pengguna dinonaktifkan: sesinya dicabut dan bot berhenti membuka posisi baru. Posisi terbuka tidak ditutup otomatis, dan admin melihat peringatan bila masih ada.
- Kredensial Exness pengguna tidak bisa dibaca siapa pun lewat aplikasi, termasuk admin.

## 6. Login

1. Pendaftaran terbuka. Akun pertama otomatis menjadi admin, berikutnya pengguna biasa (D17). Admin juga bisa membuat pengguna dari aplikasi.
2. Password minimal 12 karakter, disimpan dengan Argon2id.
3. Sesi memakai kode lama: access token 15 menit di memori, cookie refresh `HttpOnly`, `Secure`, `SameSite=Strict`. Diperpanjang selama dipakai, 30 hari bila diingat.
4. Percobaan gagal dibatasi per email dan per IP, dengan jeda yang makin lama. Pesan gagal tidak menyebut apakah emailnya terdaftar.
5. Lupa password: kode sekali pakai dikirim ke WhatsApp pengguna. Bila OpenWA tidak tersambung, admin membuat password baru untuk pengguna, dan password admin direset dengan perintah di server.
6. Halaman akun menampilkan perangkat yang masuk dan tombol keluar dari semua perangkat.

Password menjadi satu-satunya kunci ke akun uang sungguhan. Risiko ini diterima pemilik (D5).

## 7. Database

Satu server PostgreSQL dengan dua jenis skema.

**Skema `app`, milik gateway:**

| Tabel | Isi |
|---|---|
| `users` | email, hash password, role, status, nama |
| `sessions` | keluarga sesi, hash token refresh, perangkat, kedaluwarsa |
| `login_attempts` | pembatas percobaan |
| `bot_access` | pengguna dan bot yang diizinkan |
| `exness_accounts` | dari tabel lama, ditambah `user_id`. Kredensial disegel AES-256-GCM |
| `connections` | Hermes dan OpenWA. Kunci disegel, tidak dikirim balik ke browser |
| `notification_settings` | nomor WhatsApp dan jenis notifikasi per pengguna |
| `audit_log` | login, perubahan izin, perubahan koneksi, pengambilan kredensial |

**Skema `engine_<id>`, satu per pengguna:** tabel engine yang sudah ada, tanpa tabel demo dan shadow. Tiap skema punya pengguna database sendiri, jadi proses A tidak bisa membaca data B walaupun ada kesalahan query. Tabel konfigurasi bot lama berkunci `bot_id` tanpa pemilik, sehingga satu skema per pengguna juga menghindari perubahan kunci di puluhan tabel. Riwayat di dalamnya sudah dipisah dengan `account_key`, sesuai D12.

Perpindahan dari SQLite di engine:
- Koneksi dibuka di tiga tempat (`ledger/store.py`, `backtest/storage.py`, `research/wiring.py`), dan 12 berkas memakai `sqlite3`.
- Satu modul koneksi menyediakan antarmuka yang sama (`execute`, `fetchone`, `row["kolom"]`), supaya pemanggilnya tidak ditulis ulang.
- Yang diubah hanya SQL khusus SQLite: `INSERT OR IGNORE` dan `OR REPLACE` (19), `PRAGMA` (25), `strftime` (8), `AUTOINCREMENT` (5), `rowid`, `lastrowid`, dan `sqlite_master`.
- SQLite melayani satu penulis pada satu waktu. Di PostgreSQL jaminan itu hilang, jadi setiap baca lalu tulis pada posisi, order, dan risiko diperiksa satu per satu.

Backup: `pg_dump` terenkripsi setiap hari, disimpan di luar VPS. Pemulihannya diuji sebelum akun real dipakai.

## 8. Layar baru dan yang berubah

| Layar | Isi |
|---|---|
| Masuk, Daftar, Lupa password | Email dan password, nomor WhatsApp, kode, tautan ke halaman tamu |
| Belum ada akun Exness | Langkah menghubungkan akun. Order dan bot nonaktif. Menggantikan demo sim |
| Pengguna (admin) | Buat, nonaktifkan, reset password, pilih bot, saldo dan PnL ringkas, status engine, pemakaian memori |
| Detail pengguna (admin) | Posisi, riwayat, dan performa, lihat saja |
| Koneksi (admin) | Hermes: alamat, API key, model, profil. OpenWA: alamat, API key, sesi. Masing-masing dengan tombol tes |
| Notifikasi | Nomor WhatsApp sendiri, jenis notifikasi, tombol kirim pesan uji |

Label Demo atau Real mengikuti jenis akun Exness dan selalu terlihat. Komponen memakai yang sudah ada.

## 9. Kapasitas

VPS 8 GB dengan sekitar 3,2 GB kosong menurut pemilik.

| Bagian | Batas |
|---|---|
| Engine | 512 MB per pengguna |
| Gateway | 512 sampai 768 MB |
| PostgreSQL | 512 MB |

Satu proses engine lama yang menganggur tanpa akun memakai sekitar 88 MB (diukur di sesi ini). Pemakaian dengan akun tersambung, data harga berjalan, dan bot aktif belum diukur, jadi angka 512 MB masih batas aman dari compose lama. Aplikasi tidak membatasi jumlah pengguna. Bila memori VPS tidak cukup, engine baru tidak dinyalakan dan admin mendapat keterangannya, supaya engine yang sedang menjaga posisi tidak ikut mati.

## 10. Fase

Tiap fase berhenti untuk konfirmasi pemilik.

| Fase | Isi | DoD |
|---|---|---|
| 0 | Repo dan dokumen ini | Pemilik menyetujui rencana |
| 1 | Monorepo: pindah web ke `apps/web`, salin engine dan gateway apa adanya, CI ketiganya | Semua test asal lulus di repo ini. Percobaan menggabungkan perubahan dari `nyxholm-trading` berhasil |
| 2 | Pangkas: modul bukan trading, shadow, demo sim, Hyper Scalper | Test yang tersisa lulus dengan Exness tiruan. Tidak ada sebutan mode itu di aplikasi. Chart dan Rekomendasi Entry tetap sama |
| 3 | PostgreSQL di gateway dan engine | Seluruh test berjalan di PostgreSQL. Test order bersamaan tidak menghasilkan order ganda. Backup dan pemulihan berhasil |
| 4 | Login, role, halaman Pengguna | Setiap endpoint diuji untuk admin, user, dan tamu. Pembatas percobaan dan pencabutan sesi terbukti |
| 5 | Engine per pengguna, akun Exness, tampilan admin | Dua pengguna dengan dua akun tiruan berjalan bersamaan tanpa data tercampur. Satu engine dimatikan, yang lain tetap jalan. Ganti akun dan kembali, riwayatnya benar |
| 6 | Koneksi Hermes dan OpenWA, notifikasi per pengguna | Notifikasi hanya sampai ke pemilik akun. `user` tidak bisa memicu panggilan AI dari jalur mana pun |
| 7 | Pasang di `trade.alfathandr.tech` dengan akun demo Exness, 1 sampai 2 minggu | Bot membuka dan menutup posisi sungguhan di akun demo. Tidak ada selisih dengan riwayat Exness. Memori terukur |
| 8 | Pindah ke akun real | Tidak ada posisi terbuka saat pindah. Cara kembali ke versi lama sudah dicoba |

## 11. Risiko

| Risiko | Penanganan |
|---|---|
| Dua engine di satu akun Exness saling mengubah posisi | Akun yang dipakai di sini dilepas dulu dari Nyxholm lama. Satu nomor akun Exness hanya boleh terdaftar pada satu pengguna |
| Menghapus demo sim merusak bagian lain, karena disebut di 23 berkas engine | Simulator tetap dipakai test, dan penghapusan dilakukan bertahap per berkas |
| Perilaku baca dan tulis bersamaan berubah setelah pindah dari SQLite | Fase tersendiri dengan test khusus |
| Exness membatasi permintaan per IP, dan semua pengguna memakai IP yang sama | Belum diketahui batasnya. Diukur di Fase 7 |
| Perbaikan di repo lama tidak otomatis masuk | Commit acuan dicatat, dan pembaruan yang diperlukan disalin per commit |
| Hermes atau OpenWA mati | Order dan bot tidak bergantung padanya. Notifikasi yang gagal dicatat |

## 12. Yang perlu disiapkan pemilik

| Kapan | Yang disiapkan |
|---|---|
| Fase 7 | DNS `trade.alfathandr.tech`, secret deploy di repo ini, akun demo Exness beserta API key, alamat dan kunci OpenWA dan Hermes |
| Fase 8 | Waktu pindah tanpa posisi terbuka |

Tidak ada kunci atau password yang dikirim lewat chat. Semuanya diisi langsung di aplikasi atau di VPS.
