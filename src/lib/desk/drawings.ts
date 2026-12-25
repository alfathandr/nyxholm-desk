/** Gambar di chart. Titiknya waktu dan harga, jadi tetap di tempat yang sama di semua timeframe. */
import type { Candle, Symbol4 } from "@/components/ui/types";
import { indexAt } from "./orders";

export type DrawTool = "hline" | "trendline" | "rect" | "fib" | "ob-bull" | "ob-bear" | "measure";
export interface Point {
  t: number;
  p: number;
}
export interface Drawing {
  id: string;
  tool: Exclude<DrawTool, "measure">;
  a: Point;
  b: Point;
}
export const FIB = [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1];

/** Letak waktu di antara candle. Di luar data, jaraknya diteruskan dengan lebar satu candle. */
export function indexOfTime(c: Candle[], t: number, step: number): number {
  if (!c.length) return 0;
  const i = indexAt(c, t);
  if (i < 0) return (t - c[0]!.t!) / step;
  const next = c[i + 1];
  return next ? i + Math.min(0.999, (t - c[i]!.t!) / (next.t! - c[i]!.t!)) : i + (t - c[i]!.t!) / step;
}
export function timeOfIndex(c: Candle[], i: number, step: number): number {
  if (!c.length) return 0;
  const n = Math.round(i);
  if (n < 0) return c[0]!.t! + n * step;
  if (n >= c.length) return c[c.length - 1]!.t! + (n - c.length + 1) * step;
  return c[n]!.t!;
}
/** Harga OHLC terdekat dari titik, bila jaraknya di dalam `reach`. */
export function snap(c: Candle | undefined, p: number, reach: number): number {
  if (!c) return p;
  const best = [c.o, c.h, c.l, c.c].sort((a, b) => Math.abs(a - p) - Math.abs(b - p))[0]!;
  return Math.abs(best - p) <= reach ? best : p;
}

const key = (s: Symbol4) => `nyxtrade.gambar.${s}`;
const LIMIT = 100;
const valid = (d: unknown): d is Drawing => {
  const x = d as Drawing | null;
  return !!x && typeof x.id === "string" && [x.a?.t, x.a?.p, x.b?.t, x.b?.p].every(Number.isFinite);
};
export function loadDrawings(s: Symbol4): Drawing[] {
  try {
    const v: unknown = JSON.parse(localStorage.getItem(key(s)) ?? "[]");
    return Array.isArray(v) ? v.filter(valid) : [];
  } catch {
    return [];
  }
}
export function saveDrawings(s: Symbol4, list: Drawing[]): void {
  try {
    if (list.length) localStorage.setItem(key(s), JSON.stringify(list.slice(-LIMIT)));
    else localStorage.removeItem(key(s));
  } catch {
    /* Penyimpanan penuh atau dimatikan: gambar tetap ada sampai halaman ditutup. */
  }
}
