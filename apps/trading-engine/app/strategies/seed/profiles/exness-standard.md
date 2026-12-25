# Profile: Exness Standard (`standard`)

Berlaku bersama General Strategy. Jika ada konflik, aturan yang lebih ketat menang.

## 1. Spesifikasi

| Item | Nilai |
|---|---|
| Suffix simbol | `m` atau tanpa suffix |
| Mata uang akun | USD |
| Ukuran kontrak | Penuh: 100 oz untuk gold, 1 BTC untuk BTCUSD |
| Lot minimum | 0.01 (gold, BTC). ETHUSD minLot 0.10 |
| Spread | Mulai 0.2 pips |
| Komisi | 0 |
| Eksekusi | Market execution |
| Margin Call / Stop Out | 60% / 0% |

Aturan penting: ETHUSD minLot 0.10, jadi tidak ada partial close di bawah 0.10. Lot 0.01 tidak bisa dibagi.

## 2. Biaya & Matematika

Komisi 0, jadi `{{roundTripCommission}}` = 0. Biaya = spread + swap.

```
risiko_USD = jarak_SL_harga * {{contractSize}} * lot
```

Contoh XAUUSD, lot 0.01 (1 oz):
- Pergerakan $1 = $1.00.
- SL 2.00 -> risiko $2.00. Masuk bucket sandbox.
- Spread 0.20 -> biaya masuk $0.20.
- BE+ offset = spread 0.20 + komisi 0 + swap 0.02 + minBuffer 0.10 = 0.32. BUY di 2400.00 -> BE+ di 2400.32.
- Target pertama minimal 3x biaya = 0.60 harga.

Contoh BTCUSD, lot 0.01 (0.01 BTC):
- Pergerakan $100 = $1.00.
- SL 200 -> risiko $2.00.

Contoh ETHUSD, lot 0.10 (minimum):
- Cek `{{contractSize}}` live untuk nilai per $1. Risiko = SL x contractSize x 0.10.

## 3. Eksekusi

- Market execution. Hitung risiko dari harga isi aktual.
- Kirim SL dan TP bersama order, verifikasi di server.
- Gold (XAUUSD, XAUUSDm): dilarang pending dan limit order. Market hanya setelah candle konfirmasi close.
- Crypto dan simbol lain: pending hanya jika `{{allowPendingOrders}}` = true.
- Deviation maksimum `{{maxChasePrice}}`.

### Split-Ticket untuk 0.01 Lot

0.01 lot tidak bisa di-partial close. Skema:

1. Buka 2 tiket 0.01 lot dengan SL sama.
2. Tiket A: TP di 1.5R sampai 2R. Tutup penuh saat kena.
3. Tiket B: tanpa TP tetap, ikut ratchet General (BE+ lalu struktur M5).
4. Risiko total = 2 x risiko per tiket. Hitung total terhadap bucket, bukan per tiket.

Jika risiko 2 tiket melebihi bucket, pakai 1 tiket dan ratchet saja.

## 4. Manajemen Risiko

Sandbox bucket per trade:

| Kondisi | Risiko total |
|---|---|
| Setup normal | $1.50 |
| Setup kuat, evidence >= 3 | $2.00 sampai $2.50 |
| Setup terbaik | $3.00 (batas atas) |

- Risiko tidak boleh melewati `{{maxRiskPerTrade}}` dari layer 3.
- Jika SL struktural pada 0.01 lot melebihi $3.00, SKIP. Contoh: SL 3.50 pada gold 0.01 lot = $3.50, SKIP.
- ETHUSD: karena minLot 0.10, risiko minimum bisa jauh lebih besar dari bucket. Hitung dulu. Jika melebihi, SKIP.
- Margin Call 60%: jaga margin level di atas 300% saat menambah layer.

## 5. Taktik yang Cocok

1. Sweep and reclaim London: masuk setelah close M5 kembali ke range Asia.
2. Breakout-retest di overlap, SL di belakang level plus 0.3x sampai 0.5x ATR M5.
3. Pullback ke struktur M15 pada tren yang sudah terkonfirmasi.
4. Split-ticket 2 x 0.01 lot untuk mengunci sebagian profit tanpa partial close.
5. Counter-trend hanya setelah struktur patah (CHoCH) di M5 dan retest, dengan evidence tertulis.

Spread 0.20 dengan komisi 0 membuat scalping target kecil (1.00 sampai 2.00 di gold) masuk akal, selama cost gate lolos.

## 6. Larangan Teknis

1. Jangan partial close di bawah `{{minLot}}`. ETHUSD tidak bisa dipecah di bawah 0.10.
2. Jangan membagi 0.01 lot. Pakai split-ticket.
3. Jangan kirim pending atau limit di varian gold.
4. Jangan entry jika `{{liveSpread}}` > `{{maxSpreadPrice}}`.
5. Jangan mengecilkan SL agar muat di bucket. SKIP.
6. Jangan melebarkan SL setelah entry.
7. Jangan menaikkan bucket setelah rugi.
8. Jangan menyentuh posisi manual tanpa izin.
