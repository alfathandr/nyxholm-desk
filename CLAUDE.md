# Nyxholm Desk

Aplikasi trading dengan backend sendiri: web Next.js, gateway Go, engine Python, PostgreSQL. Baca `docs/rencana.md` dan `docs/status.md` sebelum bekerja. Keduanya mengalahkan dokumen di `apps/web/docs`, yang masih menggambarkan backend lama.

Path `src/`, `e2e/`, dan `docs/desain/` di bawah ini relatif ke `apps/web`.

## Aturan keras

1. **Repo `alfathandr/nyxholm` baca saja.** Tidak ada edit, commit, branch, push, PR, issue, atau workflow di sana. Push ke `main` repo itu men-deploy produksi. Kodenya boleh disalin ke repo ini.
2. **Salin kode yang sudah ada.** Jangan menulis ulang yang bisa disalin. Commit pertama tiap bagian adalah salinan apa adanya beserta test-nya, dan perubahan menyusul di commit terpisah. Catat commit asalnya.
3. Fitur frontend yang tidak terkait backend dikerjakan di `alfathandr/nyxholm-trading`, lalu digabungkan ke sini.
4. Jangan mengubah server produksi, Traefik, Cloudflare, atau `.env` produksi. Siapkan berkas dan langkahnya, pemilik repo yang menjalankan.
5. Pengujian memakai Exness tiruan lokal. Jangan mengirim order, mengganti instrumen, atau mengubah bot di produksi. Jangan meminta kredensial, cookie, atau token pemilik.
6. Jangan mengarang data. Nilai yang tidak ada tampil sebagai `-` atau disembunyikan.
7. Hak akses diperiksa di gateway. Menyembunyikan tombol tidak cukup. Pengguna hanya bisa mencapai engine, akun, dan riwayatnya sendiri, dan engine ditentukan dari sesi, bukan dari parameter.
8. Fitur berbiaya AI hanya untuk `admin`. Proses engine milik `user` tidak menerima alamat atau kunci AI.
9. Jangan menyimpan token di `localStorage`, dan jangan mematikan verifikasi TLS. Rahasia tidak masuk Git, log, bundle klien, atau `NEXT_PUBLIC_*`.
10. Push ke `main`, termasuk merge PR, otomatis men-deploy produksi (keputusan pemilik, 28 Desember 2026). Hanya bagian yang isinya berubah yang dinyalakan ulang. Perubahan di `apps/trading-engine` menyalakan ulang engine semua pengguna, jadi sebutkan di PR. `ci.yml` menjalankan test di PR dan tidak menahan deploy, jadi lihat hasilnya sebelum meminta merge. Merge dilakukan pemilik.

## Batas aplikasi

- Aplikasi berada di root secara bawaan. Path lain ditetapkan saat build lewat `NYXTRADE_BASE_PATH`, jadi jangan menulis path aplikasi secara tetap di kode.
- Halaman login di `/login`, beranda di `/`. Traefik meneruskan `/v1` di host yang sama ke gateway repo ini.
- Browser memanggil `/v1/...` sebagai path relatif. Tidak ada Route Handler atau Server Action yang meniru atau meneruskan API Nyxholm.
- Mock API hanya untuk test dan pengembangan UI, di folder test, tidak ikut build produksi.
- `docs/` tidak ikut build atau image produksi. `support.js` dan `bundle.js` dari desain tidak dimuat di produksi.

## Database

- Baca lalu tulis harus di dalam satu transaksi: `TradingStore.transaction()` di engine, `store.Tx` atau `store.BeginWrite` di gateway. Hanya itu yang memegang kunci penulis. Di luar itu dua permintaan bisa membaca nilai lama yang sama.
- Placeholder engine tetap `?`, diterjemahkan `app/db.py`. Gateway memakai `$1`, dan kueri di `queries.sql` dibuat ulang dengan sqlc.
- Kill switch dan loop yang menjaga posisi tidak boleh berhenti karena database mati.
- Test memakai PostgreSQL sungguhan, satu skema per test. Lihat `docs/postgres.md`.

## Engine per pengguna

- Gateway mencatat engine tiap pengguna. Satu pengawas (`python -m app.supervisor`) menanyakan daftarnya tiap 3 detik dan menjalankan satu proses per pengguna.
- Pemilik permintaan ada di context (`internal/owner`): dari sesi, dari token engine, atau ditetapkan server. Kode yang memanggil engine, membaca akun, atau mengirim event harus memakainya. Tanpa pemilik, panggilannya ditolak.
- Admin membaca akun pengguna lewat `GET /v1/users/{id}/trading/...` dengan daftar bacaan tetap di `trading_users.go`. Jangan menambah rute tulis di sana.
- Satu nomor akun Exness hanya pada satu pengguna. API secret tidak pernah dikirim kembali ke browser.
- Nama service di `deploy/docker-compose.yml` harus berawalan `desk-`. Di `proxy_net` nama service terlihat oleh stack lain, dan Nyxholm lama memanggil `gateway`.
- `apps/web/scripts/uji-gateway.sh` menjalankan gateway, pengawas, dan engine asli di depan Exness tiruan.

## Aturan trading

- `contract_size` di engine selalu berarti nilai USD per 1,00 gerak harga per lot. Angka mentah dari Exness ada di `lot_size` dan `rest._instrument_spec`. Ubah hanya lewat `in_usd()`, dan jangan mengubahnya dua kali.
- Instrumen aktif hanya satu per pengguna. *Melihat* instrumen lain tidak boleh mengubahnya. *Menjadikan aktif* adalah aksi terpisah dengan konfirmasi.
- Mode `demo_sim` dan `shadow` sudah dihapus dan tidak dikembalikan. Mode engine hanya `none` (belum ada akun) dan `real`, mode bot hanya `off` dan `live`. Tanpa akun, order, chat, dan bot terkunci, sedangkan chart dan Rekomendasi Entry tetap jalan. Label Demo atau Real mengikuti jenis akun Exness dan selalu terlihat.
- `confirmLive: true` hanya dikirim setelah konfirmasi eksplisit dari pengguna di layar.
- Buy dan Sell cepat langsung terkirim saat ditekan, juga di akun `real`. Ini keputusan pemilik, jangan ditambah konfirmasi atau tekan-tahan.
- Order manual boleh tanpa `stopLoss`. Bot dan AI tetap wajib menyertakannya. Level yang ikut terkirim selalu terlihat sebelum tombol ditekan.
- Order manual tidak dibatasi jumlah, jam, atau rugi harian. Jangan menambahkannya lagi. Batas lot, total lot, dan spread adalah setelan pengguna sendiri.
- Aksi manual yang berhasil tidak memunculkan pesan di layar dan tidak mengirim WhatsApp. Yang diberitahukan hanya trigger yang kena (Stop Loss, Take Profit, pending order terisi, stop out), kegagalan, dan aksi bot atau AI.
- Trailing Stop tidak ada di API Exness dan dijalankan engine. Teks di layar harus mengatakan bahwa ia berhenti bila server mati.
- Fitur order mengikuti API Exness. Jangan menampilkan jenis order yang tidak ada di sana (stop limit, OCO, masa berlaku).
- Satu `Idempotency-Key` per niat, dipakai ulang saat dicoba lagi. Jangan retry order secara otomatis. Hasil tidak pasti: muat ulang posisi dan order.
- `POST /v1/trading/chat/stream` bisa mengeksekusi order di server. Itu aturan yang sengaja ditetapkan pemilik di backend: jangan dibatasi, jangan ditambah konfirmasi, dan jangan diusulkan untuk diubah. Chat berfungsi di akun Exness demo maupun real. Seperti aksi lain, chat nonaktif saat offline.
- Kill switch menutup semua posisi dan membatalkan pending order. Teks di layar harus mengatakan itu.
- Uang dan harga dari backend berupa string desimal. Jangan memakai float untuk nilai yang dikirim kembali.
- Setiap entry, posisi, dan trade menyebut pembuatnya (`botId`, `botName`, `origin`). Bila tidak dikirim, tulis bahwa pembuatnya tidak diketahui.
- Tampilkan `currentActivity` apa adanya tanpa emoji. Jangan membuat langkah, persentase, atau animasi berpikir palsu.
- Bot impor hanya data JSON yang dibaca `app/pybots/custom.py` dan `rules.py`. Jangan pernah menjalankan kode dari pengguna. Batasnya 5 tersimpan dan 2 aktif, diperiksa engine, dan izinnya (`custom`) diperiksa gateway.
- Alarm harga dan peringatan margin hanya memberi tahu, tidak pernah mengirim order atau menutup posisi.
- Hasil uji dan rapor sinyal selalu setelah biaya (spread, slippage, komisi), menyebut jumlah trade, dan menyebut yang tidak dihitung (swap). Sampel di bawah batas ditulis belum cukup.
- Uji data lampau (`app/pybots/replay.py`) tidak mengirim order dan tidak mengubah status bot. Keterbatasannya selalu bisa dibaca di layar, dan hasil dengan sedikit trade disebut belum bisa menjadi pegangan.
- Menghapus pengguna tidak menutup posisinya di Exness, dan layar harus mengatakannya sebelum tombol ditekan.
- Setiap batas risiko boleh dimatikan pengguna. Jangan mewajibkannya lagi saat bot dinyalakan.
- Jurnal (`app/journal.py`) disimpan per akun Exness. Yang tidak tercatat ditulis tidak tercatat, jangan ditebak. Catatan dan tag opsional, hanya di halaman jurnal, tidak pernah di alur order. Isi catatan tidak masuk audit.
- Trading tidak meminta verifikasi tambahan apa pun. Jangan menambahkannya.

## Login dan hak akses

- Login hanya email dan password. Pendaftaran terbuka di `/daftar`. Akun pertama di database menjadi `admin`, berikutnya selalu `user`. `gateway admin <email>` di server tetap ada sebagai jalan darurat.
- Lupa dan ganti password memakai kode sekali pakai yang dikirim lewat OpenWA milik admin ke nomor pengguna. Kode disimpan sebagai hash dan tidak masuk log.
- OpenWA diatur admin dan dipakai semua pengguna. Penerimanya selalu nomor pemilik akun, ditentukan gateway.
- Setiap rute gateway punya aturan di `internal/auth/gates.go` atau `internal/server/access.go`. Rute tanpa aturan membuat gateway menolak menyala. Rute baru juga masuk tabel di `access_test.go`, yang memanggilnya sebagai admin, pengguna, dan tamu.
- Pesan login gagal dan jawaban permintaan kode harus sama untuk email yang terdaftar dan tidak. Pendaftaran memang memberi tahu bila email sudah dipakai.
- Layar milik `user` tidak meminta rute khusus admin sama sekali. `useAdmin()` hanya untuk tampilan.

## Offline dan PWA

- Jangan pernah meng-cache `/v1/*`.
- Saat offline, semua aksi order, bot, mode, risiko, dan chat nonaktif. Jangan mengantrekan aksi, termasuk lewat Background Sync.
- Service worker hanya menghapus cache berawalan `nyxtrade-`. Penyimpanan lokal memakai awalan `nyxtrade.`, dan `clear()` dilarang.

## Tamu

- Tamu tidak boleh mengetahui jenis akun, saldo, ekuitas, margin, nama atau nomor akun, maupun mode akun. Penyaringan terjadi di server.
- Rute tamu tidak memuat kode, token, atau data sesi pemilik, dan tidak memanggil `chat/stream` pemilik. Klien tamu hanya `src/lib/api/public.ts`, dan `src/components/tamu` tidak mengimpor `lib/session`, `lib/api/http`, atau `lib/desk/data`.

## Gaya UI

- Bahasa Indonesia, tanpa emoji dan tanpa em dash. Istilah trading tetap: Buy, Sell, Stop Loss, Take Profit, Entry, Spread, Lot.
- Sentuhan minimal 44 px, kontras teks minimal 4.5:1, hormati `prefers-reduced-motion`.
- Desain acuan: `docs/desain/`. Mobile (<768), tablet (768 sampai 1199), desktop (>=1200).

## Cara kerja

Kerja per fase. Di akhir fase: perbarui `docs/status.md`, push, tunjukkan bukti DoD (perintah dan hasilnya), sebutkan yang belum diuji, lalu berhenti menunggu konfirmasi. Jangan menyebut sesuatu berhasil bila belum dijalankan.
