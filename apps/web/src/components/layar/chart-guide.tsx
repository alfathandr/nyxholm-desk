"use client";

import { BOTS, botOf } from "@/components/ui/bot-id";
import type { ReactNode } from "react";
import { Icon, IconButton } from "@/components/ui/base";
import { botVar, glyph, LEVEL } from "@/components/ui/chart-math";
import type { BotId, ChartGeometry, ChartLevel } from "@/components/ui/types";
import type { ChartPrefs, IndicatorId } from "@/lib/desk/chart-prefs";

/** Angka 1 sampai 5 adalah penilaian umum tentang pengaruh ke harga, bukan hitungan dari data pasar. */
type Rate = 1 | 2 | 3 | 4 | 5;
type Row = [mark: ReactNode, name: string, rate: Rate, of?: IndicatorId];

const letter = (k: string) => <i>{k}</i>;
const dot = (fill: string, opacity = 1) => <i style={{ background: fill, opacity }} />;
const line = (v: string, dash = "0", width = 1.6) => (
  <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden>
    <line x1="0" x2="16" y1="8" y2="8" stroke={`var(${v})`} strokeWidth={Math.max(1.4, width)} strokeDasharray={dash} />
  </svg>
);
const level = (k: ChartLevel["kind"]) => line(...LEVEL[k]);
const area = (fill: string) => (
  <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden>
    <rect y="3" width="16" height="10" rx="2" fill={fill} stroke="var(--line-strong)" />
  </svg>
);
const maker = (b: BotId): Row => [
  <svg key={b} width="16" height="16" viewBox="-8 -8 16 16" aria-hidden>
    <path d={glyph(b, 6)} fill={botVar(b)} />
  </svg>,
  botOf(b).name,
  1,
];

const HINT: Row = [
  <i key="hint">
    <Icon name="hint" size={12} />
  </i>,
  "Rekomendasi",
  4,
];

const SIGNS: [title: string, rows: Row[], of?: IndicatorId][] = [
  [
    "Pola candle",
    [
      [letter("S"), "Sweep", 5],
      [letter("E"), "Engulfing", 4],
      [letter("H"), "Hammer, Star", 3],
      [letter("T"), "Tweezer", 3],
    ],
    "pat",
  ],
  [
    "Hasil pola",
    [
      [dot("var(--chart-candle-up)"), "Terkonfirmasi Buy", 5],
      [dot("var(--chart-candle-down)"), "Terkonfirmasi Sell", 5],
      [letter("A+"), "Konfluensi A+ (≥85)", 5],
      [letter("A"), "Konfluensi A (70–84)", 4],
      [dot("var(--surface-3)"), "Menunggu", 2],
      [dot("var(--surface-3)", 0.4), "Gagal, selesai", 1],
    ],
    "pat",
  ],
  [
    "Penanda order",
    [
      ...(["ai_autopilot", "mm_hunter", "trend_runner", "custom", "manual"] as const).map(maker),
      [
        <svg key="x" width="16" height="16" viewBox="-8 -8 16 16" aria-hidden>
          <circle r="5" fill="none" stroke="var(--text-muted)" strokeWidth="2" />
        </svg>,
        "Order ditutup",
        1,
      ],
    ],
  ],
];
/** Dikelompokkan menurut yang biasanya terjadi saat harga sampai di sana. */
const LEVELS: typeof SIGNS = [
  [
    "Berbalik atau jebol",
    [
      [level("liquidity"), "PDH, PDL", 5, "liq"],
      [level("liquidity"), "EQH, EQL", 4, "liq"],
      [level("session"), "London, NY H/L", 4, "liq"],
      [level("session"), "Asia H/L", 3, "liq"],
      [<s key="s">EQ</s>, "Sudah disapu", 2, "liq"],
    ],
  ],
  [
    "Pantulan",
    [
      [level("vah"), "VAH, VAL", 4, "vp"],
      [level("pivot"), "R3, S3", 4, "pivot"],
      [level("pivot"), "R1, R2, S1, S2", 3, "pivot"],
      [area("var(--chart-zone)"), "FVG", 3, "fvg"],
      [area("var(--up-fill)"), "Whale Walls", 2, "wall"],
      [line("--chart-ema-mid", "3 3"), "Bollinger", 2, "bb"],
    ],
  ],
  [
    "Penarik harga",
    [
      [level("poc"), "POC", 5, "vp"],
      [line("--chart-vwap"), "VWAP", 4, "vwap"],
      [level("ppoc"), "pPOC", 3, "vp"],
      [level("pivot"), "P", 3, "pivot"],
      [area("var(--chart-candle-up)"), "VPVR", 3, "vpvr"],
    ],
  ],
  [
    "Arah tren",
    [
      [line("--chart-ema-mid"), "EMA 50 (MA50)", 4, "ema"],
      [line("--chart-ema-fast"), "EMA 20 (MA20)", 3, "ema"],
      [line("--text", "6 3"), "SMA 50", 3, "sma"],
      [line("--info"), "MACD", 2, "macd"],
      [line("--chart-ema-slow"), "RSI", 2, "rsi"],
    ],
  ],
];

/** Arti simbol dan garis di chart, di kanan atas area candle. Hanya memuat yang menyala. Bila ditutup, tersisa satu tombol. */
export function ChartGuide({
  g,
  open,
  on,
  hint,
  aside,
  ai = true,
  onOpen,
}: {
  g: ChartGeometry;
  open: boolean;
  on: ChartPrefs["on"];
  /** Rekomendasi Entry menyala. */
  hint: boolean;
  /** Tombolnya di kiri, karena kotak rekomendasi sedang tampil di kanan. */
  aside: boolean;
  /** Akun ini bisa berisi order dari AI Autopilot. */
  ai?: boolean;
  onOpen: (open: boolean) => void;
}) {
  const place = { top: g.top + 4, left: g.plot - 8 };
  if (!open)
    return (
      <div className="nx-guide-btn" style={aside ? { ...place, left: 48 } : place}>
        <IconButton variant="ghost" icon="info" label="Tampilkan legenda" onClick={() => onOpen(true)} />
      </div>
    );
  const part = (groups: typeof SIGNS) =>
    groups
      .filter(([, , of]) => !of || on[of])
      .map(([title, rows]) => [title, rows.filter(([, name, , of]) => (!of || on[of]) && (ai || name !== BOTS.ai_autopilot.name))] as const)
      .filter(([, rows]) => rows.length)
      .map(([title, rows]) => (
        <section key={title} className={rows.length > 5 ? "is-long" : undefined} aria-label={title}>
          <p>{title}</p>
          <ul>
            {rows.map(([mark, name, rate]) => (
              <li key={name}>
                {mark}
                <span>{name}</span>
                <b data-rate={rate} role="img" aria-label={`pengaruh ${rate} dari 5`}>
                  {rate}
                </b>
              </li>
            ))}
          </ul>
        </section>
      ));
  const levels = part(LEVELS);
  /* Di layar sempit legenda memakai seluruh lebar chart. */
  const wide = g.plot >= 480;
  return (
    <section
      className={wide ? "nx-guide" : "nx-guide is-narrow"}
      aria-label="Legenda chart"
      style={{
        top: g.top + 4,
        left: wide ? g.plot - 8 : g.width - 4,
        ...(wide ? { maxWidth: g.plot - 16 } : { width: g.width - 8 }),
        maxHeight: g.height - g.top - 8,
      }}
    >
      <header>
        <span>Pengaruh ke harga: 5 sangat kuat, 1 tidak ada</span>
        <IconButton variant="ghost" icon="close" label="Sembunyikan legenda" onClick={() => onOpen(false)} />
      </header>
      <div>{part(hint ? SIGNS.map((s) => (s[0] === "Penanda order" ? [s[0], [...s[1], HINT]] : s)) : SIGNS)}</div>
      {levels.length ? (
        <>
          <hr />
          <div>{levels}</div>
        </>
      ) : null}
    </section>
  );
}
