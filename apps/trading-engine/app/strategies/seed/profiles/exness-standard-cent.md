# Profile: Exness Standard Cent (`standard_cent`)

Berlaku bersama General Strategy. Jika ada konflik, aturan yang lebih ketat menang.

## 1. Spesifikasi

| Item | Nilai |
|---|---|
| Suffix simbol | `c` (XAUUSDc, BTCUSDc, ETHUSDc) |
| Platform | Crypto dan gold cent hanya di MT5 |
| Mata uang akun | USC (100 USC = 1 USD) |
| Ukuran kontrak | 1/100 dari Standard |
| 1.0 cent lot XAUUSDc | 1 oz |
| 1.0 cent lot BTCUSDc | 0.01 BTC |
| Spread | Mulai 0.3 pips |
| Komisi | 0 |
| Eksekusi | Market execution |
| Margin Call / Stop Out | 60% / 0% |

Verifikasi `{{contractSize}}`, `{{minLot}}`, dan `{{lotStep}}` dari layer 3 sebelum menghitung lot.

## 2. Biaya & Matematika

Semua nilai dalam USC kecuali disebut lain. Komisi 0, jadi `{{roundTripCommission}}` = 0 dan biaya hanya spread dan swap.

Rumus risiko:

```
risiko_USC = jarak_SL_harga * {{contractSize}} * lot * 100   (untuk harga dalam USD)
```

Contoh XAUUSDc (1.0 lot = 1 oz):
- Lot 0.10 = 0.10 oz. Pergerakan $1 = $0.10 = 10 USC.
- SL 5.00 -> risiko 50 USC.
- Spread 0.30 -> biaya masuk 0.30 x 0.10 oz x 100 = 3 USC.
- BE+ offset = spread 0.30 + komisi 0 + swap 0.02 + minBuffer 0.10 = 0.42. BUY di 2400.00 -> BE+ di 2400.42.

Contoh BTCUSDc (1.0 lot = 0.01 BTC):
- Lot 0.10 = 0.001 BTC. Pergerakan $100 = $0.10 = 10 USC.
- SL 400 -> risiko 40 USC.

Contoh ETHUSDc: cek `{{contractSize}}` live. Hitung dengan rumus yang sama, jangan asumsi.

## 3. Eksekusi

- Market execution. Harga isi bisa berbeda dari harga klik, jadi hitung risiko dari harga isi aktual.
- Kirim SL dan TP bersama order, lalu verifikasi terpasang di server.
- Gold cent (XAUUSDc): dilarang pending dan limit order. Market hanya setelah candle konfirmasi close.
- Crypto cent: pending hanya jika `{{allowPendingOrders}}` = true.
- Deviation order: maksimum `{{maxChasePrice}}`.
- Pakai simbol dengan suffix `c` persis seperti di broker.

## 4. Manajemen Risiko

Bucket risiko tetap per trade dalam USC:

| Kondisi | Risiko per trade |
|---|---|
| Setup normal | 50 USC |
| Setup kuat, evidence >= 3 | 100 USC |
| Setup terbaik, konfirmasi multi-timeframe | 150 USC (batas atas) |

- Risiko tidak boleh melewati `{{maxRiskPerTrade}}` dari layer 3, apa pun bucket di atas.
- Lot 0.04 sampai 0.10: ukuran ini cukup besar untuk partial TP sungguhan (0.04 lot bisa dibagi 0.02 + 0.02 jika `{{lotStep}}` mengizinkan).
- Lot di bawah 0.04: pakai satu tiket, atau split ticket jika `{{minLot}}` memungkinkan.
- Jika SL struktural pada `{{minLot}}` melebihi bucket, SKIP. Jangan mengecilkan SL.
- Margin Call 60%: jaga margin level di atas 300% saat membuka layer baru.

## 5. Taktik yang Cocok

1. Sweep and reclaim di sesi London: tunggu sweep high/low Asia, masuk setelah close M5 kembali ke dalam range.
2. Breakout-retest di overlap: masuk di retest level yang tembus, SL di belakang level plus buffer ATR.
3. Trend continuation pullback: masuk di pullback ke struktur M15 saat tren M30 searah.
4. Partial TP di 1R (separuh lot), sisa dengan ratchet General (BE+ lalu struktur M5).
5. Crypto di akhir pekan: kurangi bucket ke 50 USC karena likuiditas tipis.

Cent cocok untuk menguji taktik baru dengan uang kecil. Perlakukan hasilnya sebagai data, bukan bukti edge sebelum 30 trade.

## 6. Larangan Teknis

1. Jangan memakai lot di bawah `{{minLot}}` atau bukan kelipatan `{{lotStep}}`.
2. Jangan menghitung risiko dalam USD saat akun dalam USC. Selalu konversi 100 USC = 1 USD.
3. Jangan mengirim pending atau limit order di XAUUSDc.
4. Jangan mencoba trade crypto atau gold cent di MT4. Hanya MT5.
5. Jangan entry jika `{{liveSpread}}` > `{{maxSpreadPrice}}`.
6. Jangan melebarkan SL setelah entry.
7. Jangan menaikkan bucket setelah rugi beruntun.
8. Jangan menyentuh posisi manual tanpa izin.
