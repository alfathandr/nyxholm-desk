# Deploy

Versi Fase 5. Semua langkah dijalankan pemilik di VPS. Tidak ada berkas, `.env`, atau container Nyxholm yang diubah.

## Yang dipasang

Satu container `nyxholm_trading_web` di stack Compose sendiri, tersambung ke jaringan `proxy_net` yang sudah ada.

| Alamat | Tujuan |
|---|---|
| `<host baru>/v1/auth`, `/v1/trading`, `/v1/public/trading` | Gateway Nyxholm yang sudah berjalan |
| `<host baru>` sisanya | Aplikasi ini |
| `app.alfathandr.tech` | Nyxholm lama, tidak berubah |

Container berjalan sebagai uid 65532, filesystem baca saja, tanpa kapabilitas, tanpa volume, dan tanpa rahasia. Traefik yang meneruskan `/v1`, jadi container ini tidak perlu mencapai gateway.

`APP_HOST` tidak boleh `app.alfathandr.tech`. Bila terisi begitu, router aplikasi ini tidak aktif dan Nyxholm lama tetap terbuka.

## Cloudflare untuk host baru

1. DNS: record `A` host baru ke IP VPS, status Proxied, sama seperti `app.alfathandr.tech`.
2. Zero Trust, Access, Applications: tambahkan host baru sebagai domain kedua di aplikasi Access milik `app.alfathandr.tech`. Jangan membuat aplikasi Access baru, karena gateway hanya menerima satu AUD.

Setelah dua langkah ini halaman `/login` terbuka, tetapi login masih ditolak dengan pesan "Server Nyxholm belum menerima login dari alamat ini." sampai backend menerima host baru. Rinciannya di KB-15 (`kebutuhan-backend.md`).

Bila aplikasi tidak bisa dipasang di Android atau ikonnya kosong, layanan pemasangan Chrome mungkin tertahan Access. Tambahkan policy Bypass hanya untuk `/manifest.webmanifest`, `/icon-192.png`, `/icon-512.png`, dan `/icon-maskable-512.png` di host baru. Isinya hanya nama aplikasi dan logo.

## Pemasangan pertama

```bash
git clone https://github.com/alfathandr/Nyxholm-Trading.git ~/docker-deployment/nyxholm-trading
```

```bash
cd ~/docker-deployment/nyxholm-trading/deploy && cp .env.example .env
```

Selama pull request belum digabung, pindah dulu ke branch-nya:

```bash
git switch claude/focused-babbage-2v6oua
```

Isi `APP_HOST` di `.env` dengan host baru, dan `NYXTRADE_TAG` dengan commit yang akan di-build, misalnya hasil `git rev-parse --short HEAD`. Cocokkan `TRAEFIK_CERTRESOLVER` dengan `.env` Nyxholm bila di sana diisi. Lalu:

```bash
docker compose up -d --build --wait
```

## Pemeriksaan

```bash
docker inspect nyxholm_trading_web --format '{{.State.Health.Status}} {{.Config.User}}'
```

Hasil yang benar: `healthy 65532:65532`. Setelah itu buka host baru, pastikan `/login` tampil, dan pastikan `https://app.alfathandr.tech` tetap membuka Nyxholm lama.

## Versi baru

```bash
git pull
```

Ganti `NYXTRADE_TAG` ke commit baru, lalu jalankan lagi `docker compose up -d --build --wait`. Image lama tetap tersimpan dengan tag lama.

## Kembali ke versi sebelumnya

Isi `NYXTRADE_TAG` dengan tag lama, lalu:

```bash
docker compose up -d --no-build --wait
```

Untuk mencabut aplikasi ini sepenuhnya:

```bash
docker compose down
```

Nyxholm lama tidak terpengaruh.

## Daftar uji pemilik setelah Fase 4

Semua langkah di bawah butuh KB-15, karena tanpa itu login ditolak.

Versi ini mengirim order sungguhan. Di akun `real`, Buy dan Sell cepat langsung terkirim saat ditekan. Mulai dari bagian demo. Untuk bagian real pakai 0,01 lot. Catat nomor yang gagal beserta screenshot.

### Membaca data

| No | Langkah | Hasil yang benar |
|---|---|---|
| 1 | Buka host baru, masuk, tutup tab, lalu buka lagi | Pertama ke `/login`, setelah masuk ke `/`, kunjungan berikutnya langsung ke `/` |
| 2 | Keluar lewat menu pemilih akun | Kembali ke `/login`. Nyxholm lama tetap masuk, karena sesinya terpisah per host |
| 3 | Bandingkan ekuitas, PnL, posisi, dan chart M5 dengan Nyxholm lama | Sama |
| 4 | Matikan internet 10 detik, lalu nyalakan | Semua tombol aksi terkunci, lalu terbuka lagi setelah harga bergerak |
| 5 | Biarkan terbuka sampai sesi Cloudflare Access habis | Muncul tombol "Muat ulang", dan login Access muncul setelah ditekan |

### Demo Simulator

| No | Langkah | Hasil yang benar |
|---|---|---|
| 6 | Buy cepat 0,01 lot | Satu posisi, SL sama dengan angka di bawah tombol |
| 7 | Ubah SL dan TP, tekan "SL ke entry", lalu tutup | Perubahan terlihat di aplikasi ini dan Nyxholm lama |
| 8 | Nyalakan satu bot di mode Demo Sim, jeda, lanjutkan, matikan | Status sama di Nyxholm lama |
| 9 | Chat: tanya posisi sekarang | Jawaban muncul bertahap |

### Akun Exness

| No | Langkah | Hasil yang benar |
|---|---|---|
| 10 | Ganti profile ke akun Exness | Diminta konfirmasi, lalu label Live muncul di semua layar |
| 11 | Buy cepat 0,01 lot, klik ganda | Satu posisi di aplikasi Exness, SL dan TP terpasang |
| 12 | Ubah SL dan TP | Angka yang sama di aplikasi Exness |
| 13 | Tutup posisi | Hilang di Exness, muncul di Riwayat dengan harga entry dan exit |
| 14 | Coba lot di atas batas risiko | Ditolak dengan alasan berbahasa Indonesia, tidak ada order di Exness |
| 15 | Nyalakan satu bot di mode Live | Diminta konfirmasi dulu, dan status Live sama di Nyxholm lama |
| 16 | "Stop bot", pilih "Hentikan bot saja" | Bot dijeda, AI Autopilot mati, posisi tetap terbuka |
| 17 | "Stop bot", pilih "Tutup semua posisi" | Semua posisi tertutup, trading terkunci sampai "Buka kunci trading" ditekan |

## Daftar uji PWA

Nomor 21 sampai 26 butuh login, jadi menunggu KB-15.

### Android, Chrome

| No | Langkah | Hasil yang benar |
|---|---|---|
| 18 | Buka host baru, periksa tab dan layar login | Tidak ada pita ajakan memasang dari Chrome |
| 19 | Menu Chrome, "Tambahkan ke layar utama", lalu pasang | Ikon tulisan Nyxholm putih di latar gelap, tidak terpotong |
| 20 | Mode pesawat, buka dari ikon | Halaman "Anda sedang offline". "Coba lagi" berhasil setelah internet kembali |
| 21 | Buka dari ikon, lalu masuk | Tanpa bilah alamat. Login Access dan passkey selesai di dalam aplikasi |
| 22 | Menu akun, "Pasang aplikasi", di Chrome biasa | Dialog pemasangan Chrome muncul |
| 23 | Tekan lama ikon | Pintasan Terminal, Bot, dan AI |
| 24 | Terminal: isi lot, tarik layar ke bawah | Keyboard tidak menutupi kolom, halaman tidak memuat ulang |
| 25 | Pindah ke aplikasi lain 1 menit, lalu kembali | Buy dan Sell terkunci sesaat, lalu terbuka dengan harga baru |
| 26 | Pasang versi baru di VPS saat aplikasi terbuka, pindah aplikasi, lalu kembali | Pita "Versi baru tersedia". Isi tiket tidak hilang sampai "Muat ulang" ditekan |

### iPhone dan iPad, Safari

| No | Langkah | Hasil yang benar |
|---|---|---|
| 27 | Menu akun, "Pasang aplikasi" | Petunjuk menu Bagikan muncul |
| 28 | Ikuti petunjuk, buka dari layar utama | Ikon benar, tanpa bilah Safari, diminta login sekali lagi |
| 29 | Masuk dengan passkey di aplikasi yang terpasang | Berhasil, dan login Access tidak pindah ke Safari |
| 30 | Periksa semua layar tegak dan mendatar | Tidak ada tombol di balik poni atau garis bawah |
| 31 | Ketik di chat dan kolom lot | Layar tidak membesar sendiri, kolom terlihat di atas keyboard |
| 32 | Ulangi nomor 20, 25, dan 26 | Sama |

## Daftar uji berbagi gambar

Tidak ada langkah yang mengirim order. Ulangi di Android, iPhone, dan desktop.

| No | Langkah | Yang harus terjadi |
|---|---|---|
| B1 | Tombol Bagikan di Beranda, pilih "7 hari" | Angkanya sama dengan kartu Performa. Tidak ada dolar, nama akun, atau nomor akun |
| B2 | Tekan "Bagikan" di ponsel | Menu berbagi terbuka dengan satu gambar PNG |
| B3 | Tekan "Bagikan" di desktop | Menu berbagi terbuka, atau pesan "Gambar disalin" dan gambar bisa ditempel |
| B4 | Tekan "Simpan" | Gambar masuk ke unduhan, 1080 x 1350, atau 1080 x 1920 untuk Story |
| B5 | Bagikan satu posisi berjalan dan satu trade dari Riwayat | Arah, harga, pembuat, dan label Live atau Demo Sim sesuai |
| B6 | Bagikan trade yang ditutup bot Python | R, SL, dan TP sama dengan catatan bot di Nyxholm lama |
