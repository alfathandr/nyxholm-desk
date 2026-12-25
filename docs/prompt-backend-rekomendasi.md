# Prompt backend: rekomendasi entry dan Whale Walls untuk tamu

Tempel seluruh isi di bawah garis ke sesi AI yang mengerjakan repo `alfathandr/nyxholm`. Bentuk datanya sama dengan yang dibaca aplikasi ini (`src/lib/api/public.ts`). Setelah backend di-deploy, chart tamu menampilkannya sendiri tanpa deploy ulang frontend.

Chart pemilik tidak menunggu pekerjaan ini. Rekomendasinya sudah berjalan lewat `POST /v1/trading/python-bots/{botId}/backtest`.

---

Balas selalu dalam Bahasa Indonesia.

# Tugas: sinyal terakhir strategi bot untuk chart, termasuk chart tamu

Frontend di `https://trade.alfathandr.tech` menampilkan kotak "Rekomendasi Entry" di chart: entry, SL, dan TP dari sinyal terakhir strategi bot. Kotak ini hanya indikator untuk pembacaan chart manual. Tidak ada order yang dikirim karenanya, sekarang maupun nanti.

Kerjakan bagian backend di repo ini: gateway Go (`apps/gateway`) dan engine Python (`apps/trading-engine`). Jangan mengubah frontend. Baca dulu:

- `apps/trading-engine/app/pybots/lab.py`: `backtest`, `_replay`, dan `_simulate`.
- `apps/trading-engine/app/pybots/config.py`: `BOT_IDS` dan `effective_config`.
- `apps/trading-engine/app/pybots/api.py`: rute bot.
- `apps/trading-engine/app/api/public.py`: `PublicMarket`, sumber `GET /v1/public/trading/chart?instrument=`.
- `apps/gateway/internal/server/trading_public.go`: struct daftar izin, cache, dan saklar pemilik.

Bila isi kode berbeda dari yang ditulis di sini, ikuti kode dan laporkan perbedaannya.

## Aturan yang tidak boleh dilanggar

1. Hanya baca. Tidak membuka posisi, tidak menulis posisi virtual, tidak mengubah setelan, status, cooldown, atau instrumen aktif, dan tidak menulis audit.
2. Setelan diambil dari konfigurasi bot yang tersimpan, termasuk override per instrumen, sesi, konfirmasi, `reverseSignal`, dan mode exit. Tidak ada angka strategi yang ditulis ulang di tempat lain. Setelah setelan bot diubah, sinyalnya ikut berubah tanpa deploy.
3. Sinyal tidak bergantung pada status bot: tetap dihitung saat bot mati, dijeda, cooldown, memegang posisi, tertahan blackout berita, atau saat kill switch aktif.
4. Berlaku untuk semua bot di `BOT_IDS`. Tidak ada cabang khusus untuk satu bot. Bot baru yang didaftarkan ikut terdukung.
5. Tamu tidak boleh mengetahui jenis akun, mode akun, mode bot, saldo, ekuitas, margin, lot, risiko, nama akun, maupun nama bot sumber rekomendasi.
6. Jangan mengubah logika trading, risk guard, scan bot, AI Autopilot, atau hasil `backtest` yang sudah ada.

## Bagian 1: penghitung sinyal bersama (engine)

Buat satu fungsi, misalnya `lab.latest_signal(eng, bot, instrument)`, yang memakai mesin replay yang sama dengan `backtest`.

- Rentang 8 jam terakhir, batas umur sinyal 4 jam (`VIRTUAL_TIMEOUT_SECONDS`), satu sinyal pada satu waktu.
- Ukuran lot tidak boleh menahan sinyal. `BLOCKED_MIN_LOT_RISK` bergantung pada ukuran risiko akun, bukan pada strategi, jadi lewati pemeriksaan itu di fungsi ini saja. `fixedLot` tetap dipakai apa adanya karena menjadi dasar konversi SL dan TP dalam USD.
- Hasil: sinyal terakhir dengan `outcome` `open`, `tp`, `sl`, atau `expired`. `timeout` karena candle sudah habis berarti `open`. `timeout` karena mencapai 4 jam berarti `expired`.
- Spread yang dipakai: spread quote terakhir. Selama sinyal masih `open`, simpan spread dan awal rentang yang dipakai saat pertama dihitung, supaya entry, SL, dan TP tidak bergeser.
- Simpan hasil di memori per `(botId, instrument, revisi setelan)`. Hitung ulang hanya setelah candle M5 baru tutup atau revisi setelan berubah. Permintaan bersamaan digabung, dan penghitungan berjalan di luar event loop. Jumlah tamu tidak boleh menambah beban.
- Bila candle M1 belum cukup, hasilnya "tidak tersedia", bukan "tidak ada sinyal".

`hyper_scalper` memakai data tick yang tidak ada di candle. Sebutkan keterbatasannya di jawaban pemilik, jangan mengarang tick.

## Bagian 2: rute pemilik

`GET /v1/trading/python-bots/{botId}/signal?instrument=XAUUSD`, di balik sesi dan token yang sama dengan rute bot lain.

```jsonc
{
  "botId": "mm_hunter",
  "instrument": "XAUUSD",
  "configRevision": 12,
  "computedAt": "2026-12-25T10:00:10Z",
  "signal": {                          // null bila tidak ada sinyal dalam 8 jam
    "side": "buy",                     // buy | sell
    "entryPrice": "4474.80",           // string desimal sesuai digit instrumen
    "stopLoss": "4468.96",
    "takeProfit": "4491.71",           // null bila strateginya tanpa TP
    "openedAt": "2026-12-25T09:35:00Z",
    "outcome": "open"                  // open | tp | sl | expired
  },
  "limitations": []
}
```

Bot atau instrumen tidak dikenal: 404 dan 422 seperti rute bot lain. Candle belum cukup: 409 `no_history`.

## Bagian 3: chart tamu

Tambahkan dua field opsional di jawaban `GET /v1/public/trading/chart?instrument=`:

```jsonc
{
  "recommendation": {                  // null bila tidak ada sinyal dalam 8 jam
    "side": "buy",
    "entryPrice": "4474.80",
    "stopLoss": "4468.96",
    "takeProfit": "4491.71",
    "openedAt": "2026-12-25T09:35:00Z",
    "outcome": "open"
  },
  "whaleWalls": [                      // hanya BTCUSD dan ETHUSD, maksimum 6
    { "side": "ask", "price": "96480.00", "notionalUsd": "4200000" }   // side: bid | ask
  ]
}
```

- `recommendation` memakai fungsi Bagian 1. Bot sumbernya satu pengaturan server, bawaan `mm_hunter`, dan menerima semua bot di `BOT_IDS`. Jangan mengirim nama atau id bot, alasan sinyal, lot, atau revisi setelan.
- Field `recommendation` dihilangkan bila tidak bisa dihitung. `null` hanya berarti "sudah dihitung dan tidak ada sinyal".
- `whaleWalls` memakai sumber yang sama dengan `GET /v1/trading/orderbook`, untuk instrumen yang diminta tanpa mengganti instrumen aktif. Hilangkan field-nya untuk instrumen lain atau bila sumbernya tidak menjawab. Simpan di memori minimal 5 detik.
- Kegagalan salah satu bagian tidak boleh menggagalkan jawaban chart.
- Gateway menyaring dengan struct sendiri: hanya field di atas, harga harus angka terhingga dan positif, `side` dan `outcome` hanya nilai yang disebut. Objek yang tidak lolos dibuang.
- Jawaban tanpa parameter `instrument` tidak berubah. Saklar pemilik, `Cache-Control: no-store`, dan batas laju tetap seperti sekarang.

## Test yang harus ada

1. Untuk setiap bot di `BOT_IDS`: hasil fungsi sama saat bot menyala, mati, dijeda, cooldown, dan saat kill switch aktif.
2. Tidak ada order, posisi virtual, audit, atau perubahan setelan setelah fungsi dipanggil.
3. Mengubah setelan bot (misalnya jarak SL) mengubah hasil pada pemanggilan berikutnya.
4. Setelan risiko kecil tidak menghilangkan sinyal.
5. Entry, SL, dan TP sama dengan `backtest` untuk rentang, spread, dan setelan yang sama.
6. Sinyal yang masih `open` tidak bergeser saat spread berubah.
7. Seratus permintaan tamu dalam satu candle M5 menghasilkan satu penghitungan per instrumen.
8. Gateway: engine palsu yang mengirim `botId`, `botName`, `volume`, `mode`, atau `reason` di dalam `recommendation` tidak membuat field itu muncul di jawaban.
9. Candle M1 kurang: rute pemilik 409, chart tamu tetap 200 tanpa `recommendation`.
10. `whaleWalls` untuk BTCUSD bisa dibaca saat instrumen aktif XAUUSD, dan instrumen aktif tidak berubah.

## Cara kerja

- Perbarui definisi API di folder `api` bila rute sejenis didefinisikan di sana, lalu jalankan generatornya sesuai cara repo ini.
- Kerjakan di branch, jalankan lint, test, dan pemeriksaan tipe yang dipakai CI, lalu buka PR. Jangan merge. Push ke `main` men-deploy produksi.
- Jangan mengubah Traefik, Cloudflare, atau `.env` produksi. Aplikasi harus tetap berjalan tanpa variabel baru.
- Jangan mengirim order atau mengganti pengaturan di produksi saat menguji.

Laporkan di akhir: berkas yang berubah, contoh jawaban rute pemilik dan `chart?instrument=BTCUSD` dari engine mode `demo_sim`, waktu hitung per instrumen, hasil test, hal yang belum diuji, dan perbedaan dari kontrak di atas bila ada.
