# Integrasi dengan backend Nyxholm

Acuan: `alfathandr/nyxholm` commit `287cdeac34937adbdb795ceb43b163d5f30d3117`. Semua path berkas di bawah relatif ke repo itu. Bila kode berubah, kode yang benar.

## 1. Keputusan origin

**Pemilik memilih aplikasi di root hostnya sendiri, di-deploy terpisah dari Nyxholm lama (24 Desember 2026).** `/login` untuk masuk, `/` setelah masuk atau bila sesi masih ada.

Browser memanggil `/v1` di host aplikasi ini, dan Traefik meneruskannya ke gateway Nyxholm yang sama. Memanggil `https://app.alfathandr.tech/v1` langsung dari host lain tidak bisa: gateway tidak mengirim header CORS, `Origin` diperiksa persis, dan cookie sesinya `SameSite=Strict`.

Gateway belum menerima host kedua, jadi login ditolak sampai KB-15 ada. Bentuk path di host yang sama (`NYXTRADE_BASE_PATH=/nyxtrade`) hanya disimpan untuk menguji sesi bersama web lama. Bagian 2 membahas bentuk itu.

| Pilihan | Login dan passkey | Perubahan backend | Hasil |
|---|---|---|---|
| Path di host yang sama | Jalan apa adanya | Tidak ada | Bisa dipakai sekarang |
| Root di `app.alfathandr.tech` | Jalan | Tidak ada, tetapi web lama harus pindah | Ditolak, menutup Nyxholm lama |
| Subdomain baru di root | Ditolak pemeriksaan origin dan RP ID | KB-15 | Menunggu pemilik |
| Subdomain + proxy pemalsu `Origin` | Jalan | Tidak ada | Dilarang aturan 6 |

Bukti:

| Fakta | Bukti |
|---|---|
| Web lama memegang seluruh host dengan priority 10 | `deploy/docker-compose.yml:63-64` |
| `/v1` ke gateway dengan priority 100 | `deploy/docker-compose.yml:129-130` |
| Entrypoint `websecure`, certresolver dari env, jaringan `proxy_net` | `deploy/docker-compose.yml:57-67` |
| Hanya satu origin aplikasi | `apps/gateway/internal/config/config.go:44` |
| RP ID harus sama dengan host origin | `apps/gateway/internal/config/config.go:173-174` |
| `Origin` harus persis sama untuk permintaan yang mengubah data | `apps/gateway/internal/middleware/middleware.go:138-168` |
| Cookie refresh `HttpOnly`, `Secure`, `SameSite=Strict`, path `/v1/auth` | `apps/gateway/internal/auth/service.go:86-92` |
| Cloudflare Access mengunci satu aplikasi `app.alfathandr.tech` | `docs/deploy.md:20` |

Path yang diteruskan dari host baru ke gateway hanya yang dipakai aplikasi ini. Semua panggilan di `src/lib/api` berada di bawahnya, dan modul Nyxholm lain tidak terbuka di host baru.

| Path | Isi |
|---|---|
| `/v1/auth` | Status, refresh, passkey, perangkat lain, keluar |
| `/v1/trading` | Semua data dan aksi trading, chat, dan WebSocket `/v1/trading/ws` |
| `/v1/public/trading` | Chart publik di panel login |

Compose harus memakai nama proyek dan direktori sendiri. Skrip deploy lama menjalankan `docker compose up -d --remove-orphans` (`deploy/scripts/deploy.sh:49`), sehingga container dengan nama proyek `nyxholm` yang tidak ada di compose lama akan dihapus.

## 2. Hidup berdampingan dengan web lama

| Risiko | Bukti | Penanganan |
|---|---|---|
| `basePath` tidak berlaku untuk `fetch("/v1/...")`, registrasi service worker, manifest manual | Perilaku Next.js | Satu modul konstanta path. Rewrite dev `/v1` memakai `basePath: false` |
| Service worker lama menghapus semua cache lain saat aktif | `apps/web/public/sw.js:23` | Aplikasi harus jalan tanpa cache. SW baru mengisi ulang cache saat dibutuhkan |
| Service worker lama ber-scope `/`, jadi mengendalikan `/nyxtrade` sampai SW baru terpasang | `apps/web/public/sw.js:44-51`, `:89` | SW baru didaftarkan dengan scope `/nyxtrade/`. Sebelum itu, saat offline yang muncul adalah halaman offline lama. Diuji di Fase 5 |
| `/nyxtrade` tanpa garis miring berada di luar scope `/nyxtrade/` | Aturan scope SW | `start_url`, `scope`, dan `id` memakai garis miring yang konsisten. Diuji di Fase 5 |
| Klik notifikasi SW lama memfokus jendela mana pun di origin | `apps/web/public/sw.js:113-121` | Push ditunda, lihat KB-14 |
| `localStorage` dan IndexedDB dipakai bersama | Web lama memakai DB `nyxholm` | Awalan `nyxtrade.`, tanpa `clear()` |
| Cookie refresh dipakai bersama dan berputar | `apps/gateway/internal/auth/sessions.go:24`, `:131` | Lihat bagian 3 |
| WebSocket trading dibatasi 8 sambungan untuk seluruh sistem | `apps/gateway/internal/tradingx/proxy.go:24`, `:416-421` | Satu socket per tab, tutup saat tab lama tersembunyi, mundur bertahap saat 429 |

## 3. Sesi

1. Saat dibuka: `POST /v1/auth/refresh`, lalu `GET /v1/auth/status`. Access token 15 menit disimpan di memori saja.
2. Refresh berputar. Token lama ditoleransi 10 detik dan dijawab 409 `refresh_race`; setelah itu dianggap pencurian dan seluruh keluarga sesi dicabut. Karena itu:
   - refresh antar tab diserialkan dengan Web Locks;
   - 409 `refresh_race` dicoba lagi sampai empat kali dengan total jeda 5 detik, di bawah toleransi 10 detik, bukan dianggap logout;
   - web lama langsung menganggap kasus itu sebagai anonim. Perilaku itu tidak ditiru, tetapi web lama tetap bisa menampilkan layar login sesaat bila dua aplikasi refresh bersamaan.
3. Login: `POST /v1/auth/passkey/login/begin` dan `/finish` dengan `rememberDevice`. Sesi geser 7 hari, atau tetap 30 hari bila diingat.
4. Login perangkat lain: `POST /v1/auth/device/start`, lalu `poll`. Persetujuan memakai halaman web lama `/login/approve?t=...` di origin yang sama.
5. Belum punya passkey (`hasPasskey: false`): arahkan ke onboarding Nyxholm lama.
6. Logout mencabut sesi yang sama untuk kedua aplikasi.
7. Sesi Cloudflare Access habis: fetch dialihkan ke domain lain. Kenali lewat `redirect: "manual"` (`opaqueredirect`) atau jawaban non-JSON, lalu tawarkan muat ulang halaman penuh.

Halaman login ikut terkunci Cloudflare Access. Tautan "Lihat sebagai tamu" berfungsi untuk yang sudah melewati Access. Tamu masuk lewat alamat `/tamu` langsung.

## 4. Realtime

- `POST /v1/trading/ws-ticket`, lalu sambung dengan tiket sekali pakai berumur 30 detik. Lebih dari 64 tiket: tiket tertua dibuang.
- Pesan: `status` saat tersambung, `tick` (`quote`, `account`), `autopilot_state`. Posisi dan order **tidak** dikirim lewat WS, jadi dimuat ulang lewat REST.
- Harga instrumen non-aktif tidak ada di WS. Sumbernya `python-bots/watch-chart` dengan polling.
- Chat: `POST /v1/trading/chat/stream`, frame `data:` berakhir `[DONE]`.

## 5. Perbedaan dari brief

| No | Brief | Kode | Akibat |
|---|---|---|---|
| 1 | Tampilkan `detail` error | Gateway hanya mengirim `type`, `title`, `status`, `code`, `requestId`; teks engine dipindah ke `title` (`internal/problem/problem.go:13`, `:40`). Rute python-bots tertentu tetap punya `detail` atau `errors` | Urutan tampil: `errors`, `detail`, `title`, `error` |
| 2 | `GET /v1/trading/quote` tersedia | Hanya ada di engine, tidak dibuka gateway | Pakai `status.quote`, WS `tick`, atau `watch-chart.quote` |
| 3 | Chat adalah tanya jawab | Chat mengeksekusi buka, ubah, tutup posisi, batal order, dan kill switch bila model mengeluarkan blok aksi (`apps/trading-engine/app/chat/hermes.py:301-315`, `:792-807`) | Disengaja oleh pemilik dan dipakai apa adanya. Chat nonaktif selama Fase 3 (baca saja), aktif mulai Fase 4 di `demo_sim` dan `real` |
| 4 | Kill switch menghentikan bot (desain: posisi tidak ditutup) | Menutup semua posisi dan membatalkan pending order (`apps/trading-engine/app/runtime.py:5224-5290`) | Teks desain harus diganti. Lihat pertanyaan 5 di `status.md` |
| 5 | Pesan AI tiga bagian | Siklus utama memakai empat bagian: Kondisi Pasar, Analisa, Planning, STATUS (`app/bot/autopilot_context.py:1514-1518`). Pesan penjaga posisi bot memakai tiga bagian (`app/pybots/autopilot_guard.py:744-750`) | Parser mendukung keduanya, teks utuh sebagai cadangan |
| 6 | Kalender ekonomi lengkap | Hanya `source`, `name`, `time` | Dampak, perkiraan, dan sebelumnya tidak ada |
| 7 | `confirmLive` untuk start bot | Juga untuk config, rollback, instrumen, koordinasi, reset harian, dan resume-all yang melonggarkan risiko live (`app/pybots/orchestrator.py:581`, `:699`, `:852`, `:915`, `:963`, `:1037`) | Dialog konfirmasi dipicu oleh 409 `live_confirmation_required` |
| 8 | Gateway e2e bisa dipakai | `apps/gateway/cmd/e2e/main.go:132` tidak memasang trading | Cukup untuk login. Layar trading diuji lewat `cmd/gateway` mode dev dan engine asli `demo_sim` |
| 9 | Limit dan stop | XAUUSD selalu ditolak (`app/risk/guard.py:418`). Instrumen lain mengikuti `allowPendingOrders` | Tab Limit dan Stop mengikuti batas risiko |
| 10 | Live adalah akun real | Akun registri punya `mode` sendiri: `real` atau `demo` broker | Label Live tetap mengikuti mode sistem `real`. Akun demo broker diberi keterangan tambahan |

## 6. Aturan data

- Uang dan harga berupa string desimal. `watch-chart` adalah pengecualian (angka float) dan hanya untuk tampilan.
- Uang akun mengikuti `account.currency`, termasuk akun sen (USC). PnL bot (`...Usd`) dan batas risiko selalu dalam USD. Keduanya tidak dijumlahkan.
- Order dibatasi 10 per menit dan 60 per jam pada akun real (`apps/gateway/internal/server/trading_guard.go:25-26`). 429 `trading_write_rate_limited` membawa `Retry-After`. Kill switch tidak dibatasi.
- Mengganti mode akun mematikan AI Autopilot. Mengganti akun Exness tidak menutup posisi di akun lama (`apps/trading-engine/app/runtime.py:1697-1728`).
- Status HTTP saja tidak cukup untuk menilai hasil order. 202 bisa berisi `rejected` atau `failed`. 502 dengan kode `trading_engine_rejected`, `broker_auth_error`, atau `account_*` adalah penolakan pasti. 502 dan 500 lainnya berarti hasilnya belum pasti (`src/lib/desk/act.ts`).
- Setelah broker mengeksekusi, daftar posisi engine bisa tertinggal sesaat, jadi pemeriksaan setelah jawaban hilang diulang.
- Mengganti instrumen ditolak bila ada posisi terbuka atau pending order di instrumen mana pun (`apps/trading-engine/app/runtime.py:3851-3864`).
- Setiap aksi manual di akun real memicu notifikasi WhatsApp.

## 7. Cloudflare Access untuk tamu

Halaman tamu meminta tepat tiga kelompok path, dibuktikan oleh `e2e/tamu.spec.ts`:

- `/tamu` dan `/tamu/*`
- `/_next/static/*`
- `/v1/public/trading/*`

Ketiganya perlu policy Bypass di host aplikasi ini. Langkahnya di `docs/deploy.md`.

Next.js memakai satu lokasi aset untuk seluruh aplikasi, jadi aset tamu tidak bisa dipisah ke bawah `/tamu/` tanpa build kedua. Akibatnya, berkas JavaScript layar pemilik bisa diunduh orang yang mengetahui nama berkasnya. Isinya hanya kode tampilan tanpa data, token, atau rahasia, namanya berupa hash, dan halaman tamu tidak menyebutnya. Semua data pemilik tetap di balik Access, sesi, dan token.

