# Memasang di VPS

Semua langkah di sini dijalankan pemilik. Alamatnya `trade.alfathandr.tech`, sejak pemilik tidak lagi memakai aplikasi lama di sana (28 Desember 2026). `app.alfathandr.tech` tetap milik Nyxholm lama dan ditolak `deploy.sh`.

| Container | Isi | Batas memori |
|---|---|---|
| `nyxholm_desk_web` | Halaman aplikasi | 256 MB |
| `nyxholm_desk_gateway` | Login, hak akses, dan satu-satunya jalan keluar ke Exness, OpenWA, dan Hermes | 512 MB |
| `nyxholm_desk_engine` | Pengawas dan satu proses engine per pengguna, tanpa akses internet langsung | 1600 MB |
| `nyxholm_desk_db` | PostgreSQL, hanya terjangkau gateway dan engine | 512 MB |

Folder di VPS: `~/docker-deployment/nyxholm-desk`. Stack Nyxholm lama, Traefik, dan `.env`-nya tidak disentuh.

## 1. Cloudflare

1. DNS: pastikan record `A` bernama `trade` mengarah ke IP VPS, status **Proxied**.
2. SSL/TLS tetap **Full (strict)**.
3. Jangan memasang Cloudflare Access di alamat ini. Login ditangani aplikasi.

Permintaan yang datang langsung ke IP VPS tanpa Cloudflare ditolak 403. Gateway membatasi percobaan login per alamat IP yang dilaporkan Cloudflare, dan pengirim lain bisa mengarang alamat itu.

## 2. GitHub

Repo `alfathandr/nyxholm-desk`, Settings, Secrets and variables, Actions.

Secret boleh disimpan di repository atau di environment bernama `deployment`, nama yang dipakai workflow. Variable disimpan di repository, karena `HEALTH_URL` dibaca job yang tidak memakai environment.

| Jenis | Nama | Isi |
|---|---|---|
| Secret | `VPS_HOST` | IP atau hostname VPS |
| Secret | `VPS_USER` | Pengguna VPS yang menjalankan Docker |
| Secret | `VPS_SSH_KEY` | Isi berkas kunci privat khusus deploy |
| Secret | `VPS_KNOWN_HOSTS` | Keluaran `ssh-keyscan -t ed25519 <host VPS>`, dicocokkan dulu dengan sidik jari di VPS |
| Variable | `APP_URL` | `https://trade.alfathandr.tech` |
| Variable | `HEALTH_URL` | `https://trade.alfathandr.tech/login` |
| Variable, opsional | `VPS_PORT` | Port SSH bila bukan 22 |

Membuat kunci deploy di komputer Anda:

```bash
ssh-keygen -t ed25519 -f nyxholm-desk-deploy -C "gha-nyxholm-desk" -N ""
```

Isi `nyxholm-desk-deploy.pub` ditambahkan ke `~/.ssh/authorized_keys` di VPS. Setelah kunci privatnya masuk ke GitHub, hapus salinannya di komputer.

## 3. Bangun image dan salin berkas

GitHub, Actions, **deploy**, **Run workflow**. Matikan pilihan **Pasang di VPS**, lalu jalankan. Tiga image dibangun, lalu berkas disalin ke VPS. Deploy tidak menjalankan test.

## 4. Persiapan di VPS

Masuk ke VPS, lalu:

```bash
cd ~/docker-deployment/nyxholm-desk
```

```bash
sudo apt-get install -y age rclone
```

```bash
cp .env.example .env && chmod 600 .env
```

```bash
nano .env
```

Isi `APP_HOST=trade.alfathandr.tech`. `CADANGAN_*` diisi di langkah 8. Bila `.env` Nyxholm lama memakai `EXN_DISCOVERY_BASE_URL` atau `TRAEFIK_CERTRESOLVER` yang berbeda dari bawaan, tulis nilai yang sama di sini.

Membuat kunci rahasia, menyalakan PostgreSQL, dan membuat skemanya:

```bash
./scripts/siapkan.sh
```

Image di GHCR privat. Bila VPS belum masuk ke GHCR, buat token GitHub (classic) dengan izin `read:packages` saja, lalu jalankan perintah ini dan tempel tokennya sebagai password:

```bash
docker login ghcr.io -u alfathandr
```

**Simpan salinan folder `secrets` di luar VPS**, misalnya di pengelola password. Yang terpenting `kek`: tanpa berkas itu, API key Exness, Hermes, dan OpenWA di dalam cadangan tidak bisa dibuka lagi. Melihat isinya:

```bash
sudo tail -n +1 secrets/kek secrets/app_database_url secrets/penyedia_database_url secrets/engines_token
```

## 5. Pasang

Pastikan tidak ada container lain yang masih melayani `trade.alfathandr.tech`. Bila ada, Traefik bisa meneruskan sebagian permintaan ke aplikasi lama. Perintah ini hanya membaca:

```bash
docker ps -q | xargs docker inspect -f '{{.Name}} {{json .Config.Labels}}' | grep 'trade\.alfathandr\.tech' | cut -d' ' -f1
```

Yang boleh tampil hanya `/nyxholm_desk_web` dan `/nyxholm_desk_gateway`. Sebelum menghentikan container lama, pastikan tidak ada posisi yang masih dijaga bot atau Trailing Stop di sana, dan bahwa container itu tidak ikut melayani `app.alfathandr.tech`.

GitHub, Actions, **deploy**, **Run workflow**, dengan **Pasang di VPS** menyala. Bila ada container yang tidak sehat, skrip kembali ke versi sebelumnya dan workflow menjadi merah.

**Segera** buka `https://trade.alfathandr.tech/daftar` dan buat akun Anda. Akun pertama yang terdaftar menjadi admin, dan pendaftaran terbuka untuk siapa pun yang tahu alamatnya. Setelah masuk, pastikan menu **Pengguna** tampil.

Bila ingin admin sudah ada sebelum halaman dibuka orang lain, buat lewat VPS. Password diketik dua kali dan tidak terlihat:

```bash
docker compose exec desk-gateway /gateway admin <email Anda> <nama>
```

Perintah yang sama mengganti password admin bila lupa dan OpenWA belum tersambung.

## 6. Akun Exness demo

1. Siapkan **akun demo** yang tidak sedang dipakai Nyxholm lama. Dua aplikasi di satu akun akan saling mengira posisi pihak lain sebagai posisi asing, dan menghabiskan jatah permintaan yang sama.
2. Buka `https://trade.alfathandr.tech`, masuk, lalu tambahkan akun di halaman **Akun**: nomor akun, API key, dan API secret. Pilih **Demo**.
3. Kunci yang ditolak Exness tidak disimpan. Setelah tersambung, chart, saldo, dan label Demo tampil.

Jangan memasukkan akun real sebelum masa uji di bagian 9 selesai.

## 7. OpenWA, Hermes, dan pengguna lain

- Halaman **Koneksi**: isi alamat dan API key OpenWA dan Hermes, lalu tekan Tes. Bila OpenWA berjalan di VPS yang sama dan terhubung ke `proxy_net`, alamatnya `http://<nama container>:<port>` dengan **Jaringan privat** dinyalakan.
- OpenWA itu dipakai semua pengguna, dan setiap pesan dikirim ke nomor pemilik akunnya. Kode lupa password juga lewat sini, jadi sambungkan sebelum mengundang orang lain.
- Halaman **Akun**: isi nomor WhatsApp Anda, lalu kirim pesan uji.
- Teman mendaftar sendiri di `/daftar` dan mengisi akun Exness sendiri. Di halaman **Pengguna** Anda memilih bot yang muncul untuk mereka, atau menonaktifkan akun yang tidak dikenal.

## 8. Cadangan harian

Kunci cadangan dibuat di komputer Anda, bukan di VPS:

```bash
age-keygen -o kunci-cadangan-nyxholm.txt
```

Simpan berkas itu. Baris `public key` di dalamnya (diawali `age1`) diisi ke `CADANGAN_KUNCI` di `.env` VPS. Lalu buat tujuan penyimpanan di VPS, misalnya bucket R2 privat bernama `nyxholm-cadangan` dengan nama remote `r2`:

```bash
rclone config
```

Isi `CADANGAN_TUJUAN=r2:nyxholm-cadangan` di `.env`, lalu coba sekali:

```bash
./scripts/cadangkan.sh
```

Pasang jadwalnya dengan menyalin isi `cron.example`:

```bash
crontab -e
```

Hasil tiap malam tercatat di `cadangan.log`. Periksa sesekali bahwa berkas terbaru ada di penyimpanan luar.

### Pemantau dari luar

Peringatan dari dalam VPS tidak berguna bila VPS yang mati. Jadi ada dua pemantau di luar, dan keduanya dibuat pemilik:

| Pemantau | Menangkap | Cara |
|---|---|---|
| Denyut, misalnya healthchecks.io | VPS mati, container tidak sehat, engine diam 3 menit atau kehabisan memori, cadangan lebih dari 26 jam, disk terisi 90% | `detak.sh` mengirim kabar tiap menit. Kabar yang berhenti juga dianggap gangguan |
| Alamat publik, misalnya UptimeRobot | Cloudflare, Traefik, DNS, sertifikat | Pemantau membuka `https://trade.alfathandr.tech/login` dan menunggu HTTP 200 |

1. Buat satu check di pemantau denyut dengan period 1 menit dan grace 3 menit, lalu pilih cara memberi tahu (email, Telegram, atau lainnya).
2. Isi alamatnya di `.env` VPS: `PANTAU_URL=https://hc-ping.com/<kode>`. Jangan membagikan alamat itu.
3. Coba sekali. Tanpa keluaran berarti semua baik dan kabarnya terkirim:

   ```bash
   ./scripts/detak.sh
   ```

4. Tambahkan baris `detak.sh` dari `cron.example` lewat `crontab -e`.
5. Uji sekali di saat tidak ada bot yang aktif: jalankan `docker stop nyxholm_desk_web`, tunggu kabarnya datang, lalu `docker start nyxholm_desk_web`.

Masalah baru dikabarkan setelah dua pemeriksaan berturut-turut, supaya deploy biasa tidak dianggap gangguan. Yang dikirim hanya jenis masalahnya, tanpa nama pengguna, nomor akun, atau saldo.

Rincian keadaan server ada di halaman **Kesehatan server**, di menu profil admin.

## 9. Selama masa uji

Uji berlangsung 1 sampai 2 minggu di akun demo. Fase 7 selesai bila ketiga baris ini terpenuhi.

| Syarat | Cara memeriksa |
|---|---|
| Bot membuka dan menutup posisi sungguhan | Halaman Bot dan Riwayat, dicocokkan dengan aplikasi Exness |
| Tidak ada selisih dengan riwayat Exness | `cocokkan`, paling lambat tiap 6 hari |
| Memori terukur | `ukur.sh ringkas` setelah pencatatan berjalan |

Mencocokkan catatan bot dengan riwayat Exness, untuk semua pengguna. Perintah ini hanya membaca:

```bash
docker compose exec desk-engine python -m app.cocokkan
```

Yang dibandingkan per posisi: lot, harga buka, dan hasil. Exness hanya mengembalikan riwayat 7 hari, jadi jangkauannya 6 hari ke belakang. Komisi dan swap tidak dihitung bot dan ditampilkan terpisah. Trade sebelum Reset Desk tidak lagi ada di riwayat aplikasi, sehingga bisa muncul sebagai selisih.

Memori, dari catatan cron tiap 5 menit:

```bash
./scripts/ukur.sh ringkas
```

Batas permintaan Exness per IP:

```bash
docker compose logs desk-engine | grep -ciE "rate limit|HTTP 429"
```

Angka yang terus bertambah berarti batasnya tersentuh. Log yang disimpan terbatas, jadi periksa beberapa hari sekali.

Yang juga hanya bisa diperiksa di sini: login dari ponsel dengan pengelola password, pemasangan sebagai aplikasi, notifikasi WhatsApp, chat dan AI lewat Hermes, serta kill switch.

## 10. Memperbarui dan kembali ke versi lama

Setiap push ke `main`, termasuk merge pull request, langsung membangun dan memasang versi itu. Test berjalan di pull request dan tidak menahan pemasangan, jadi lihat hasilnya sebelum merge.

Hanya bagian yang isinya berubah yang dinyalakan ulang:

| Yang berubah | Akibatnya |
|---|---|
| `apps/web` | Halaman berganti. Bot dan koneksi ke Exness tidak terganggu |
| `apps/gateway` | Login, chart, dan semua permintaan ke Exness terputus beberapa detik. Proses engine tetap hidup dan menyambung lagi |
| `apps/trading-engine` | Semua engine menyala ulang. Bot berhenti sebentar dan stop loss tidak digeser selama itu, sedangkan stop loss yang sudah terpasang tetap berlaku di Exness |
| `deploy/docker-compose.yml` | Service yang setelannya berubah menyala ulang |

`deploy.sh` mencetak bagian yang diganti dan yang tetap. Tag tiap service tersimpan di `.env` (`WEB_TAG`, `GATEWAY_TAG`, `ENGINE_TAG`). Jangan mengubahnya dengan tangan.

Image yang isinya sama tidak dibangun lagi, jadi pembaruan keamanan image dasar juga tidak ikut. Sekitar sebulan sekali jalankan **Run workflow** dengan **bangun_ulang** menyala, di saat bot boleh berhenti sebentar. PostgreSQL diperbarui terpisah, juga dengan jeda singkat:

```bash
docker compose pull desk-db && docker compose up -d --wait desk-db
```

Kembali ke versi lama: **Run workflow** dengan kolom `sha` diisi commit lama, atau di VPS:

```bash
./scripts/deploy.sh sha-<commit lama>
```

## 11. Memulihkan di server baru

1. Ulangi langkah 3, lalu isi `.env` seperti semula.
2. Kembalikan `secrets/kek`, `app_database_url`, `penyedia_database_url`, dan `engines_token` dari simpanan Anda.
3. Nyalakan PostgreSQL kosong:

   ```bash
   ./scripts/siapkan.sh rahasia
   ```

4. Ambil cadangan terbaru dan kunci age, lalu pulihkan:

   ```bash
   ./scripts/pulihkan.sh <berkas cadangan>.sql.gz.age kunci-cadangan-nyxholm.txt
   ```

5. Hapus kunci age dari VPS, lalu pasang seperti langkah 5. Akun admin ikut pulih.

Periksa posisi dan order di Exness sebelum menyalakan bot.

## 12. Bila ada masalah

| Gejala | Periksa |
|---|---|
| 403 di semua halaman | Record DNS belum Proxied, atau Traefik tidak melihat alamat asli pengirim karena ada proxy lain di depannya. Lihat alamat yang diterima di access log Traefik, lalu isi `CLOUDFLARE_IPS` di `.env` dengan alamat proxy itu dan jalankan `deploy.sh` lagi. Jangan mengisinya dengan `0.0.0.0/0` |
| 404 dari Traefik | `APP_HOST` salah, atau Traefik lebih lama dari 2.11 sehingga tidak mengenal `ipallowlist` |
| 526 dari Cloudflare | Sertifikat belum terbit. Periksa log Traefik |
| Login ditolak dengan pesan asal situs | `APP_HOST` tidak sama dengan alamat yang dibuka |
| Engine tertulis tidak punya cukup memori | Memori kosong di server di bawah 512 MB, atau `ENGINE_MEMORI` perlu dinaikkan |

```bash
docker compose ps
```

```bash
docker compose logs --tail 100 desk-gateway desk-engine
```

## 13. Mencabut

Sebelum mencabut, tutup posisi atau pastikan stop loss terpasang di Exness.

```bash
docker compose down
```

Database dan data engine tetap tersimpan di volume `nyxholm_desk_db` dan `nyxholm_desk_engine`. Jangan menambahkan `-v`, karena itu menghapus keduanya.
