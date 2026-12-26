# PostgreSQL

Versi 16. Satu server, satu database `nyxholm`, satu skema per pemakai:

| Skema | Pemakai | Berkas URL |
|---|---|---|
| `app` | Gateway | `deploy/secrets/app_database_url`, dibaca lewat `NYX_DATABASE_URL_FILE` |
| `engine_<id>` | Engine satu pengguna | Tidak ada berkas. URL-nya disegel di database gateway dan hanya diberikan ke pengawas engine |

Tiap skema punya pengguna database sendiri yang hanya bisa membuka skema itu. Tabelnya dibuat sendiri oleh gateway dan engine saat pertama menyala. Database harus memakai locale `C.UTF-8`, karena waktu disimpan sebagai teks dan dibandingkan sebagai teks. Gateway dan engine menolak menyala bila locale-nya lain.

## Test di komputer sendiri

```bash
docker run -d --name uji-pg -p 127.0.0.1:5433:5432 -e POSTGRES_USER=uji -e POSTGRES_PASSWORD=uji -e POSTGRES_DB=uji -e POSTGRES_INITDB_ARGS=--locale=C.UTF-8 postgres:16-bookworm
```

Server lain dipakai lewat `TEST_DATABASE_URL`. Penggunanya harus boleh membuat skema dan role. Setiap test membuat skema sendiri dan menghapusnya lagi.

## Membuat skema

Di VPS, `deploy/scripts/siapkan.sh` menjalankan keduanya. Tanpa skrip itu, jalankan sekali untuk gateway lalu untuk penyedia:

```bash
./deploy/scripts/buat-skema.sh app
```

```bash
./deploy/scripts/buat-skema.sh penyedia
```

Kata sandinya acak dan hanya ditulis ke `deploy/secrets/<nama>_database_url`.

`penyedia` adalah pengguna database yang dipakai gateway (`NYX_ENGINES_DATABASE_URL_FILE`) untuk membuat skema `engine_<id>` beserta penggunanya saat seseorang menambahkan akun Exness pertamanya. Penyedia tidak bisa membaca isi skema itu. Perintah yang sama membuat `deploy/secrets/engines_token`, yaitu token pengawas engine ke gateway (`NYX_ENGINES_TOKEN_FILE`).

## Cadangan

`deploy/scripts/cadangkan.sh` membuat satu berkas berisi seluruh pengguna, skema, dan isi, mengenkripsinya dengan [age](https://age-encryption.org), lalu menyalinnya ke luar VPS dengan rclone. Salinan di VPS disimpan 7 hari, di luar VPS 30 hari. Skrip berhenti dengan kode bukan nol bila ada langkah yang gagal.

Kunci age dibuat di komputer pemilik, bukan di VPS:

```bash
age-keygen -o kunci-cadangan-nyxholm.txt
```

Yang dipasang di VPS hanya baris `public key` (diawali `age1`), sebagai `CADANGAN_KUNCI`. Berkas kuncinya disimpan pemilik. Tanpa berkas itu cadangan tidak bisa dibuka oleh siapa pun.

Kredensial Exness di dalam database disegel dengan KEK gateway. KEK tidak ikut dicadangkan, jadi simpan salinannya terpisah. Tanpa KEK, riwayat tetap pulih tetapi API key Exness, Hermes, dan OpenWA harus diisi ulang.

Pemasangan jadwal harian di VPS ada di `docs/deploy.md`.

## Pemulihan

Langkah lengkap di VPS ada di `docs/deploy.md`. Perintah intinya, di server PostgreSQL baru yang masih kosong:

```bash
./deploy/scripts/pulihkan.sh nyxholm-<waktu>.sql.gz.age kunci-cadangan-nyxholm.txt
```

Skrip menolak bila database `nyxholm` sudah ada, dan menolak cadangan yang terpotong. Kata sandi database ikut pulih, sehingga berkas URL lama tetap berlaku.

Setelah pulih, periksa posisi dan order di Exness lebih dulu. Cadangan hanya memuat keadaan sampai saat dibuat, sedangkan posisi yang sebenarnya ada di Exness.

`deploy/scripts/uji-pemulihan.sh` menjalankan seluruh alur itu dengan dua server sementara, dan ikut berjalan di CI.

## Bila database mati

| Bagian | Perilaku |
|---|---|
| Order baru, tutup posisi satu per satu | Ditolak 503 `database_unavailable`. Order tidak dikirim ke Exness sebelum tercatat |
| Kill switch di engine | Tetap menutup semua posisi dan membatalkan pending order. Berkas `HALT` menahan perdagangan sampai direset |
| Bot dan AI | Siklusnya gagal dan dicatat di log, lalu jalan lagi sendiri saat database kembali. Selama itu stop loss tidak digeser |
| Login dan sesi | Gagal, karena sesi tersimpan di database yang sama. Kill switch dari aplikasi ikut tidak terjangkau |

Stop loss yang sudah terpasang ada di Exness dan tetap berlaku. Selama database mati, posisi ditutup lewat aplikasi Exness.
