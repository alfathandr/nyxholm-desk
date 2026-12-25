# Profile: Exness Raw Spread (`raw_spread`)

Berlaku bersama General Strategy. Jika ada konflik, aturan yang lebih ketat menang.

## 1. Spesifikasi

| Item | Nilai |
|---|---|
| Suffix simbol | `r` atau tanpa suffix |
| Mata uang akun | USD |
| Spread | Mulai 0.0 |
| Eksekusi | Market execution |
| Margin Call / Stop Out | 30% / 0% |
| Komisi | Per sisi, dibebankan saat open dan saat close |

Komisi per sisi, USD per 1.0 lot:

| Instrumen | Per sisi | Round trip (RT) |
|---|---|---|
| XAUUSD dan major FX | maksimum $3.50 | $7.00 |
| BTCUSD | $2.00 | $4.00 |
| ETHUSD | $0.25 | $0.50 |

Untuk 0.01 lot, komisi RT gold dan major FX = $0.07.

## 2. Biaya & Matematika

Spread hampir nol, tapi komisi adalah biaya utama. Selalu pakai round trip di BE+ dan cost gate.

```
commissionPrice = {{roundTripCommission}} / {{contractSize}}
costPrice       = {{liveSpread}} + commissionPrice
BE+ offset      = {{liveSpread}} + commissionPrice + |swap| + minBuffer
```

Contoh XAUUSD, RT $7.00 per lot, contract 100 oz:
- commissionPrice = 7.00 / 100 = 0.07.
- Spread live 0.10 -> costPrice = 0.17.
- Lot 0.05 (5 oz): komisi RT = 7.00 x 0.05 = $0.35. Spread = 0.10 x 5 = $0.50. Total biaya = $0.85.
- BE+ offset = 0.10 + 0.07 + swap 0.02 + minBuffer 0.10 = 0.29. BUY di 2400.00 -> BE+ di 2400.29.
- Target pertama minimal 3x costPrice = 0.51.

Contoh BTCUSD, RT $4.00 per lot, contract 1 BTC:
- commissionPrice = 4.00 / 1 = 4.00 dalam harga. Lot 0.01: komisi RT = $0.04.
- Untuk BTC, komisi dalam harga sering lebih besar dari spread. Hitung, jangan asumsi.

Contoh ETHUSD, RT $0.50 per lot: komisi kecil, spread live yang dominan.

Jika `{{roundTripCommission}}` live tidak tersedia, engine memakai `commission_fallback.json`.

## 3. Eksekusi

- Market execution. Hitung risiko dari harga isi aktual.
- Komisi dipotong saat open dan saat close. Hitung kedua sisi sejak sebelum entry.
- Kirim SL dan TP bersama order, verifikasi di server.
- Gold (XAUUSD, XAUUSDr): dilarang pending dan limit order. Market hanya setelah setup terkonfirmasi.
- Deviation maksimum `{{maxChasePrice}}`.
- Spread 0.0 bisa melebar tiba-tiba. Baca `{{liveSpread}}` tepat sebelum kirim order.

## 4. Manajemen Risiko

- Risiko per trade <= `{{maxRiskPerTrade}}`. Masukkan komisi RT ke perhitungan risiko:

```
risikoTotal = jarak_SL_harga * contractSize * lot + komisiRT * lot + spread * contractSize * lot
```

Contoh: SL 3.00, lot 0.05 gold: 3.00 x 100 x 0.05 = $15.00. Komisi RT $0.35, spread $0.50. Total $15.85.

- Jika risikoTotal pada `{{minLot}}` melebihi `{{maxRiskPerTrade}}`, SKIP.
- Margin Call 30%: jaga margin level di atas 300%.
- Scalping dengan target di bawah 3x costPrice tidak layak. Biaya memakan edge.

## 5. Taktik yang Cocok

1. Scalping M1 sampai M5 dengan target kecil, karena spread nyaris nol. Syarat: target >= 3x costPrice.
2. Sweep and reclaim di London dan overlap.
3. Breakout-retest dengan SL ketat yang tetap di belakang struktur plus buffer ATR.
4. Hindari scalping bertubi-tubi di gold: tiap trade membayar $0.07 per 0.01 lot. 100 trade 0.01 lot = $7.00 komisi.
5. Posisi lebih panjang (M15 ke atas) mengurangi dampak komisi per R.
6. Ratchet General: BE+ di 1R dengan komisi RT sudah masuk offset.

## 6. Larangan Teknis

1. Jangan menghitung BE+ dengan komisi satu sisi. Selalu round trip.
2. Jangan menganggap spread 0.0 berarti biaya 0.
3. Jangan entry jika `{{liveSpread}}` > `{{maxSpreadPrice}}`.
4. Jangan entry jika target < 3x costPrice.
5. Jangan kirim pending atau limit di varian gold.
6. Jangan melebarkan SL setelah entry.
7. Jangan menyentuh posisi manual tanpa izin.
