# Deploy

Versi awal dari Fase 3. Semua langkah dijalankan pemilik di VPS. Tidak ada berkas, `.env`, atau container Nyxholm yang diubah.

## Yang dipasang

Satu container `nyxholm_trading_web` di stack Compose sendiri, tersambung ke jaringan `proxy_net` yang sudah ada.

| Path di `app.alfathandr.tech` | Tujuan | Priority Traefik |
|---|---|---|
| `/v1` | Gateway Nyxholm, tidak berubah | 100 |
| `/nyxtrade` | Aplikasi ini | 50 |
| Sisanya | Web Nyxholm, tidak berubah | 10 |

Container berjalan sebagai uid 65532, filesystem baca saja, tanpa kapabilitas, tanpa volume, dan tanpa rahasia. Browser yang memanggil `/v1`, jadi container ini tidak perlu mencapai gateway.

Cloudflare Access untuk host ini sudah mencakup `/nyxtrade`. Tidak ada aturan Bypass yang perlu ditambah sampai halaman tamu dibuat di Fase 6.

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

## Daftar uji pemilik sebelum Fase 4

Versi ini tidak bisa mengirim order, mengubah bot, atau mengganti mode, jadi aman dibuka saat akun `real` berjalan. Catat nomor yang gagal beserta screenshot.

| No | Langkah | Hasil yang benar |
|---|---|---|
| 1 | Buka `/nyxtrade` di browser yang sudah masuk ke Nyxholm | Langsung ke Beranda, tanpa login lagi |
| 2 | Keluar lewat menu pemilih akun, lalu masuk dengan passkey | Masuk berhasil, dan Nyxholm lama ikut keluar lalu masuk |
| 3 | Bandingkan ekuitas, PnL hari ini, floating, dan posisi dengan Nyxholm lama | Angkanya sama |
| 4 | Lihat label akun di Beranda, Pasar, Terminal, Bot, dan AI | Live saat akun `real`, Demo Sim saat `demo_sim` |
| 5 | Bandingkan chart M5 dan H1 XAUUSD dengan Nyxholm lama | Candle, level, dan harga terakhir sama |
| 6 | Di Terminal, pilih BTCUSD | Tertulis "Hanya dilihat", dan instrumen aktif di Nyxholm lama tidak berubah |
| 7 | Klik posisi yang sedang berjalan | Garis SL, TP, BE, SL+, dan Trailing sesuai Nyxholm lama |
| 8 | Bandingkan status, mode, dan PnL keempat bot | Sama dengan Nyxholm lama |
| 9 | Matikan internet 10 detik, lalu nyalakan | Muncul pita offline, lalu harga bergerak lagi tanpa memuat ulang |
| 10 | Biarkan terbuka sampai sesi Cloudflare Access habis | Muncul tombol "Muat ulang", dan login Access muncul setelah ditekan |
| 11 | Buka di ponsel dan tablet, tegak dan mendatar | Tidak ada bagian terpotong, tombol mudah ditekan |
| 12 | Tekan tombol Buy, Sell, Tutup, dan saklar bot | Tidak ada yang bereaksi |
