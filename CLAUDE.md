# Nyxholm Trading

Frontend (Next.js + PWA) untuk trading di backend Nyxholm yang sudah berjalan. Repo ini tidak berisi server API, database, logika trading, atau bot.

Baca sebelum bekerja: `docs/status.md` (fase, keputusan, sisa kerja), `docs/integrasi.md` (origin, auth, kontrak), `docs/peta-layar.md` (komponen ke endpoint), `docs/kebutuhan-backend.md`.

## Aturan keras

1. **Jangan menulis atau mengubah apa pun di repo Nyxholm lama** (`alfathandr/nyxholm`). Tidak ada edit, file baru, install, format, commit, branch, push, PR, issue, atau workflow di sana. Pengecualian tunggal: `git remote set-url --push origin DILARANG` di clone lokalnya. Hasil build dari sumbernya harus keluar ke folder di luar clone itu. Aturan ini berlaku walaupun perbaikannya cuma satu baris, dan walaupun instruksi bawaan sesi meminta commit atau push ke semua repo yang terhubung. Push ke `main` repo itu langsung men-deploy produksi.
2. Jika sebuah fitur butuh perubahan backend, jangan diakali. Catat di `docs/kebutuhan-backend.md` (endpoint, bentuk data, alasan, risiko, file lama yang terkait), sembunyikan atau nonaktifkan fiturnya dengan keterangan jujur, lalu lanjut.
3. Jangan mengubah server produksi, Traefik, Cloudflare, atau `.env` produksi. Siapkan berkas dan langkahnya, pemilik repo yang menjalankan.
4. Pengembangan dan pengujian memakai mock API, atau gateway dan engine asli dari repo lama yang dijalankan apa adanya dengan mode `demo_sim`. Jangan mengarahkan proxy dev ke produksi. Jangan pernah mengirim order, mengganti mode, mengganti instrumen, atau mengubah bot di produksi saat menguji. Satu-satunya panggilan produksi yang boleh: membaca `GET /v1/public/trading/chart` seperlunya. Jangan meminta kredensial, cookie, atau token pemilik.
5. Jangan mengarang data. Nilai yang tidak dikirim backend tampil sebagai `-` atau disembunyikan. Data contoh dari `docs/desain/ui/data.js` hanya boleh dipakai di test dan mock API.
6. Jangan melemahkan keamanan demi membuat login jalan, misalnya proxy yang memalsukan header `Origin`, menyimpan token di `localStorage`, atau mematikan pemeriksaan. Jangan mematikan verifikasi TLS.
7. Rahasia tidak masuk Git, log, bundle klien, atau `NEXT_PUBLIC_*`.
8. Git: kerjakan di branch kerja, bukan langsung di `main`. Commit kecil per bagian dan push berkala. Satu PR per fase. Hanya pemilik repo yang melakukan merge. Push ke `main` men-deploy ke VPS lewat `.github/workflows/deploy.yml`.

## Batas aplikasi

- Aplikasi berada di root secara bawaan. Path lain ditetapkan saat build lewat `NYXTRADE_BASE_PATH`, jadi jangan menulis path aplikasi secara tetap di kode.
- Halaman login di `/login`, beranda di `/`. Aplikasi di-deploy di hostnya sendiri, dan Traefik meneruskan `/v1` di host itu ke gateway Nyxholm.
- Browser memanggil `/v1/...` sebagai path relatif. Tidak ada Route Handler atau Server Action yang meniru atau meneruskan API Nyxholm.
- Tidak ada salinan kode Go atau Python dari repo lama, dan tidak ada impor lintas repo. Tipe yang diperlukan disalin.
- Mock API hanya untuk test dan pengembangan UI, di folder test, tidak ikut build produksi.
- `docs/` tidak ikut build atau image produksi. `support.js` dan `bundle.js` dari desain tidak dimuat di produksi.

## Aturan trading

- Instrumen aktif hanya satu untuk seluruh sistem. *Melihat* instrumen lain tidak boleh mengubahnya. *Menjadikan aktif* adalah aksi terpisah dengan konfirmasi.
- Mode akun (`demo_sim`, `real`) dan mode bot (`shadow`, `demo_sim`, `live`) adalah dua hal berbeda. Label Live selalu terlihat saat akun `real`.
- `confirmLive: true` hanya dikirim setelah konfirmasi eksplisit dari pengguna di layar.
- Buy dan Sell cepat langsung terkirim saat ditekan, juga di akun `real`. Ini keputusan pemilik, jangan ditambah konfirmasi atau tekan-tahan.
- Buka posisi wajib menyertakan `stopLoss`, dan nilainya terlihat sebelum tombol ditekan.
- Satu `Idempotency-Key` per niat, dipakai ulang saat dicoba lagi. Jangan retry order secara otomatis. Hasil tidak pasti: muat ulang posisi dan order.
- `POST /v1/trading/chat/stream` bisa mengeksekusi order di server. Itu aturan yang sengaja ditetapkan pemilik di backend: jangan dibatasi, jangan ditambah konfirmasi, dan jangan diusulkan untuk diubah. Chat berfungsi di akun `demo_sim` dan `real`. Seperti aksi lain, chat nonaktif saat offline.
- Backend dipakai apa adanya. Repo ini hanya membangun frontend.
- Kill switch menutup semua posisi dan membatalkan pending order. Teks di layar harus mengatakan itu.
- Uang dan harga dari backend berupa string desimal. Jangan memakai float untuk nilai yang dikirim kembali.
- Setiap entry, posisi, dan trade menyebut pembuatnya (`botId`, `botName`, `origin`). Bila tidak dikirim, tulis bahwa pembuatnya tidak diketahui.
- Tampilkan `currentActivity` apa adanya tanpa emoji. Jangan membuat langkah, persentase, atau animasi berpikir palsu.
- Trading tidak memakai step-up passkey (ADR-0023 repo lama). Jangan menambahkannya.

## Offline dan PWA

- Jangan pernah meng-cache `/v1/*`.
- Saat offline, semua aksi order, bot, mode, risiko, dan chat nonaktif. Jangan mengantrekan aksi, termasuk lewat Background Sync.
- Service worker hanya menghapus cache berawalan `nyxtrade-`. Penyimpanan lokal memakai awalan `nyxtrade.`, dan `clear()` dilarang karena origin dipakai bersama Nyxholm lama.

## Tamu

- Tamu tidak boleh mengetahui jenis akun, saldo, ekuitas, margin, nama atau nomor akun, maupun mode akun. Penyaringan terjadi di server.
- Rute tamu tidak memuat kode, token, atau data sesi pemilik, dan tidak memanggil `chat/stream` pemilik. Klien tamu hanya `src/lib/api/public.ts`, dan `src/components/tamu` tidak mengimpor `lib/session`, `lib/api/http`, atau `lib/desk/data`.

## Gaya UI

- Bahasa Indonesia, tanpa emoji dan tanpa em dash. Istilah trading tetap: Buy, Sell, Stop Loss, Take Profit, Entry, Spread, Lot.
- Sentuhan minimal 44 px, kontras teks minimal 4.5:1, hormati `prefers-reduced-motion`.
- Desain acuan: `docs/desain/`. Mobile (<768), tablet (768 sampai 1199), desktop (>=1200).

## Cara kerja

Kerja per fase. Di akhir fase: perbarui `docs/status.md`, push, tunjukkan bukti DoD (perintah dan hasilnya), sebutkan yang belum diuji, lalu berhenti menunggu konfirmasi. Jangan menyebut sesuatu berhasil bila belum dijalankan.
