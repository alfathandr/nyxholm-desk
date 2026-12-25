# Strategy Seed Documents

Folder ini berisi dokumen strategi awal (seed) untuk trading engine. Engine memuat file ini ke store strategi saat instalasi pertama, dengan `source = "seed"`.

## Struktur Layer Prompt

Prompt runtime disusun dari 4 layer, urutan tetap:

```
runtime prompt =
  [1. General Strategy]
+ [2. Active Account Profile Strategy]
+ [3. Live Broker Spec & Hard Risk Guard Variables]
+ [4. Active 24h Session Playbook]
```

| Layer | Isi | Sumber | Siapa yang mengubah |
|---|---|---|---|
| 1. General Strategy | Filosofi, format JSON keputusan, aturan SL, BE+, ratchet, pyramiding | `general/general-core.md` | Owner lewat UI editor |
| 2. Active Account Profile Strategy | Spek, biaya, eksekusi, risiko khusus tipe akun | `profiles/exness-*.md` | Owner lewat UI editor |
| 3. Live Broker Spec & Hard Risk Guard Variables | Nilai live: spread, komisi, lot, batas risiko | Engine, dari broker dan risk guard | Engine saja, read-only |
| 4. Active 24h Session Playbook | Playbook sesi Asia, London, overlap, NY (WIB) | Engine, dipilih dari jam Asia/Jakarta | Engine saja |

Layer 3 mengisi placeholder `{{symbol}}`, `{{accountType}}`, `{{currency}}`, `{{contractSize}}`, `{{minLot}}`, `{{lotStep}}`, `{{liveSpread}}`, `{{roundTripCommission}}`, `{{maxSpreadPrice}}`, `{{minRoomToTarget}}`, `{{maxChasePrice}}`, `{{maxRiskPerTrade}}`, `{{allowPendingOrders}}`. Dokumen strategi tidak boleh menulis angka tetap untuk nilai-nilai ini.

## Aturan Pemisahan General dan Profile

1. File General dan file Profile tidak pernah saling menimpa. Keduanya disimpan sebagai record terpisah (`scope = "general"` atau `scope = "profile"`).
2. Menyimpan versi baru General tidak mengubah satu pun record Profile, begitu pula sebaliknya.
3. Record profile wajib punya `profileKey`. Record general wajib `profileKey = null`.
4. Jika General dan Profile bertentangan, aturan yang lebih ketat menang. Contoh: General mengizinkan pending order, Profile gold melarang, maka pending order dilarang.
5. Hard Risk Guard (layer 3) selalu menang atas semua teks strategi.

## Profile yang Tersedia

| profileKey | File | Akun Exness |
|---|---|---|
| `standard_cent` | `profiles/exness-standard-cent.md` | Standard Cent (USC, MT5 untuk gold dan crypto) |
| `standard` | `profiles/exness-standard.md` | Standard (USD, tanpa komisi) |
| `pro` | `profiles/exness-pro.md` | Pro (instant execution, requote) |
| `raw_spread` | `profiles/exness-raw-spread.md` | Raw Spread (spread 0.0, komisi per sisi) |
| `zero` | `profiles/exness-zero.md` | Zero (spread 0.0 di 30 instrumen utama) |

## File Pendukung

- `strategy-profiles.schema.json`: JSON Schema (draft 2020-12) untuk satu record dokumen strategi.
- `commission_fallback.json`: tabel komisi per profile dan simbol (USD per 1.0 lot). Engine memakainya hanya jika komisi live dari broker tidak tersedia.

## Import Versi Milik Owner

Owner bisa memakai versi sendiri tanpa mengedit file seed:

1. Siapkan file Markdown di VPS: `/opt/data/profiles/investment-desk/workspace/strategies/`.
2. Buka UI editor strategi, pilih dokumen (General atau satu Profile), lalu import isi file itu.
3. Simpan. Engine membuat record baru dengan `source = "user"`, menaikkan `version`, dan mengisi `updatedBy` dan `updatedAt`.
4. Record seed tetap ada sebagai riwayat. Owner bisa kembali ke seed kapan saja.

Usulan perubahan dari agen MCP masuk dengan `source = "mcp_proposal"` dan tidak aktif sampai owner menyetujui.

## Konvensi Penulisan

- Bahasa Indonesia, istilah teknis tetap Inggris.
- Semua jam memakai WIB (Asia/Jakarta, UTC+7).
- Nilai broker dan risiko ditulis sebagai placeholder, bukan angka tetap. Angka di bagian "contoh hitung" hanya ilustrasi.
