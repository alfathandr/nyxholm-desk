# Kebutuhan backend

Daftar ini hanya catatan. Backend dipakai apa adanya, dan tidak ada yang dikerjakan di sana dari repo ini. Frontend yang menyesuaikan, jadi tidak satu pun butir di sini menahan pekerjaan. KB-12 dihapus atas keputusan pemilik. KB-6 dihapus karena uang per harga bisa dihitung di klien dari data yang sudah ada. Path berkas mengacu ke repo `alfathandr/nyxholm` commit `287cdea`. Prioritas: **Tinggi** memengaruhi keselamatan atau fitur inti, **Sedang** memengaruhi kelengkapan layar, **Rendah** bisa ditunda.

| Kode | Kebutuhan | Prioritas | Sementara ini |
|---|---|---|---|
| KB-1 | Data tamu: pilih instrumen, lot, PnL, nama bot, riwayat | Sedang | Selesai di PR 138 repo Nyxholm, sudah di-merge |
| KB-2 | Instrumen dan jenis di log AI | Sedang | Label "Instrumen aktif", atau dibaca dari teks bila pasti |
| KB-3 | Bias, keyakinan, tren, status dan masa berlaku rencana | Rendah | Disembunyikan |
| KB-4 | Dampak, perkiraan, nilai sebelumnya di kalender | Rendah | Disembunyikan, filter dampak tidak ditampilkan |
| KB-5 | SL awal dan R untuk posisi dan trade AI atau manual (bot Python sudah ada) | Rendah | `-` |
| KB-7 | Performa per periode dan per bot | Sedang | Dihitung dari riwayat |
| KB-8 | Analisa dan volume untuk instrumen non-aktif | Sedang | Keterangan tidak tersedia |
| KB-9 | Harga impas sebenarnya | Sedang | SL ke `openPrice` dengan keterangan |
| KB-10 | Pembuat pending order | Tinggi | "Pembuat tidak dikirim backend" |
| KB-11 | Chat tamu terpisah | Rendah | Disembunyikan |
| KB-13 | Hentikan empat bot dalam satu panggilan | Rendah | Dua panggilan yang sudah ada |
| KB-14 | Push untuk aplikasi baru | Rendah | Tidak ditawarkan |
| KB-15 | Host kedua, karena aplikasi dipasang di hostnya sendiri | Tinggi | Halaman terbuka, tetapi login ditolak dengan pesan yang menyebut alasannya |

## KB-1 Data tamu

Kontrak lengkap dan prompt siap tempel: `docs/prompt-backend-tamu.md`. Halaman tamu di repo ini sudah memakainya. Backend mengerjakannya di PR 138 (`9a59bc2`), tanpa chat (KB-11). `volume` dan `pnlUsd` bisa `null` bila angkanya akan membuka jenis akun, dan tampil `-`.

- **Endpoint**: `GET /v1/public/trading/board` (baru), dan parameter `instrument` di `GET /v1/public/trading/chart`.
- **Bentuk**: `GuestBoard` dan `PublicChartResponse` di `src/lib/api/public.ts`.
- **Alasan**: layar `Tamu` dan `TamuChart` menampilkan empat instrumen, lot, PnL, nama bot, riwayat, dan keputusan semua bot. Chart publik yang ada hanya berisi instrumen aktif.
- **Risiko**: lot dan PnL bersama-sama memungkinkan tamu menebak jenis akun, karena akun sen terlihat dari besarnya PnL per lot. Karena itu kontraknya meminta lot standar dan USD untuk semua akun. Angkanya tetap menunjukkan ukuran trade. Bila pemilik tidak menginginkannya, `volume` dan `pnlUsd` dikirim `null` dan halaman menampilkan `-`.
- **Sebelum ada**: halaman tamu menampilkan instrumen aktif saja, tanpa lot, PnL, pembuat, riwayat, dan chat.
- **Berkas**: `apps/gateway/internal/server/trading_public.go`, `apps/gateway/internal/server/wiring.go`, `apps/trading-engine/app/public_chart.py`, `apps/trading-engine/app/api/router.py` (`/public-chart/activity`).

## KB-2 Instrumen di log AI

- **Endpoint**: `GET /v1/trading/autopilot/state`, `recentLogs[]`.
- **Bentuk**: tambah `instrument`, `kind: "cycle" | "bot_guard"`, `botId`, `positionId`.
- **Alasan**: feed menyebut instrumen tiap keputusan. Sekarang instrumen penjaga bot hanya ada di dalam teks, dan log lama bisa salah label setelah instrumen aktif diganti.
- **Risiko**: rendah, hanya tambahan field.
- **Berkas**: `apps/trading-engine/app/schemas/trading.py` (`TradingAutopilotLogItem`), `app/pybots/autopilot_guard.py:727-755`.

## KB-3 Bias, keyakinan, dan status rencana

- **Endpoint**: `autopilot/state`.
- **Bentuk**: `bias`, `confidencePct`, serta `planVisuals[].status` dan `planVisuals[].expiresAt`.
- **Alasan**: ditampilkan di `AiHud`, `AiPlanCard`, dan legenda chart.
- **Risiko**: angka keyakinan dari model mudah disalahartikan sebagai peluang menang. Lebih baik dihapus dari desain daripada ditambahkan.
- **Berkas**: `app/bot/autopilot_context.py:1505-1560`, `app/bot/autopilot.py`.

## KB-4 Kalender ekonomi

- **Endpoint**: `GET /v1/trading/candles`, `economicCalendar.events[]`.
- **Bentuk**: tambah `currency`, `impact`, `forecast`, `previous`.
- **Alasan**: `EventRow` menampilkan keempatnya. Sumber sekarang (BLS, BEA, Fed) hanya memberi jadwal.
- **Risiko**: butuh sumber data baru, mungkin berlisensi.
- **Berkas**: `app/schemas/trading.py` (`TradingCalendarEvent`).

## KB-5 SL awal dan R

- **Endpoint**: `GET /v1/trading/positions`, `GET /v1/trading/history`.
- **Bentuk**: `initialStopLoss`, `rMultiple`. Riwayat juga `stopLoss`, `takeProfit`, `openedAt`.
- **Alasan**: R dihitung dari SL awal. SL yang sudah digeser memberi angka salah.
- **Risiko**: rendah. Posisi yang dibuka di luar sistem tetap `null`.
- **Berkas**: `app/schemas/trading.py`, `app/api/router.py:269-291`, `app/ledger/`.

## KB-7 Performa per periode

- **Endpoint**: `GET /v1/trading/performance/summary?from=&to=`.
- **Bentuk**: ringkasan yang ada, ditambah `byBot[]`.
- **Alasan**: kartu performa punya pilihan hari ini, 7 hari, dan bulan ini. Sekarang harus mengambil riwayat halaman demi halaman.
- **Risiko**: beban query. Rendah.
- **Berkas**: `apps/gateway/internal/server/trading_performance.go`, `app/ledger/performance.py`.

## KB-8 Analisa instrumen non-aktif

- **Endpoint**: `GET /v1/trading/python-bots/watch-chart`.
- **Bentuk**: tambah `volume` di `bars`, lalu `dailyPivot`, `structures`.
- **Alasan**: tab instrumen lain sekarang hanya menampilkan candle.
- **Risiko**: beban ke feed bila banyak yang membuka.
- **Berkas**: `app/pybots/api.py:793-823`.

## KB-9 Harga impas sebenarnya

- **Endpoint**: `GET /v1/trading/positions`.
- **Bentuk**: `trueBreakevenPrice`, `breakevenFeeBufferUsd`. Engine sudah menghitungnya untuk AI.
- **Alasan**: tombol "SL ke entry" pada `openPrice` masih bisa rugi karena komisi dan swap.
- **Risiko**: rendah.
- **Berkas**: `app/bot/autopilot_context.py:1505-1511`, `app/schemas/trading.py`.

## KB-10 Pembuat pending order

- **Endpoint**: `GET /v1/trading/orders`.
- **Bentuk**: `origin`, `botId`, `botName`.
- **Alasan**: aturan proyek mewajibkan pembuat disebut di setiap entry.
- **Risiko**: rendah.
- **Berkas**: `app/schemas/trading.py` (`TradingOrder`), `app/api/router.py`.

## KB-11 Chat tamu

- **Endpoint**: `POST /v1/public/trading/chat/stream`.
- **Bentuk**: `{instrument, message, history}`, jawaban SSE seperti chat pemilik. Rinciannya di `docs/prompt-backend-tamu.md` Bagian 3. Halaman tamu menampilkan chat hanya bila `board.chat` bernilai `true`.
- **Alasan**: ada di desain tamu.
- **Risiko**: tinggi. Harus agent terpisah tanpa alat, tanpa akses akun, dengan batas laju per IP dan batas biaya. Prompt injection harus diuji.
- **Berkas**: baru. Jangan memakai `app/chat/hermes.py`, karena modul itu bisa mengeksekusi order.

## KB-13 Hentikan empat bot dalam satu panggilan

- **Yang sudah ada**: `POST /v1/trading/python-bots/pause-all` menjeda tiga bot Python tanpa menutup posisi (`app/pybots/orchestrator.py:993-997`), dan `POST /v1/trading/autopilot/stop` menghentikan AI Autopilot. Bila AI masih memegang posisi, statusnya `winding_down` (`app/bot/autopilot.py:1483-1491`).
- **Kebutuhan**: `POST /v1/trading/pause-all` yang mencakup keempatnya.
- **Alasan**: dua panggilan tidak atomik. Bila salah satunya gagal, layar harus menyebut bot mana yang masih berjalan.
- **Risiko**: rendah.
- **Berkas**: `app/runtime.py`, `app/pybots/orchestrator.py`, `apps/gateway/internal/server/trading_python_bots.go`.

## KB-14 Push

- **Endpoint**: `POST /v1/push/subscribe` sudah ada dan menerima langganan dari service worker mana pun.
- **Kebutuhan**: penanda aplikasi pada langganan, dan event trading sebagai sumber push. Pemakaian `Notif.Notify` yang ditemukan bukan dari trading.
- **Alasan**: langganan dari aplikasi baru akan menerima semua notifikasi Nyxholm (surat, monitoring), dan perangkat dengan dua aplikasi menerimanya dua kali.
- **Risiko**: sedang.
- **Berkas**: `apps/gateway/internal/monitor/notify.go`, `apps/gateway/internal/server/monitoring.go:353-378`, `apps/gateway/internal/server/trading_events.go`.

## KB-15 Host kedua

Pemilik memilih host sendiri di root (24 Desember 2026). Selama ini belum ada, gateway menjawab 403 `cross_origin_denied` untuk semua POST, PUT, PATCH, dan DELETE dari host baru, dan menolak WebSocket. Itu mencakup login, order, dan harga langsung.

- **Yang sudah ada**: satu `NYX_APP_ORIGIN`, dan RP ID harus sama dengan host origin itu.
- **Tahap 1, daftar origin tambahan**: variabel baru, misalnya `NYX_EXTRA_ORIGINS=https://<host baru>`, dipakai oleh `middleware.CrossOrigin` dan `OriginHosts` milik WebSocket trading. RP ID tidak berubah. Dengan ini "Masuk dari perangkat lain" cukup untuk masuk: kode dibuat di host baru dan disetujui dengan passkey di `app.alfathandr.tech/login/approve`.
- **Tahap 2, passkey langsung di host baru**: tambahkan origin yang sama ke `RPOrigins`, dan sajikan `https://app.alfathandr.tech/.well-known/webauthn` berisi `{"origins": ["https://<host baru>"]}`. Browser mengambil berkas itu tanpa cookie, jadi path tersebut perlu Bypass di Cloudflare Access. RP ID tetap `app.alfathandr.tech`, jadi passkey yang sudah terdaftar tetap berlaku. Perlu browser yang mendukung Related Origin Requests.
- **Jangan**: mengganti `NYX_APP_ORIGIN` atau RP ID ke host baru. Nyxholm lama dan passkey yang ada berhenti berfungsi.
- **Risiko**: sedang sampai tinggi, karena menyentuh pemeriksaan keamanan login. Daftar harus berisi origin persis, tanpa pola. Sesi kedua host terpisah karena cookie berlaku per host.
- **Berkas**: `apps/gateway/internal/config/config.go:44`, `:146-174`, `apps/gateway/internal/middleware/middleware.go:138-168`, `apps/gateway/internal/httpapi/router.go:125`, `apps/gateway/internal/server/wiring.go:205`, `:498`, `apps/gateway/internal/auth/passkeys.go:66-70`.

Tahap 1 sudah ada di gateway sejak 25 Desember 2026 (`NYX_EXTRA_ORIGINS`, PR 137 di repo Nyxholm). Tahap 2 belum ada, dan disusun dari membaca kode saja.

## KB-16 Rekomendasi entry dan Whale Walls untuk tamu

- **Yang sudah ada**: chart pemilik memakai `POST /v1/trading/python-bots/{botId}/backtest`, yang membaca setelan bot tersimpan dan tidak bergantung pada status bot. Rute itu butuh sesi pemilik.
- **Kebutuhan**: field `recommendation` dan `whaleWalls` di `GET /v1/public/trading/chart`, ditambah rute baca `GET /v1/trading/python-bots/{botId}/signal` yang berlaku untuk semua bot. Kontraknya di `docs/prompt-backend-rekomendasi.md`.
- **Alasan**: chart tamu dipakai untuk analisa dan harus punya indikator yang sama dengan chart pemilik. Selama field-nya belum dikirim, tombol dan indikatornya tidak tampil di chart tamu.
- **Risiko**: sedang. Penghitungan harus di-cache per candle M5 supaya tamu tidak membebani engine, dan nama bot, lot, serta mode tidak boleh ikut terkirim.
- **Berkas**: `app/pybots/lab.py:384`, `app/api/public.py`, `apps/gateway/internal/server/trading_public.go`.
