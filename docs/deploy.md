# Deploy

Pengaturan GitHub, Cloudflare, dan VPS dijalankan pemilik. Setelah itu deploy berjalan dari GitHub Actions ke `~/docker-deployment/nyxholm-trading`. Tidak ada berkas, `.env`, atau container Nyxholm yang diubah.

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

Host baru harus ada di aplikasi Access yang sama. Tanda sudah benar: membuka host baru di jendela privat menampilkan halaman Cloudflare yang meminta email dan kode OTP, bukan langsung `/login`.

Lalu isi `NYX_EXTRA_ORIGINS=https://<host baru>` di `.env` Nyxholm dan jalankan ulang gateway-nya.

| Pesan di `/login` | Sebab |
|---|---|
| "Email Anda belum diverifikasi Cloudflare Access" | Host baru belum masuk aplikasi Access itu, atau dibuatkan aplikasi Access sendiri dengan AUD lain |
| "Server Nyxholm belum menerima login dari alamat ini" | `NYX_EXTRA_ORIGINS` belum terisi, salah tulis, atau gateway belum dijalankan ulang |

Passkey terikat ke `app.alfathandr.tech`. Di host baru, "Masuk dengan passkey" membuka layar persetujuan, dan "Setujui di perangkat ini" menyelesaikannya di tab Nyxholm. Passkey langsung di host baru butuh KB-15 tahap 2.

Bila aplikasi tidak bisa dipasang di Android atau ikonnya kosong, layanan pemasangan Chrome mungkin tertahan Access. Tambahkan policy Bypass hanya untuk `/manifest.webmanifest`, `/icon-192.png`, `/icon-512.png`, dan `/icon-maskable-512.png` di host baru. Isinya hanya nama aplikasi dan logo.

### Halaman tamu

Halaman tamu hanya bisa dibuka umum setelah path ini dilewatkan dari Access. Sebelumnya, pengunjung tetap melihat halaman email dan OTP.

Zero Trust, Access, Applications, buat satu aplikasi self-hosted baru khusus Bypass, misalnya bernama "Nyxholm Trading tamu". Isi empat alamat ini di host baru, lalu beri satu policy dengan Action `Bypass` dan Include `Everyone`:

- `<host baru>/tamu`
- `<host baru>/tamu/*`
- `<host baru>/_next/static/*`
- `<host baru>/v1/public/trading/*`

Yang menentukan adalah **Action** policy, bukan namanya. Bila Action-nya `Allow`, `/_next/static/*` ikut diminta login dan halaman tampil putih. Bila `/v1/auth` atau `/v1/trading` ikut di-Bypass, bukti login tidak diteruskan ke gateway dan muncul "Email Anda belum diverifikasi Cloudflare Access". Empat path ini boleh juga ditambahkan ke aplikasi Bypass yang sudah ada.

Path yang lebih spesifik didahulukan Cloudflare, jadi aplikasi Access utama tidak perlu diubah dan host baru tetap ada di sana. Jangan menambahkan path lain, terutama `/`, `/login`, `/v1/*`, dan `/v1/trading/*`.

Periksa di jendela privat: `https://<host baru>/tamu` langsung menampilkan halaman tamu, sedangkan `https://<host baru>/` tetap meminta email.

Saklar chart publik di Nyxholm lama juga mematikan halaman tamu.

## GitHub

Polanya sama dengan Nyxholm. Push ke `main`, termasuk saat pull request digabung, langsung men-deploy. Selesaikan bagian ini dan bagian VPS sebelum menggabungkan PR pertama. Bila secret belum ada, job deploy gagal dengan pesan jelas dan VPS tidak tersentuh.

1. Settings, Actions, General: izinkan Actions. Workflow permissions cukup "Read repository contents".
2. Settings, Environments, buat `production`. Isi nilainya sama dengan repo Nyxholm, karena VPS dan penggunanya sama. Secret di repo Nyxholm tidak terbagi ke repo ini, jadi harus diisi lagi.

| Jenis | Nama | Isi |
|---|---|---|
| Secret | `VPS_HOST` | IP atau hostname VPS |
| Secret | `VPS_USER` | Pengguna SSH yang menjalankan Docker |
| Secret | `VPS_SSH_KEY` | Kunci privat SSH untuk deploy |
| Secret | `VPS_KNOWN_HOSTS` | Keluaran `ssh-keyscan -t ed25519 <VPS>`, sidik jarinya sudah dicocokkan |
| Variable, opsional | `VPS_DEPLOY_DIR` | Bawaan `docker-deployment/nyxholm-trading`, relatif terhadap home |
| Variable, opsional | `VPS_PORT` | Bawaan `22` |
| Variable, opsional | `APP_URL` | Alamat aplikasi, tampil sebagai tautan di GitHub |
| Variable, opsional | `HEALTH_URL` | Alamat yang harus menjawab 200 setelah deploy. Kosongkan bila hostnya di belakang Cloudflare Access, karena yang dijawab adalah pengalihan login |

GitHub tidak menampilkan isi secret lama. Bila kunci privatnya tidak disimpan, buat pasangan kunci baru khusus repo ini dan tambahkan kunci publiknya ke `~/.ssh/authorized_keys` di VPS:

```bash
ssh-keygen -t ed25519 -f nyxholm-trading-deploy -C "gha-nyxholm-trading" -N ""
```

Yang dijalankan workflow:

| Workflow | Kapan | Isi |
|---|---|---|
| `ci.yml` | Pull request | Lint, typecheck, unit, build, e2e, axe, dan image dijalankan seperti di produksi |
| `deploy.yml` | Push ke `main` | `ci.yml`, image ke `ghcr.io/alfathandr/nyxholm-trading-web`, salin compose dan skrip ke VPS, `deploy.sh`, health check |
| `deploy.yml`, Run workflow | Manual | Kosong untuk commit terbaru, atau SHA lama untuk kembali |

## Pemasangan pertama di VPS

```bash
mkdir -p ~/docker-deployment/nyxholm-trading
```

Buat `~/docker-deployment/nyxholm-trading/.env` berisi satu baris, ganti dengan host baru:

```bash
echo "APP_HOST=<host baru>" > ~/docker-deployment/nyxholm-trading/.env
```

Tambahkan `TRAEFIK_CERTRESOLVER` hanya bila diisi juga di `.env` Nyxholm. `NYXTRADE_TAG` diisi otomatis.

Image-nya privat. Bila Docker di VPS belum login ke GHCR, atau tokennya hanya untuk paket Nyxholm, login dengan token `read:packages`:

```bash
docker login ghcr.io -u alfathandr
```

Setelah itu gabungkan PR. Berkas compose dan skrip disalin oleh workflow, jadi repo tidak perlu di-clone di VPS.

## Pemeriksaan

```bash
docker inspect nyxholm_trading_web --format '{{.Config.Image}} {{.State.Health.Status}} {{.Config.User}}'
```

Hasil yang benar: tag `sha-<commit>`, `healthy`, dan `65532:65532`. Setelah itu buka host baru, pastikan `/login` tampil, dan pastikan `https://app.alfathandr.tech` tetap membuka Nyxholm lama.

## Kembali ke versi sebelumnya

Bila versi baru tidak sehat dalam 150 detik, `deploy.sh` kembali sendiri ke versi sebelumnya dan workflow ditandai gagal.

Untuk kembali karena alasan lain, buka Actions, `deploy`, Run workflow, lalu isi SHA lengkap versi lama. Langsung dari VPS juga bisa:

```bash
cd ~/docker-deployment/nyxholm-trading && ./scripts/deploy.sh sha-<commit lama>
```

Lima image terakhir disimpan di VPS. Untuk mencabut aplikasi ini sepenuhnya:

```bash
cd ~/docker-deployment/nyxholm-trading && docker compose down
```

Nyxholm lama tidak terpengaruh.

## Header keamanan

Dikirim oleh aplikasi, jadi tidak ada yang perlu diatur di Traefik. Setiap halaman punya CSP dengan nonce sendiri (`src/proxy.ts`) dan `Cache-Control: no-store`. Skrip hanya dari aplikasi ini, dan koneksi hanya ke host yang sama. Akibatnya skrip yang disisipkan Cloudflare, seperti Web Analytics atau Rocket Loader, diblokir. Biarkan fitur itu mati untuk host ini. Header lain ada di `next.config.ts`.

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
| 26 | Deploy versi baru saat aplikasi terbuka, pindah aplikasi, lalu kembali | Pita "Versi baru tersedia". Isi tiket tidak hilang sampai "Muat ulang" ditekan |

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
