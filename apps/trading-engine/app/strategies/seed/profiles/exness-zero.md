# Profile: Exness Zero (`zero`)

Berlaku bersama General Strategy. Jika ada konflik, aturan yang lebih ketat menang.

## 1. Spesifikasi

| Item | Nilai |
|---|---|
| Suffix simbol | `z` atau tanpa suffix |
| Mata uang akun | USD |
| Spread | 0.0 selama 95% hari di 30 instrumen utama |
| Eksekusi | Market execution |
| Margin Call / Stop Out | 30% / 0% |
| Komisi | Per sisi, dibebankan saat open dan saat close |

Komisi per sisi, USD per 1.0 lot:

| Instrumen | Per sisi | Round trip (RT) |
|---|---|---|
| XAUUSD | $5.50 | $11.00 |
| BTCUSD | $4.375 | $8.75 |
| ETHUSD | $0.50 | $1.00 |
| Forex | mulai $0.05 | mulai $0.10 |

Untuk 0.01 lot gold, komisi RT = $0.11.

## 2. Biaya & Matematika

Spread 0.0 berarti biaya hampir seluruhnya komisi. Pakai All-In Cost Gate.

```
commissionPrice = {{roundTripCommission}} / {{contractSize}}
allInCost       = {{liveSpread}} + commissionPrice
BE+ offset      = {{liveSpread}} + commissionPrice + |swap| + minBuffer
```

Contoh XAUUSD, RT $11.00 per lot, contract 100 oz:
- commissionPrice = 11.00 / 100 = 0.11.
- Spread live 0.00 -> allInCost = 0.11.
- Lot 0.05 (5 oz): komisi RT = 11.00 x 0.05 = $0.55. Spread $0.
- BE+ offset = 0.00 + 0.11 + swap 0.02 + minBuffer 0.10 = 0.23. BUY di 2400.00 -> BE+ di 2400.23.
- Bandingkan jika spread melebar ke 0.30: allInCost = 0.41, BE+ offset = 0.53. Biaya naik hampir 4x.

Contoh BTCUSD, RT $8.75 per lot, contract 1 BTC:
- commissionPrice = 8.75 dalam harga. Lot 0.01: komisi RT = $0.0875.
- Target BTC harus jauh di atas 8.75 x 3 = 26.25 dalam harga.

Contoh ETHUSD, RT $1.00 per lot: komisi kecil, allInCost didominasi spread live.

Jika `{{roundTripCommission}}` live tidak tersedia, engine memakai `commission_fallback.json`.

## 3. Eksekusi

- Market execution. Hitung risiko dari harga isi aktual.
- Komisi dibebankan dua kali (open dan close). Masukkan keduanya sebelum entry.
- Kirim SL dan TP bersama order, verifikasi di server.
- Gold (XAUUSD, XAUUSDz): dilarang pending dan limit order. Market hanya setelah setup terkonfirmasi.
- Deviation maksimum `{{maxChasePrice}}`.

### All-In Cost Gate

Sebelum entry, semua syarat ini harus lolos:
1. `allInCost` x 3 <= jarak ke target pertama.
2. `{{liveSpread}}` <= `{{maxSpreadPrice}}`.
3. Jarak ke target >= `{{minRoomToTarget}}`.

### Rollover dan Berita

Spread 0.0 hanya berlaku sekitar 95% hari. Di 5% sisanya spread melebar, terutama saat:
- Rollover (sekitar 04:00 sampai 05:00 WIB).
- Rilis berita high-impact.

Blok entry baru jika `{{liveSpread}}` > 0 secara signifikan pada jam itu. Aturan praktis: spread live lebih dari 30% dari commissionPrice berarti tunggu.

## 4. Manajemen Risiko

- Risiko per trade <= `{{maxRiskPerTrade}}`. Masukkan komisi RT:

```
risikoTotal = jarak_SL_harga * contractSize * lot + komisiRT * lot + spread * contractSize * lot
```

Contoh: SL 3.00, lot 0.05 gold: 3.00 x 100 x 0.05 = $15.00. Komisi RT $0.55. Total $15.55.

- Jika risikoTotal pada `{{minLot}}` melebihi `{{maxRiskPerTrade}}`, SKIP.
- Margin Call 30%: jaga margin level di atas 300%.
- Komisi gold $11.00 per lot adalah yang tertinggi di keluarga akun. Target kecil tidak layak.

## 5. Taktik yang Cocok

1. Entry di sesi likuid (London, overlap) saat spread 0.0 stabil.
2. Target yang jelas di atas 3x allInCost. Di gold, itu minimal 0.33 dalam harga, praktisnya 1.00 ke atas.
3. Sweep and reclaim, breakout-retest, pullback ke struktur M15.
4. Hindari scalping frekuensi tinggi di gold: komisi $0.11 per 0.01 lot per trade menumpuk.
5. Forex dengan komisi mulai $0.05 per sisi lebih murah untuk scalping daripada gold. Pakai nilai live.
6. Ratchet General: BE+ di 1R dengan komisi RT sudah dalam offset.

## 6. Larangan Teknis

1. Jangan menghitung BE+ dengan komisi satu sisi. Selalu round trip.
2. Jangan entry saat rollover atau berita jika `{{liveSpread}}` > 0 signifikan.
3. Jangan entry jika All-In Cost Gate gagal.
4. Jangan entry jika `{{liveSpread}}` > `{{maxSpreadPrice}}`.
5. Jangan kirim pending atau limit di varian gold.
6. Jangan melebarkan SL setelah entry.
7. Jangan menyentuh posisi manual tanpa izin.
