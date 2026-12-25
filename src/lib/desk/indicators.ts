/** Indikator dihitung di klien dari candle. Bar yang datanya belum cukup bernilai null. */
import type { Candle } from "@/components/ui/types";

export type Series = (number | null)[];
const DAY = 86_400;

export function sma(c: Candle[], n: number): Series {
  let sum = 0;
  return c.map((b, i) => {
    sum += b.c - (i >= n ? c[i - n]!.c : 0);
    return i >= n - 1 ? sum / n : null;
  });
}

/** EMA dengan benih rata-rata `n` nilai pertama, sama dengan Nyxholm. */
function emaOf(v: Series, n: number): Series {
  const from = v.findIndex((x) => x !== null);
  const k = 2 / (n + 1);
  let e: number | null = null;
  let sum = 0;
  return v.map((x, i) => {
    if (x === null || from < 0) return null;
    const seen = i - from + 1;
    if (seen < n) return ((sum += x), null);
    e = e === null ? (sum + x) / n : x * k + e * (1 - k);
    return e;
  });
}
export const ema = (c: Candle[], n: number): Series =>
  emaOf(
    c.map((b) => b.c),
    n,
  );

export function bollinger(c: Candle[], n = 20, mult = 2): { upper: Series; mid: Series; lower: Series } {
  const mid = sma(c, n);
  const sd = mid.map((m, i) =>
    m === null ? null : Math.sqrt(c.slice(i - n + 1, i + 1).reduce((s, b) => s + (b.c - m) ** 2, 0) / n),
  );
  const edge = (d: number) => mid.map((m, i) => (m === null ? null : m + d * sd[i]!));
  return { mid, upper: edge(mult), lower: edge(-mult) };
}

/** VWAP yang mulai lagi setiap 07:00 WIB (00:00 UTC). Null bila candle tidak membawa volume. */
export function vwap(c: Candle[]): Series | null {
  if (!c.some((b) => b.v)) return null;
  let day = -1;
  let pv = 0;
  let vol = 0;
  return c.map((b) => {
    const d = Math.floor((b.t ?? 0) / DAY);
    if (d !== day) [day, pv, vol] = [d, 0, 0];
    pv += ((b.h + b.l + b.c) / 3) * (b.v ?? 0);
    vol += b.v ?? 0;
    return vol ? pv / vol : null;
  });
}

/** RSI Wilder. */
export function rsi(c: Candle[], n = 14): Series {
  let up = 0;
  let down = 0;
  return c.map((b, i) => {
    if (!i) return null;
    const d = b.c - c[i - 1]!.c;
    if (i <= n) {
      up += Math.max(d, 0) / n;
      down += Math.max(-d, 0) / n;
      if (i < n) return null;
    } else {
      up += (Math.max(d, 0) - up) / n;
      down += (Math.max(-d, 0) - down) / n;
    }
    return up + down === 0 ? 50 : (100 * up) / (up + down);
  });
}

export function macd(c: Candle[], fast = 12, slow = 26, sign = 9): { line: Series; signal: Series; hist: Series } {
  const [f, s] = [ema(c, fast), ema(c, slow)];
  const line = f.map((v, i) => (v === null || s[i] === null ? null : v - s[i]!));
  const signal = emaOf(line, sign);
  return { line, signal, hist: line.map((v, i) => (v === null || signal[i] === null ? null : v - signal[i]!)) };
}
