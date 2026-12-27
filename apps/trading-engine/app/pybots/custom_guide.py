"""What a user copies to an AI so that it writes a definition the checker accepts.

The lists come from the tables of ``app.pybots.rules``, so the text cannot drift from the checker.
"""

from __future__ import annotations

import json
from typing import Any

from app.instruments import SUPPORTED_INSTRUMENTS
from app.pybots import rules
from app.pybots.market import TIMEFRAMES

EXAMPLES: list[dict[str, Any]] = [
    {
        "versi": 1,
        "nama": "EMA Pullback",
        "keterangan": "Ikut tren M15, masuk saat RSI M5 pulih dari koreksi.",
        "instrumen": ["XAUUSD"],
        "timeframe": "M5",
        "buy": [
            {"kiri": "ema(20)@M15", "op": ">", "kanan": "ema(50)@M15"},
            {"kiri": "rsi(14)", "op": "memotong_naik", "kanan": 40},
        ],
        "sell": [
            {"kiri": "ema(20)@M15", "op": "<", "kanan": "ema(50)@M15"},
            {"kiri": "rsi(14)", "op": "memotong_turun", "kanan": 60},
        ],
        "stopLoss": {"atr": 1.5},
        "takeProfit": {"rr": 2},
        "jaga": {"breakEvenDiR": 1},
        "jam": {"mulai": "14:00", "selesai": "23:00", "hari": "Mon-Fri"},
    },
    {
        "versi": 1,
        "nama": "Sweep dan FVG",
        "keterangan": "Low tersapu, candle engulfing, lalu harga kembali ke celah FVG.",
        "instrumen": ["XAUUSD", "BTCUSD"],
        "timeframe": "M5",
        "syarat": [{"kiri": "adx(14)@H1", "op": "<", "kanan": 35}],
        "buy": [
            {"pernah": {"sweep": "low", "lihat": 30}, "dalam": 12},
            {"pernah": {"pola": "engulfing_naik"}, "dalam": 8},
            {"fvg": "naik", "dalam": 8},
        ],
        "sell": [
            {"pernah": {"sweep": "high", "lihat": 30}, "dalam": 12},
            {"pernah": {"pola": "engulfing_turun"}, "dalam": 8},
            {"fvg": "turun", "dalam": 8},
        ],
        "stopLoss": {"swing": 20, "bufferAtr": 0.3},
        "jaga": {"partialDiR": 1.5, "partialPersen": 50, "trailingAtr": 1.2, "trailingMulaiR": 1.5},
        "keluar": {
            "buy": [{"kiri": "close", "op": "<", "kanan": "ema(50)"}],
            "sell": [{"kiri": "close", "op": ">", "kanan": "ema(50)"}],
        },
    },
]


def guide() -> str:
    """Everything an AI needs to write a definition. Lists come from the tables the checker uses."""
    lines = []
    for name, (count, text) in rules.SERIES.items():
        call = {0: name, 1: f"{name}(n)", 2: f"{name}(n, lebar)", 3: f"{name}(12, 26, 9)"}[count]
        what = text.format("n", "lebar", "n")
        lines.append(f"- `{call}`: {what}")
    patterns = "\n".join(f"- `{k}`: {v}" for k, v in rules.PATTERNS.items())
    ops = "\n".join(f"- `{k}`: {v}" for k, v in rules.OPS.items())
    examples = "\n\n".join(
        f"```json\n{json.dumps(e, ensure_ascii=False, indent=2)}\n```" for e in EXAMPLES
    )
    return f"""\
# Panduan membuat bot trading Nyxholm Desk (format JSON versi {rules.FORMAT_VERSION})

Anda membantu pengguna membuat bot trading. Tanyakan dulu strategi yang diinginkan bila belum jelas: instrumen, timeframe, syarat Buy, syarat Sell, Stop Loss, dan Take Profit. Setelah itu jawab dengan satu blok JSON sesuai format di bawah. Jangan menambah bagian yang tidak ada di panduan ini, jangan memakai komentar di dalam JSON, dan jangan memberi kode Python, Pine Script, atau MQL.

## Aturan dasar
- Isi JSON adalah aturan, bukan kode. Aplikasi yang membaca harga dan mengirim order.
- Semua syarat dinilai dari candle yang sudah selesai. Entry dikirim di harga pasar tepat setelah candle selesai.
- Lot, risiko per trade, dan batas rugi harian tidak ditulis di JSON. Pengguna mengaturnya di aplikasi.
- Stop Loss wajib ada. Take Profit wajib ada, kecuali `jaga.trailingAtr` dipakai.
- Satu bot membuka paling banyak satu entry per candle. Martingale, averaging, dan data dari luar chart tidak tersedia.
- Bila syarat Buy dan Sell terpenuhi bersamaan, bot tidak entry.

## Bagian JSON
| Bagian | Wajib | Isi |
|---|---|---|
| `versi` | ya | `{rules.FORMAT_VERSION}` |
| `nama` | ya | 2 sampai 40 huruf |
| `keterangan` | tidak | Penjelasan singkat, maksimal 300 huruf |
| `instrumen` | ya | Daftar dari {', '.join(f'`{i}`' for i in SUPPORTED_INSTRUMENTS)} |
| `timeframe` | ya | Timeframe utama: {', '.join(f'`{t}`' for t in TIMEFRAMES)} |
| `syarat` | tidak | Syarat yang berlaku untuk Buy dan Sell |
| `buy`, `sell` | minimal satu | Daftar syarat. Semuanya harus terpenuhi |
| `stopLoss` | ya | Lihat bagian Stop Loss dan Take Profit |
| `takeProfit` | ya, kecuali memakai trailing | Lihat bagian Stop Loss dan Take Profit |
| `jaga` | tidak | Break even, trailing, partial, batas waktu |
| `keluar` | tidak | `{{"buy": [syarat], "sell": [syarat]}}` untuk menutup posisi lebih awal |
| `jam` | tidak | `{{"mulai": "14:00", "selesai": "23:00", "hari": "Mon-Fri"}}` atau daftarnya, waktu WIB |
| `maksSpread` | tidak | Spread paling besar saat entry, dalam satuan harga |

## Nilai yang bisa dipakai
{chr(10).join(lines)}

`n` adalah jumlah candle, 1 sampai {rules.MAX_PERIOD}. Untuk `high_harian`, `low_harian`, dan `close_harian`, n adalah 1 (kemarin) sampai 5, dan harinya dihitung menurut UTC. `tertinggi` dan `terendah` tidak menghitung candle yang sedang dinilai, jadi cocok untuk breakout.

Rumus:
- Timeframe lain: `ema(50)@H1`
- Candle sebelumnya: `close[1]` adalah satu candle sebelum candle terakhir, `ema(20)[3]` tiga candle sebelumnya. Maksimal {rules.MAX_OFFSET}.
- Hitungan: `+ - * /`, kurung, `abs(x)`, `min(a, b)`, `max(a, b)`. Contoh `"ema(20) + 0.5 * atr(14)"`.
- Angka bisa ditulis langsung: `40`.

## Syarat
Perbandingan: `{{"kiri": "rsi(14)", "op": "<", "kanan": 30}}`. Pilihan `op`:
{ops}

Gabungan:
- `{{"semua": [syarat, syarat]}}`: semuanya harus terpenuhi
- `{{"salah_satu": [syarat, syarat]}}`: cukup satu
- `{{"bukan": syarat}}`: tidak boleh terpenuhi

Waktu (di timeframe utama, `dalam` 1 sampai {rules.MAX_LOOKBACK} candle):
- `{{"pernah": syarat, "dalam": 10}}`: pernah terpenuhi dalam 10 candle terakhir
- `{{"urutan": [langkah1, langkah2, langkah3], "dalam": 15}}`: terjadi berurutan di candle yang berbeda, langkah terakhir di candle terbaru
- `pernah`, `urutan`, dan `fvg` tidak bisa berada di dalam `pernah` atau `urutan`

Bentuk harga (di timeframe utama):
- `{{"pola": "engulfing_naik"}}`. Pilihannya:
{patterns}
- `{{"fvg": "naik", "dalam": 20}}`: harga kembali ke celah FVG yang belum tertutup. Pilihannya `naik` atau `turun`
- `{{"sweep": "low", "lihat": 24}}`: swing low ditembus lalu candle menutup kembali di atasnya. Pilihannya `low` atau `high`

## Stop Loss dan Take Profit
- `{{"atr": 1.5}}` atau `{{"atr": 1.5, "periode": 14}}`: kelipatan ATR dari entry
- `{{"harga": 5}}`: jarak tetap dalam satuan harga
- `{{"buy": "ema(50) - atr(14)", "sell": "ema(50) + atr(14)"}}`: level harga dari rumus
- Khusus Stop Loss: `{{"swing": 20, "bufferAtr": 0.2}}`: di luar swing terakhir
- Khusus Take Profit: `{{"rr": 2}}`: dua kali jarak Stop Loss

Stop Loss yang lebih dekat dari 1.5 kali spread otomatis dilebarkan. Setup dilewati bila Take Profit terlalu dekat dibanding spread.

## Jaga
| Kunci | Arti |
|---|---|
| `breakEvenDiR` | Stop Loss pindah ke harga entry saat untung sekian R |
| `trailingAtr` | Stop Loss mengikuti harga sejauh sekian kali ATR M15 |
| `trailingMulaiR` | Trailing mulai saat untung sekian R, bawaan 1 |
| `partialDiR` | Tutup sebagian saat untung sekian R |
| `partialPersen` | Persen lot yang ditutup, bawaan 50 |
| `maksCandle` | Tutup posisi setelah sekian candle |

R adalah jarak Stop Loss awal. Untung 1R berarti untung sebesar risiko awal.

## Contoh lengkap
{examples}

## Bila aplikasi menolak
Pengguna akan menyalin pesan kesalahannya kepada Anda. Perbaiki bagian yang disebut, lalu kirim ulang JSON lengkap.
"""


def error_text(items: list[dict[str, str]]) -> str:
    """The problems as one message the user can paste back to the AI."""
    rows = "\n".join(f"- {i['path'] or 'JSON'}: {i['message']}" for i in items)
    return f"JSON bot ini ditolak aplikasi. Perbaiki bagian berikut lalu kirim ulang JSON lengkap:\n{rows}"
