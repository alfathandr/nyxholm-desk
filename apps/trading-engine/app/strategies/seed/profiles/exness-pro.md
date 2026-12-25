# Profile: Exness Pro (`pro`)

Berlaku bersama General Strategy. Jika ada konflik, aturan yang lebih ketat menang.

## 1. Spesifikasi

| Item | Nilai |
|---|---|
| Suffix simbol | Tanpa suffix |
| Mata uang akun | USD |
| Spread | Mulai 0.1 pips |
| Komisi | 0 |
| Margin Call / Stop Out | 30% / 0% |
| Eksekusi non-crypto | Instant execution dengan requote, saat open dan close |
| Eksekusi crypto | Market execution |

CRITICAL: Instant execution dengan requote berlaku untuk semua instrumen non-crypto: XAUUSD, forex, indeks, energi, saham. Crypto (BTCUSD, ETHUSD) memakai market execution.

## 2. Biaya & Matematika

Komisi 0, jadi `{{roundTripCommission}}` = 0. Biaya = spread + swap + slippage dari requote.

```
risiko_USD = jarak_SL_harga * {{contractSize}} * lot
```

Contoh XAUUSD, lot 0.02 (2 oz):
- Pergerakan $1 = $2.00.
- SL 3.00 -> risiko $6.00.
- Spread 0.10 -> biaya masuk $0.20.
- BE+ offset = spread 0.10 + komisi 0 + swap 0.02 + minBuffer 0.10 = 0.22. BUY di 2400.00 -> BE+ di 2400.22.

Contoh requote:
- Sinyal BUY di 2400.00, `{{maxChasePrice}}` = 0.60. Deviation yang dikirim = 0.3x sampai 0.5x = 0.18 sampai 0.30.
- Broker requote ke 2400.45. Selisih 0.45 > deviation 0.30. Jangan retry. Evaluasi ulang sinyal.

## 3. Eksekusi

Order masuk (open), non-crypto:
1. Set deviation terkontrol: 0.3x sampai 0.5x `{{maxChasePrice}}`.
2. Jika kena requote, jangan retry buta. Baca harga baru, hitung ulang room to target dan risiko, lalu putuskan.
3. Jika harga baru masih lolos cost gate dan jarak chase, boleh satu kali kirim ulang dengan JSON keputusan baru.
4. Jika tidak lolos, batalkan.

Order keluar (close darurat), non-crypto:
1. Kirim close dengan deviation awal sama.
2. Jika requote, retry 1 sampai 2 kali. Lebarkan deviation tiap retry, maksimum 2x `{{liveSpread}}`.
3. Setelah retry habis, ubah SL/TP di server sebagai cadangan (lihat di bawah).

Modifikasi SL/TP:
- Prioritaskan modifikasi server-side. Modifikasi SL/TP bebas requote. Pakai ini untuk BE+ dan ratchet.
- Jangan menutup manual untuk mengamankan profit jika modifikasi SL cukup.

Crypto: market execution, tanpa requote. Aturan deviation `{{maxChasePrice}}` tetap berlaku.

Gold: dilarang pending dan limit order. Market hanya setelah setup terkonfirmasi.

## 4. Manajemen Risiko

- Risiko per trade <= `{{maxRiskPerTrade}}`.
- Margin Call 30%: lebih longgar dari Standard, tapi jangan jadikan alasan menambah lot. Jaga margin level di atas 300%.
- Slippage akibat requote bisa menambah risiko. Sisakan 10% dari `{{maxRiskPerTrade}}` sebagai cadangan.
- Hitung risiko dari SL final yang terpasang di server, bukan dari harga sinyal.
- Jika SL struktural pada `{{minLot}}` melebihi risiko maksimum, SKIP.

## 5. Taktik yang Cocok

1. Spread 0.1 membuat scalping M1 sampai M5 layak, asal requote tidak merusak harga isi.
2. Masuk setelah candle konfirmasi close, bukan di tengah candle, agar harga stabil saat order dikirim.
3. Hindari entry 60 detik sebelum dan sesudah rilis berita. Requote paling sering di sana.
4. Sweep and reclaim di London dan overlap.
5. Ratchet sepenuhnya lewat modifikasi server-side. BE+ dikirim sebagai modify, bukan close dan buka ulang.
6. Crypto: eksekusi lebih bersih, cocok untuk entry saat volatilitas tinggi di mana gold sering requote.

## 6. Larangan Teknis

1. Jangan retry buta saat requote di open.
2. Jangan memakai deviation di atas 0.5x `{{maxChasePrice}}` untuk open.
3. Jangan memakai deviation di atas 2x `{{liveSpread}}` untuk close darurat.
4. Jangan retry close lebih dari 2 kali. Pindah ke modifikasi SL server-side.
5. Jangan menganggap market execution berlaku di non-crypto.
6. Jangan kirim pending atau limit di varian gold.
7. Jangan melebarkan SL setelah entry.
8. Jangan menyentuh posisi manual tanpa izin.
