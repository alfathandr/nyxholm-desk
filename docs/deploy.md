# Deploy

Versi Fase 4. Semua langkah dijalankan pemilik di VPS. Tidak ada berkas, `.env`, atau container Nyxholm yang diubah.

## Yang dipasang

Satu container `nyxholm_trading_web` di stack Compose sendiri, tersambung ke jaringan `proxy_net` yang sudah ada.

| Path di `app.alfathandr.tech` | Tujuan | Priority Traefik |
|---|---|---|
| `/v1` | Gateway Nyxholm, tidak berubah | 100 |
| `APP_PATH`, sekarang `/nyxtrade` | Aplikasi ini | 50 |
| Sisanya | Web Nyxholm, tidak berubah | 10 |

Container berjalan sebagai uid 65532, filesystem baca saja, tanpa kapabilitas, tanpa volume, dan tanpa rahasia. Browser yang memanggil `/v1`, jadi container ini tidak perlu mencapai gateway.

Cloudflare Access untuk host ini sudah mencakup `/nyxtrade`. Tidak ada aturan Bypass yang perlu ditambah sampai halaman tamu dibuat di Fase 6.

## Host dan path

`APP_HOST` dan `APP_PATH` di `deploy/.env` menentukan alamat aplikasi. `APP_PATH` ikut dipakai saat build, jadi image harus di-build ulang bila diganti.

| `APP_HOST` | `APP_PATH` | Keadaan |
|---|---|---|
| `app.alfathandr.tech` | `/nyxtrade` | Login jalan dengan backend sekarang |
| Host baru, misalnya `trade.alfathandr.tech` | kosong | Aplikasi di root. Login ditolak sampai backend menerima host itu, lihat KB-15. DNS, Cloudflare Access, dan router `/v1` untuk host itu juga perlu dibuat |
| `app.alfathandr.tech` | kosong | Jangan dipakai. Nyxholm lama tidak bisa dibuka |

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

Isi `NYXTRADE_TAG` di `.env` dengan commit yang akan di-build, misalnya hasil `git rev-parse --short HEAD`. Cocokkan `TRAEFIK_CERTRESOLVER` dengan `.env` Nyxholm bila di sana diisi. Lalu:

```bash
docker compose up -d --build --wait
```

## Pemeriksaan

```bash
docker inspect nyxholm_trading_web --format '{{.State.Health.Status}} {{.Config.User}}'
```

Hasil yang benar: `healthy 65532:65532`. Setelah itu buka `https://app.alfathandr.tech/nyxtrade` dan pastikan `https://app.alfathandr.tech` tetap membuka Nyxholm lama.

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

Nyxholm lama tidak terpengaruh. `/nyxtrade` kembali dijawab web lama dengan 404.

## Daftar uji pemilik setelah Fase 4

Versi ini mengirim order sungguhan. Di akun `real`, Buy dan Sell cepat langsung terkirim saat ditekan. Mulai dari bagian demo. Untuk bagian real pakai 0,01 lot. Catat nomor yang gagal beserta screenshot.

### Membaca data

| No | Langkah | Hasil yang benar |
|---|---|---|
| 1 | Buka aplikasi di browser yang sudah masuk ke Nyxholm | Langsung ke Beranda, tanpa login lagi |
| 2 | Keluar lewat menu pemilih akun, lalu masuk dengan passkey | Masuk berhasil, dan Nyxholm lama ikut keluar lalu masuk |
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
