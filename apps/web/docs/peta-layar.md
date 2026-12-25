# Peta layar dan komponen ke backend

Sumber desain: `docs/desain/`. Semua path API berawalan `/v1/trading` kecuali ditulis lengkap.

Tanda status:

- **Ada**: field dikirim backend.
- **Turunan**: dihitung di klien dari data asli, rumusnya ditulis.
- **Belum ada**: tidak dikirim. Tampil `-` atau disembunyikan. Kode `KB-n` merujuk `kebutuhan-backend.md`.
- **Lokal**: keadaan UI, tidak butuh backend.

## 1. Sumber data bersama

| Kode | Endpoint | Isi yang dipakai |
|---|---|---|
| S1 | `GET /status` | `mode`, `instrument`, `quote`, `marketHours`, `marketFeedSource`, `haltActive`, `realAccountConfigured` |
| S2 | `GET /account` | `balance`, `equity`, `currency`, `leverage`, `floatingPnl`, `realizedPnlToday`, `dailyProfitPct`, `openPositionsCount` |
| S3 | `GET /positions` | `id`, `instrument`, `side`, `volume`, `openPrice`, `currentPrice`, `stopLoss`, `takeProfit`, `floatingPnl`, `sltpOrderId`, `openedAt`, `origin`, `botId`, `botName` |
| S4 | `GET /orders` | `id`, `instrument`, `orderType`, `state`, `side`, `volume`, `price` |
| S5 | `GET /history` | `positionId`, `entryPrice`, `exitPrice`, `netPnl`, `exitReason`, `direction`, `botId`, `positionOrigin`, `timestamp`; `limit` maksimal 100, `cursor` |
| S6 | `GET /risk-limits` | `maxDailyLossUsd`, `maxTotalPositions`, `maxLotPerTrade`, `maxQuoteAgeMs`, `allowPendingOrders`, `instruments` |
| S7 | `GET /autopilot/state` | `config`, `phase`, `running`, `currentActivity`, `nextCycleAt`, `effectiveIntervalSeconds`, `recentLogs`, `dailyLossUsd` |
| S8 | `GET /python-bots` | `items[]` (BotSummary), `activeInstrument`, `killSwitchActive` |
| S9 | `GET /python-bots/chart-activity?instrument=` | `markers`, `positions[]` (`rMultiple`, `slState`, `exitPlan`), `exitPlans` |
| S10 | `GET /candles` | Instrumen aktif: `items` (dengan `volume`), `dailyPivot`, `economicCalendar`, `structures` |
| S11 | `GET /python-bots/watch-chart?instrument=` | Instrumen lain: `bars` (tanpa volume), `quote`, `available`, `reason` |
| S12 | `GET /accounts` | `alias`, `mode`, `accountType`, `currency`, `leverage`, `isActive`, `enabled`, `lastTestStatus`, `envAccount` |
| S13 | `GET /performance/summary` | `portfolioGrowthPct`, `equityCurve`, `cumulativeNetPnl`, `kpis`; satu season, bukan per hari |
| S14 | `GET /orderbook` | `bids`, `asks`, `imbalancePct`, `whaleWalls`, `supported`; hanya instrumen aktif kripto |
| S15 | `GET /events` | `tsWib`, `instrument`, `category`, `event`, `severity`, `renderedMessage` |
| S16 | `GET /python-bots/audit` | `eventType`, `instrument`, `message`, `skipReason`, `createdAt`, `botName` |
| S17 | `GET /python-bots/coordination/exposure` | risiko ke SL per instrumen; batasnya di `GET /python-bots/coordination` |
| S18 | `GET /python-bots/instruments/specs` | Semua instrumen: `digits`, `contractSize`, `centContractSize`, `volumeMin`, `volumeStep`, `marketHours` |
| S19 | `GET /python-bots/trades` | Trade tertutup bot Python: `initialSl`, `finalSl`, `initialTp`, `durationSeconds`, `netPnlUsd` |
| WS | `POST /ws-ticket` | `tick`, `status`, `autopilot_state` |
| P1 | `GET /v1/public/trading/chart` | `items`, `dailyPivot`, `economicCalendar`, `structures`, `quote`, `activity` |

Rumus turunan yang dipakai berulang:

| Nilai | Rumus | Bila tidak bisa |
|---|---|---|
| Perubahan hari ini | (harga sekarang - open H1 pertama hari UTC berjalan) / open itu, dari S11 `H1` | `-` |
| Terendah dan tertinggi hari ini | min dan maks bar H1 hari UTC berjalan | `-` |
| Spread | `ask - bid`; instrumen aktif memakai `quote.spreadPrice` | `-` |
| Lama posisi | sekarang - `openedAt` | `-` |
| R posisi | S9 `rMultiple` untuk posisi bot Python. Posisi AI dan manual tidak punya SL awal | `-`, KB-5 |
| Progres SL ke TP | (`currentPrice` - SL) / (TP - SL) menurut arah | Bilah disembunyikan bila SL atau TP kosong |
| Uang di satu harga (risiko, target, per level) | selisih harga x lot x ukuran kontrak x `accountUnitsPerUsd`, dari S2 dan S18 (`src/lib/pnl.ts`). Perkiraan tanpa komisi dan swap | `-` |
| R trade tertutup | (exit - entry) / (entry - `initialSl`) dari S19, dicocokkan lewat `positionId`. Trade AI dan manual tidak punya SL awal di sini | `-`, KB-5 |
| Pembuat | `origin` (`AI_AUTOPILOT` ke AI Autopilot, `MANUAL` ke Manual). Gateway tidak meneruskan `botId`, jadi untuk `PYTHON_BOT` nama botnya dicari lewat `positionId` di `chart-activity` (posisi) dan `trades` (riwayat) | "Bot Python" bila catatannya tidak ada, "Pembuat tidak diketahui" bila asalnya kosong |
| Label SL | S9 `slState`: `initial` ke SL, `be_plus` ke BE, `trailing` ke Trailing. Posisi lain: bandingkan SL dengan entry | SL |

## 2. Komponen

### Dasar

| Komponen | Sumber | Status dan catatan |
|---|---|---|
| `Icon` | - | Lokal |
| `Button` | - | Lokal |
| `IconButton` | - | Lokal. Badge memakai jumlah dari pemakainya |
| `Segmented` | - | Lokal |
| `Switch` | - | Lokal, nilainya dari pemakainya |
| `Stepper` | S6 | Batas lot dari `instruments[].maxLotPerTrade`. Langkah harga dari digit kuotasi |
| `Sparkline` | S11 | Turunan: close bar H1 |
| `Delta` | - | Menampilkan nilai dari pemakainya |
| `InstrumentMark` | - | Lokal |
| `BotBadge` | S3, S5, S9 | Ada: `botId`, `botName` |
| `StatusPill` | S8, S7 | Ada: `status`. AI: `statusPill` atau `phase` |
| `ModeTag` | S1, S8 | Ada. Posisi: mode sistem. Bot: `executionMode`. Keduanya dibedakan |
| `Wordmark` | - | Lokal |
| `Cover` | - | Hanya sampul galeri desain, tidak dibawa ke aplikasi |

### Akun dan pasar

| Komponen | Sumber | Status dan catatan |
|---|---|---|
| `NavBar` | - | Lokal |
| `ProfileSwitcher` | S1, S12, `GET /demo/profile` | Ada. Ganti ke demo: `PUT /mode`. Ganti akun Exness: `POST /accounts/{id}/activate`, lalu `PUT /mode` bila perlu. Koneksi gagal dari `lastTestStatus`. Keduanya dengan konfirmasi |
| `BalanceHero` | S2, S5 | Saldo, PnL hari ini, floating, jumlah berjalan: Ada. Kurva hari ini: Turunan dari kumulatif `netPnl` S5 |
| `KpiTile` | S2, S13 | Ada |
| `InstrumentRow` | S1, S11, S8 | Harga: Ada. Perubahan dan sparkline: Turunan. Bot: `activeInstruments` |
| `InstrumentTabs` | S1, S11, WS | Harga: Ada. Perubahan: Turunan. Menekan tab hanya mengganti yang dilihat |
| `MarketCard` | P1 | Sudah dibuat. Sebelum KB-1 hanya instrumen aktif |
| `PerformanceCard` | S5, S13 | Hari ini, 7 hari, bulan ini: Turunan dari S5 (jumlah `netPnl`, trade, win rate, profit factor). Drawdown hanya ada untuk season (S13). Riwayat terpotong: beri keterangan, KB-7 |
| `HomeMobile` | S2, S3, S7, S8 | Contoh susunan Beranda mobile, bukan komponen baru |

### Bot dan risiko

| Komponen | Sumber | Status dan catatan |
|---|---|---|
| `BotCard` | S8, S7, S5 | Bot Python: Ada (`todayRealizedPnlUsd` + `todayFloatingPnlUsd`, `openPositionsCount`, `todayTrades`, `winRateToday`, `sizingWarnings`, `orderHolds`). AI Autopilot: PnL, trade, win rate Turunan dari S5 dan S3 dengan `botId` |
| `BotTile` | S8, S7 | Sama dengan BotCard |
| `BotRow` | S8, S7 | Sama dengan BotCard |
| `InstrumentChips` | S8 | Ada: `activeInstruments`, `PUT /python-bots/{id}/instruments/{symbol}`. AI Autopilot hanya mengikuti instrumen aktif |
| `BotSettings` | S7, S8 | AI: `intervalSeconds`, `activePositionIntervalSeconds` lewat `PUT /autopilot/config`. Bot: mode dan start lewat `POST /python-bots/{id}/start`, stop, pause, resume, `PUT .../ai-autopilot`. Bulan ini: `monthRealizedPnlUsd`, `monthTrades`, `monthStartAtWib` |
| `ConfirmSheet` | - | Lokal. Memicu `confirmLive` hanya dari sini |
| `RiskGuard` | S6, S7, S3, S17 | Rugi harian: `dailyLossUsd` dan `maxDailyLossUsd` (tulis jam `dailyLossCheckedAt`). Slot: jumlah posisi dan `maxTotalPositions`. Risiko gabungan: S17. Kill switch: `POST /kill-switch`, buka kunci `POST /kill-switch/reset`. **Teks desain diganti**, karena posisi ikut ditutup |

### Chart

| Komponen | Sumber | Status dan catatan |
|---|---|---|
| `PriceChart` | S10, S11, S9, S7, S14 | Diganti `lightweight-charts`, rincian di bagian 3 |
| `ChartBotFilter` | S9 | Lokal, jumlah dari S3 |
| `OrderLevels` | S3, S9 | SL, TP: Ada. BE, SL+, Trailing, TP bertahap: `exitPlan`, atau `exitPlans[id]` untuk posisi AI. Tanda perkiraan dari `estimated`. Nilai uang per level: Turunan |
| `ChartToolbar` | - | Lokal. Timeframe M1, M5, M15, H1, H4. Kamera menyimpan PNG di perangkat |
| `DrawingTools` | - | Lokal, disimpan per instrumen di perangkat dengan awalan `nyxtrade.` |
| `ChartFullscreen` | - | Lokal |
| `IndicatorList` | `GET /indicator-settings` | Nyala atau mati: Lokal. Pengaturan server dibaca saja, karena memengaruhi AI dan web lama |
| `EventRow` | S10 `economicCalendar` | Waktu, nama, sumber: Ada. Dampak, perkiraan, sebelumnya, mata uang: Belum ada, KB-4. Hitung mundur: Turunan |

### Order

| Komponen | Sumber | Status dan catatan |
|---|---|---|
| `QuickOrder` | S1, WS, `POST /positions` | Bid, ask, spread: Ada. **Desain tidak menampilkan SL**, jadi baris SL ditambahkan. Tombol terkunci sampai SL valid |
| `OrderTicket` | S1, S6, S12, `POST /positions`, `POST /orders` | Limit dan Stop mengikuti `allowPendingOrders`; XAUUSD hanya market. Risiko, target, dan R:R: Turunan |
| `PositionCard` | S3, S9, S8 | Ada, kecuali R posisi AI dan manual. Ubah SL/TP: `PATCH /orders/{sltpOrderId}`, atau `POST /orders` dengan `orderType: "sltp"`. SL ke entry memakai `openPrice`, biaya belum tertutup, KB-9. Tutup: `DELETE /positions/{id}` |
| `PositionTable` | S3, S9 | Sama dengan PositionCard |
| `TradeRow` | S5 | Ada. `exitReason` dipetakan: `SL_HIT`, `SL_PLUS_HIT`, `BE_HIT`, `TP_HIT`, `TP_PARTIAL`, `AI_CLOSE`, `MANUAL_CLOSE`, `BOT_CLOSE`, `STOP_OUT`, `KILL_SWITCH`, `UNKNOWN` |
| `OrderBook` | S14 | Ada untuk BTCUSD dan ETHUSD saat menjadi instrumen aktif. Selain itu: "Order book hanya tersedia untuk instrumen kripto yang aktif" |

### AI

| Komponen | Sumber | Status dan catatan |
|---|---|---|
| `AiHud` | S7 | Keadaan: `running` ke menganalisa, `activeGuardMode` ke mengawal, `phase: active` ke memantau, jadwal tertunda ke terjadwal, selain itu siaga. Hitung mundur dari `nextCycleAt`. Bias dan keyakinan: Belum ada, KB-3, disembunyikan. Pindai sekarang: `POST /autopilot/run-now`, aksi tulis karena siklusnya bisa membuka order |
| `AiPlanCard` | S7 `recentLogs[].planVisuals` | Sisi, jenis, prioritas, zona, trigger, SL, TP: Ada. R:R: Turunan. Status rencana dan masa berlaku: Belum ada, KB-3 |
| `DecisionLogItem` | S7 `recentLogs`, S16 | Siklus AI, jam, harga, isi, receipts: Ada. Instrumen siklus AI: Belum ada, KB-2. Keputusan bot Python dari S16 |
| `ChatMessage` | `POST /chat/stream` | Ada. Riwayat tidak disimpan backend, hanya bertahan selama halaman terbuka |
| `ChatComposer` | `POST /chat/stream` | `message` maksimal 4.000 karakter, `history` maksimal 20. Bisa mengeksekusi order sesuai aturan backend. Nonaktif saat offline. `/new`, `/status`, `/help` dijawab lokal. Nama model tidak ditampilkan (K31) |
| `AiFeed` | S7, S16, chat | Gabungan diurutkan waktu. Baris berjalan memakai `currentActivity` apa adanya |
| `AiDrawer` | S7 | Lokal, ringkasan dari `lastSummary`. Bilah progres hanya hitung mundur nyata dari `lastCycleAt` ke `nextCycleAt` |

### Berbagi

| Komponen | Sumber | Status dan catatan |
|---|---|---|
| `ShareCard` | S2, S3, S5, S11 | Lihat bagian 5 |
| `ShareSheet` | - | Lokal: Web Share, atau unduh PNG |

## 3. Lapisan chart

| Lapisan | Instrumen aktif | Instrumen yang hanya dilihat |
|---|---|---|
| Candle | S10 | S11 |
| Volume, VWAP, VPVR | Turunan dari `volume` S10 | Belum ada (`watch-chart` tanpa volume), KB-8 |
| EMA, SMA, Bollinger, RSI, MACD | Turunan dari candle | Turunan dari candle |
| Pivot harian (P, R1 sampai R3, S1 sampai S3) | `dailyPivot` | Belum ada, KB-8 |
| FVG, likuiditas, EQH/EQL, sesi, PDH/PDL, pola candle | `structures` | Belum ada, KB-8 |
| POC, VAH, VAL, pPOC | `structures.volumeProfile` | Belum ada, KB-8 |
| Whale Walls | S14 `whaleWalls` | Belum ada, KB-8 |
| Rencana AI | S7 `planVisuals` | Disembunyikan |
| Rekomendasi entry | `POST /python-bots/{botId}/backtest`, sekali per candle M5 | Sama |
| Pola candle | Sweep dan Tweezer dari `structures.patternMarkers`, Engulfing dan Hammer dari candle (`src/lib/desk/patterns.ts`) | Sama |
| Posisi, entry, exit | S3, S9 | S3, S9 (`chart-activity` menerima instrumen apa pun) |
| Pending order | S4, tanpa nama pembuat, KB-10 | S4 |
| Label tren ("Bullish kuat") | Belum ada, KB-3 | Belum ada |

Instrumen yang hanya dilihat selalu diberi keterangan "Hanya dilihat" dan tombol terpisah "Jadikan instrumen aktif" (`PUT /instrument`).

## 4. Layar

| Layar desain | Rute usulan | Isi dan sumber |
|---|---|---|
| `Main`, `DBeranda`, `TBeranda`, `TLBeranda` | `/` | Hero S2; posisi S3 dan S9; bot S8 dan S7; instrumen S11; performa dan trade S5; keputusan AI S7 |
| `Pasar`, `DPasar`, `TPasar`, `TLPasar` | `/pasar` | Instrumen dan chart area S11; level terdekat dari S10 (hanya instrumen aktif); kalender S10; bot S8; HUD S7 |
| `Terminal`, `DTerminal`, `TTerminal`, `TLTerminal` | `/terminal` | Chart bagian 3; order cepat dan tiket; posisi, order, riwayat; AI, rencana, bot, book |
| `LayarPenuh` | `/terminal` (keadaan layar penuh) | Sama dengan Terminal, feed AI tetap ada |
| - (permintaan pemilik, K37) | `/terminal` (layar pantau, desktop) | Chart tiap instrumen: S10 dan S9 untuk instrumen aktif, S11 untuk yang lain. Floating dari akun |
| `Bot`, `DBot`, `TBot`, `TLBot` | `/bot` | BotCard, BotSettings, posisi milik bot, RiskGuard, log audit S16 |
| `AI`, `DAI`, `TAI`, `TLAI` | `/ai` | Feed, log dengan filter bot, HUD, rencana |
| `Masuk`, `DMasuk`, `TMasuk`, `TLMasuk` | `/login` | `/v1/auth/*`. Harga dan garis di panel: Belum ada tanpa login. Memakai P1 bila chart publik aktif (instrumen aktif saja), selain itu panel polos |
| `Tamu`, `DTamu`, `TTamu`, `TLTamu` | `/tamu` | Sudah dibuat dari `GET /v1/public/trading/board` (KB-1). Selama belum ada, satu kartu dari chart publik |
| `TamuChart`, `DTamuChart`, `TTamuChart`, `TLTamuChart` | `/tamu/[symbol]` | Sudah dibuat dari `GET /v1/public/trading/chart` dan `board`. Lot, PnL, R, nama bot tampil `-` dan riwayat disembunyikan sampai KB-1. Chat tampil setelah KB-11. Alat gambar dan layar pantau sama dengan chart pemilik. Rekomendasi entry dan Whale Walls tampil setelah KB-16 |

## 5. Dialog dan bagian tanpa komponen sendiri

| Bagian | Sumber | Status |
|---|---|---|
| Notifikasi (lonceng) | S15 | Ada. Nama bot tidak selalu tersedia sebagai field. Tanda sudah dibaca: Lokal |
| Notifikasi pola, Rekomendasi Entry, dan posisi | S3, S5, S10, S11, dan chart publik untuk tamu | Turunan, dihitung di browser. Pilihannya: Lokal |
| Log audit bot | S16 | Ada untuk bot Python. AI Autopilot memakai S7 `recentLogs` |
| Atur SL dan TP | S3 | Ada. "Hasil bila tersentuh" dalam uang: Turunan |
| Daftar pending order | S4 | Ada. Batalkan: `DELETE /orders/{id}`. Pembuat: Belum ada, KB-10 |
| Level terdekat dari harga | S10 | Turunan dari level yang ada. Hanya instrumen aktif |
| Diperbarui jam sekian | Waktu respons terakhir | Turunan |
| Stop bot (rail) | `POST /python-bots/pause-all`, `POST /autopilot/stop`, `POST /kill-switch` | Ada. Dialog dua pilihan, lihat K13 di `status.md` |
| Bagikan portfolio | S2, S5 | PnL, jumlah trade, win rate, profit factor: Turunan. Persen: PnL dibagi (saldo sekarang - PnL periode), `-` bila ada setoran atau penarikan (`kind: "balance"`). Kontribusi per bot: Turunan dari `botId` |
| Bagikan order berjalan | S3, S9, S11 | Ada. Garis harga dari S11, 24 bar sebelum entry sampai sekarang, timeframe terkecil yang muat dalam 500 bar. Tanpa bar: entry dan harga terakhir |
| Bagikan trade selesai | S5, S11 | Bot Python: SL, TP, R, dan lama posisi dari S19. AI dan manual: lama posisi Turunan dari pasangan `open` dan `close`; SL, TP, R disembunyikan, KB-5. Trade tanpa arah atau harga entry tidak punya tombol Bagikan |
| Data basi, putus, offline | WS, `quote.observedAt`, `maxQuoteAgeMs` | Turunan. Dua tingkat kunci, lihat K16 di `status.md` |
| Pasar tutup | S1 `marketHours`, S18 `marketHours` | Ada untuk semua instrumen |

## 6. Yang sengaja tidak dibawa

Parameter bot, Backtrade Lab, jurnal riset, Router AI, hub MCP, notifikasi WhatsApp, editor strategi, form akun Exness, dan perubahan batas risiko tetap di Nyxholm lama, sesuai README desain.
