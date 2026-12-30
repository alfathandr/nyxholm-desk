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

/** ATR Wilder per candle. Selaras dengan compute_atr di backend. */
export function atrSeries(c: Candle[], n = 14): Series {
  const out: Series = c.map(() => null);
  if (n <= 0 || c.length < n + 1) return out;
  let sum = 0;
  let atr = 0;
  for (let i = 1; i < c.length; i++) {
    const b = c[i]!;
    const pc = c[i - 1]!.c;
    const tr = Math.max(b.h - b.l, Math.abs(b.h - pc), Math.abs(b.l - pc));
    if (i < n) {
      sum += tr;
    } else if (i === n) {
      atr = (sum + tr) / n;
      out[i] = atr;
    } else {
      atr = (atr * (n - 1) + tr) / n;
      out[i] = atr;
    }
  }
  return out;
}

/** ADX Wilder (0..100) per candle. Selaras dengan compute_adx di backend. */
export function adxSeries(c: Candle[], n = 14): Series {
  const out: Series = c.map(() => null);
  if (n <= 0 || c.length < 2 * n + 1) return out;
  const trs: number[] = [];
  const plusDm: number[] = [];
  const minusDm: number[] = [];
  for (let i = 1; i < c.length; i++) {
    const b = c[i]!;
    const p = c[i - 1]!;
    const up = b.h - p.h;
    const down = p.l - b.l;
    plusDm.push(up > down && up > 0 ? up : 0);
    minusDm.push(down > up && down > 0 ? down : 0);
    trs.push(Math.max(b.h - b.l, Math.abs(b.h - p.c), Math.abs(b.l - p.c)));
  }
  let trS = 0;
  let pdmS = 0;
  let mdmS = 0;
  let dxSum = 0;
  let dxCount = 0;
  let adx: number | null = null;
  for (let idx = 0; idx < trs.length; idx++) {
    if (idx < n) {
      trS += trs[idx]!;
      pdmS += plusDm[idx]!;
      mdmS += minusDm[idx]!;
      if (idx < n - 1) continue;
    } else {
      trS = trS - trS / n + trs[idx]!;
      pdmS = pdmS - pdmS / n + plusDm[idx]!;
      mdmS = mdmS - mdmS / n + minusDm[idx]!;
    }
    const pdi = trS > 0 ? (100 * pdmS) / trS : 0;
    const mdi = trS > 0 ? (100 * mdmS) / trS : 0;
    const total = pdi + mdi;
    const dx = total > 0 ? (100 * Math.abs(pdi - mdi)) / total : 0;
    dxCount++;
    if (dxCount < n) {
      dxSum += dx;
    } else if (dxCount === n) {
      adx = (dxSum + dx) / n;
      out[idx + 1] = adx;
    } else {
      adx = (adx! * (n - 1) + dx) / n;
      out[idx + 1] = adx;
    }
  }
  return out;
}

/** Volume relatif (RVOL) terhadap rata-rata n bar sebelumnya yang bervolume positif. */
export function rvolSeries(c: Candle[], n = 20): Series {
  return c.map((b, i) => {
    if (i < 1 || !(b.v && b.v > 0)) return null;
    const from = Math.max(0, i - n);
    let sum = 0;
    let count = 0;
    for (let k = from; k < i; k++) {
      const v = c[k]!.v;
      if (v && v > 0) {
        sum += v;
        count++;
      }
    }
    if (!count || sum <= 0) return null;
    return b.v / (sum / count);
  });
}
