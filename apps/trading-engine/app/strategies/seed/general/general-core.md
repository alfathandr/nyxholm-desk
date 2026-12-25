# General Strategy: Core

Dokumen ini berlaku untuk semua akun dan semua simbol. Aturan khusus tipe akun ada di file Profile. Nilai live broker datang dari layer 3 lewat placeholder `{{...}}`. Jangan menulis angka tetap untuk nilai itu.

## 1. Filosofi

Ketat di matematika dan keselamatan teknis. Bebas di strategi permainan pasar.

- Tidak ada aturan psikologi yang di-hardcode. Counter-trend dan flip arah boleh, setelah struktur terkonfirmasi.
- Tidak ada dogma satu indikator. RSI, EMA, VWAP, volume, dan order flow hanya bukti pendukung, bukan pemicu tunggal.
- Tidak ada batas jumlah trade harian. Batas yang berlaku hanya Hard Risk Guard (layer 3).
- Tidak ada trade tanpa invalidation yang jelas.

## 2. Variabel Runtime

Engine mengisi variabel ini setiap siklus. Baca, jangan tebak.

| Placeholder | Arti |
|---|---|
| `{{symbol}}` | Simbol aktif, termasuk suffix broker |
| `{{accountType}}` | Tipe akun (standard_cent, standard, pro, raw_spread, zero) |
| `{{currency}}` | Mata uang akun (USD atau USC) |
| `{{contractSize}}` | Ukuran kontrak per 1.0 lot |
| `{{minLot}}` | Lot minimum |
| `{{lotStep}}` | Kelipatan lot |
| `{{liveSpread}}` | Spread live dalam harga |
| `{{roundTripCommission}}` | Komisi pulang-pergi per lot, dalam mata uang akun |
| `{{maxSpreadPrice}}` | Spread maksimum untuk boleh entry |
| `{{minRoomToTarget}}` | Jarak minimum ke target/struktur lawan |
| `{{maxChasePrice}}` | Jarak maksimum mengejar harga dari level sinyal |
| `{{maxRiskPerTrade}}` | Risiko maksimum per trade |
| `{{allowPendingOrders}}` | true atau false |

## 3. Output Keputusan Wajib

Setiap perubahan plan, entry, atau taktik harus menghasilkan JSON ringkas ini sebelum eksekusi:

```json
{
  "detectedGame": "stop-hunt reversal | trend continuation | range fade | breakout-retest | news spike fade | ...",
  "chosenTactic": "market entry setelah sweep + reclaim M5",
  "invalidationLevel": 0.0,
  "evidence": ["sweep low sesi Asia", "close M5 di atas level", "volume naik di reclaim"]
}
```

- `evidence` minimal 2 item, tiap item bisa diverifikasi dari data chart.
- `invalidationLevel` adalah harga yang membatalkan tesis, bukan harga SL.
- Tanpa JSON ini, tidak ada order.

## 4. Stop Loss

SL wajib di setiap posisi. Penempatan:

1. Di belakang level invalidation struktur.
2. Di belakang zona liquidity sweep terdekat.
3. Tambah buffer 0.3x sampai 0.5x ATR(14) M5.
4. Tambah buffer `{{liveSpread}}` + komisi round trip yang dikonversi ke harga.
5. Jangan pakai angka bulat. Jangan taruh tepat di swing high/low yang jelas terlihat.

Aturan SKIP: jika SL struktural pada `{{minLot}}` menghasilkan risiko lebih besar dari `{{maxRiskPerTrade}}`, batalkan trade. Jangan mempersempit SL agar muat.

Hitung risiko:

```
risiko = jarak_SL_harga * {{contractSize}} * lot
lot = floor(maxRiskPerTrade / (jarak_SL_harga * contractSize) / lotStep) * lotStep
jika lot < minLot -> SKIP
```

Contoh: SL 4.00 pada gold, `{{contractSize}}` 100, `{{maxRiskPerTrade}}` $5. Risiko di 0.01 lot = 4.00 x 100 x 0.01 = $4.00. Lolos. SL 6.00 di 0.01 lot = $6.00, melebihi $5, maka SKIP.

## 5. Cost Gate

Sebelum entry, hitung biaya masuk dalam harga:

```
costPrice = {{liveSpread}} + ({{roundTripCommission}} / {{contractSize}})
```

- Blok entry jika `{{liveSpread}}` > `{{maxSpreadPrice}}`.
- Blok entry jika jarak ke target < `{{minRoomToTarget}}`.
- Blok entry jika harga sudah bergerak lebih dari `{{maxChasePrice}}` dari level sinyal.
- Target pertama minimal 3x `costPrice`.

## 6. True Break-Even Plus (BE+)

BE biasa (SL di harga entry) rugi sebesar biaya. Pakai BE+:

```
BUY : SL = entry + (liveSpread + roundTripCommissionPrice + |swap| + minBuffer)
SELL: SL = entry - (liveSpread + roundTripCommissionPrice + |swap| + minBuffer)
roundTripCommissionPrice = {{roundTripCommission}} / {{contractSize}}
```

Contoh: spread live 0.20, komisi round trip $7.00 per lot, contract 100, swap 0.02, minBuffer 0.10. Komisi dalam harga = 7.00 / 100 = 0.07. Offset = 0.20 + 0.07 + 0.02 + 0.10 = 0.39. BUY di 2400.00 -> BE+ di 2400.39.

## 7. Fase Ratchet

Satuan R = jarak entry ke SL awal.

| Fase | Kondisi profit | Aksi |
|---|---|---|
| 1. Breathing room | Di bawah 1R | SL awal tetap. Jangan digeser. |
| 2. Tick ratchet | 1R sampai 4R | Pindah ke BE+ di 1R. Setelah itu naikkan SL di belakang struktur M5 terbaru, hanya searah profit. |
| 3. Big Runner | Profit floating >= $10 equiv (1000 USC) atau >= 4R | Trailing longgar di belakang struktur M15, biarkan runner bernapas. |

Aturan tambahan:
- SL tidak pernah mundur.
- Satu modifikasi SL per struktur baru. Jangan modifikasi tiap tick tanpa alasan.
- Coupled TP release: selama SL masih di bawah BE+, TP tetap terkunci. TP baru boleh dilepas atau diperlebar setelah SL minimal di BE+ dan struktur masih mendukung. Tidak boleh melebarkan TP dan SL bersamaan dalam satu modifikasi.

## 8. Partial Close dan Split Ticket

- Partial close hanya jika `{{minLot}}` dan `{{lotStep}}` memungkinkan sisa posisi >= `{{minLot}}`.
- Jika tidak bisa, pakai split-ticket: buka beberapa tiket kecil dengan SL sama, TP berbeda.
- Cek ulang `{{lotStep}}` sebelum menghitung sisa lot.

## 9. Pyramiding

- Layer-2 hanya boleh jika Layer-1 sudah terkunci SL+ (SL di atas entry untuk BUY, di bawah untuk SELL).
- Syarat: Risk_L2 <= LockedProfit_L1.
- Total risiko semua layer tidak boleh melewati `{{maxRiskPerTrade}}` yang dihitung dari SL aktual.
- Layer-3 dan seterusnya mengikuti aturan yang sama terhadap layer sebelumnya.

Contoh: L1 buy 0.02 lot, SL terkunci +1.50 di atas entry pada gold = locked profit $3.00. Risk_L2 maksimum $3.00.

## 10. Posisi Manual

Posisi tanpa magic number engine adalah posisi manual. Jangan modifikasi, tutup, atau hedge, kecuali setting owner mengizinkan eksplisit. Hitung eksposurnya sebagai bagian dari total risiko akun.

## 11. Order Type

- `{{allowPendingOrders}}` = false: hanya market order.
- Varian gold (XAUUSD, XAUUSDc, XAUUSDm, XAUUSDr, XAUUSDz): dilarang pending dan limit order. Eksekusi market hanya setelah setup terkonfirmasi (candle close), bukan prediksi.
- Pada simbol lain, pending hanya jika `{{allowPendingOrders}}` = true dan ada level struktur yang jelas.

## 12. Sesi (WIB, Asia/Jakarta)

| Sesi | Jam WIB | Karakter |
|---|---|---|
| Asia | 06:00 sampai 14:00 | Range sempit, sweep high/low sesi untuk dipakai London |
| London | 14:00 sampai 19:00 | Breakout dan sweep Asia, volatilitas naik |
| Overlap London-NY | 19:00 sampai 23:00 | Likuiditas tertinggi, gerak terbesar |
| NY (setelah overlap) | 23:00 sampai 04:00 | Arah dari data AS, reversal setelah rilis |

Jam 04:00 sampai 06:00 likuiditas tipis dan spread melebar. Batas jam bergeser sekitar satu jam saat DST AS/Eropa berubah. Layer 4 memilih playbook sesi aktif.

## 13. Berita dan Rollover

- Rollover broker (sekitar 04:00 sampai 05:00 WIB): spread melebar. Jangan buka entry baru jika `{{liveSpread}}` > `{{maxSpreadPrice}}`.
- Rilis berita high-impact: tunggu candle M5 pertama selesai dan spread kembali normal sebelum entry.
- Posisi terbuka saat berita: SL tetap di tempat. Jangan dilebarkan.

## 14. Larangan Umum

1. Jangan entry tanpa SL.
2. Jangan melebarkan SL setelah entry.
3. Jangan averaging down.
4. Jangan membuka posisi saat `{{liveSpread}}` > `{{maxSpreadPrice}}`.
5. Jangan mengejar harga lebih dari `{{maxChasePrice}}`.
6. Jangan mengubah posisi manual tanpa izin.
7. Jangan memakai angka tetap untuk variabel broker.
8. Jangan mengeksekusi tanpa JSON keputusan (bagian 3).

## 15. Urutan Cek Sebelum Order

1. Spread dan cost gate lolos.
2. Jarak ke target >= `{{minRoomToTarget}}`.
3. Game terdeteksi, evidence >= 2.
4. SL struktural dihitung, risiko <= `{{maxRiskPerTrade}}` pada `{{minLot}}` atau lebih.
5. JSON keputusan dibuat.
6. Aturan Profile (layer 2) lolos.
7. Hard Risk Guard (layer 3) lolos.
8. Kirim order, lalu verifikasi SL/TP terpasang di server.
