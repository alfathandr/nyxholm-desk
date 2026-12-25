/** Rekomendasi entry: sinyal terakhir dari strategi bot di server. Hanya untuk dilihat, tidak pernah mengirim order. */
import type { Candle, Symbol4 } from "@/components/ui/types";
import type { BacktestBody, BacktestResult } from "@/lib/api/types/bots";
import { clock } from "@/lib/format";
import { indexOfTime, timeOfIndex } from "./drawings";

export interface Signal {
  side: "buy" | "sell";
  entry: number;
  sl: number;
  /** Null bila strateginya berjalan tanpa TP. */
  tp: number | null;
  /** Waktu sinyal dalam detik. */
  at: number;
  state: "open" | "tp" | "sl" | "expired";
}

const HOUR = 3600;
/** Sinyal yang tidak menyentuh SL atau TP selama ini dianggap lewat. Sama dengan bawaan server. */
const HOLD = 4 * HOUR;
/** Rentang yang dihitung. Dua kali masa berlaku, jadi sinyal yang masih berjalan tidak pernah terpotong. */
const WINDOW = 2 * HOLD;
/** Strategi dihitung per candle M5. Jeda 10 detik setelah candle tutup, supaya candle berikutnya sudah ada di server. */
export const CHECK_EVERY = 300_000;
const SETTLE = 10_000;
/** Waktu pemeriksaan berikutnya (ms) setelah pemeriksaan terakhir. */
export const nextCheck = (last: number): number => (Math.floor((last - SETTLE) / CHECK_EVERY) + 1) * CHECK_EVERY + SETTLE;
export interface Basis {
  from: number;
  spread: number | null;
}
/** Selama sinyal masih berjalan, dasar hitungannya tetap, supaya entry, SL, dan TP tidak bergeser mengikuti spread. */
export const basisOf = (
  before: { basis: Basis; signal: Signal | null } | undefined,
  spread: number | null,
  now: number,
): Basis => (before?.signal?.state === "open" ? before.basis : { from: Math.floor(now / 300) * 300 - WINDOW, spread });

/**
 * Setelan strategi seluruhnya dari server. Yang ditimpa hanya ukuran lot, karena rekomendasi tidak membuka posisi dan
 * sinyalnya tidak boleh hilang gara-gara lot minimum melebihi risiko bot. Timpaan ini tidak disimpan di server.
 */
export const signalBody = (symbol: Symbol4, b: Basis): BacktestBody => ({
  instrument: symbol,
  fromTs: new Date(b.from * 1000).toISOString(),
  maxHoldMinutes: HOLD / 60,
  ...(b.spread ? { assumedSpread: b.spread } : {}),
  config: { instrumentOverrides: { [symbol]: { riskPerTradeUsd: 100, adaptiveLot: true } } },
});

export function signalOf(r: BacktestResult): Signal | null {
  const t = r.sample.at(-1);
  if (!t) return null;
  return {
    side: t.side,
    entry: t.entry,
    sl: t.stopLoss,
    tp: t.takeProfit,
    at: Date.parse(t.openedAt) / 1000,
    /* `timeout` sebelum batas waktunya berarti candle sudah habis, jadi sinyalnya masih berjalan. */
    state: t.outcome !== "timeout" ? t.outcome : t.heldMinutes >= HOLD / 60 ? "expired" : "open",
  };
}

/** Server memeriksa berkala. Di antaranya, SL dan TP yang tersentuh dibaca dari candle dan harga yang tampil. */
export function settle(s: Signal, candles: Candle[], quote: { bid: number; ask: number } | null): Signal {
  if (s.state !== "open") return s;
  const buy = s.side === "buy";
  /* Candle memakai Bid, sedangkan Sell ditutup di Ask. */
  const add = buy || !quote ? 0 : quote.ask - quote.bid;
  const seen = [
    ...candles.filter((c) => c.t! >= s.at).map((c) => ({ lo: c.l + add, hi: c.h + add })),
    ...(quote ? [{ lo: quote.bid + add, hi: quote.bid + add }] : []),
  ];
  for (const { lo, hi } of seen) {
    if (buy ? lo <= s.sl : hi >= s.sl) return { ...s, state: "sl" };
    if (s.tp !== null && (buy ? hi >= s.tp : lo <= s.tp)) return { ...s, state: "tp" };
  }
  return s;
}

export const HINT_NAME = "Rekomendasi Entry";
const ENDED = { tp: "kena TP", sl: "kena SL", expired: "lewat waktu" };
/** Keterangan saat tidak ada kotak yang tampil. */
export function signalNote(s: Signal | null | undefined, failed: boolean): string | null {
  if (s === undefined) return `${HINT_NAME}: ${failed ? "server belum bisa menghitung" : "memeriksa"}`;
  if (s?.state === "open") return null;
  const last = s ? ` · Terakhir ${s.side === "buy" ? "Buy" : "Sell"} ${clock(s.at * 1000)}, ${ENDED[s.state]}` : "";
  return `${HINT_NAME}: menunggu setup${last}`;
}

/** Tepi kanan kotak: satu candle setelah candle terakhir, dan tidak pernah lebih sempit dari delapan candle. */
export const signalEnd = (s: Signal, candles: Candle[], step: number): number =>
  timeOfIndex(candles, Math.max(candles.length, indexOfTime(candles, s.at, step) + 8), step);
