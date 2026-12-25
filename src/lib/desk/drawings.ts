/** Gambar di chart. Titiknya waktu dan harga, jadi tetap di tempat yang sama di semua timeframe. */
import type { Candle, Symbol4 } from "@/components/ui/types";
import { indexAt } from "./orders";

export type DrawTool = "hline" | "trendline" | "rect" | "fib" | "ob-bull" | "ob-bear" | "frvp" | "measure";
export interface Point {
  t: number;
  p: number;
}
export interface Drawing {
  id: string;
  tool: Exclude<DrawTool, "measure">;
  a: Point;
  b: Point;
  /** Hanya order block: `a.p` harga entry, `a.t` dan `b.t` tepi kiri dan kanan. */
  sl?: number;
  tp?: number;
}
export type Plan = Drawing & { tool: "ob-bull" | "ob-bear"; sl: number; tp: number };
export const isPlan = (d: Drawing): d is Plan => d.tool === "ob-bull" || d.tool === "ob-bear";
/**
 * Level Fibonacci. 1 di titik awal tarikan dan 0 di titik akhirnya. Di atas 1 adalah perpanjangannya, ke arah berlawanan dari
 * tarikan. Urutannya menurut kepentingan: label yang berdesakan mengalah pada yang lebih dulu.
 */
export const FIB = [1, 0, 0.618, 1.618, 0.5, 2.618, 0.382, 0.786, 1.272, 0.236, 3.618, 4.236];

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

const sign = (tool: Drawing["tool"]) => (tool === "ob-bear" ? -1 : 1);
/**
 * Rencana entry dari satu tarikan. Menarik ke arah untung menetapkan TP dengan SL setengahnya, ke arah rugi menetapkan SL
 * dengan TP dua kalinya. Tanpa tarikan harga, jarak SL memakai `risk`.
 */
export function planOf(tool: Plan["tool"], a: Point, b: Point, risk: number): Omit<Plan, "id"> {
  const d = (b.p - a.p) * sign(tool);
  const r = d < 0 ? -d : d > 0 ? d / 2 : risk;
  const s = sign(tool);
  return {
    tool,
    a: { t: Math.min(a.t, b.t), p: a.p },
    b: { t: Math.max(a.t, b.t), p: a.p },
    sl: a.p - s * r,
    tp: a.p + s * (d > 0 ? d : r * 2),
  };
}
/** Pegangan ukuran. Titik `ab` memakai waktu dari a dan harga dari b, `ba` sebaliknya. */
export type Grip = "a" | "b" | "ab" | "ba" | "tp" | "sl" | "right";
/** Gambar setelah satu pegangannya ditarik ke `to`. SL dan TP tidak bisa melewati entry, `tick` jarak terkecilnya. */
export function pull(d: Drawing, grip: Grip, to: Point, tick: number): Drawing {
  if (!isPlan(d)) {
    const [a, b] = [{ ...d.a }, { ...d.b }];
    if (grip === "a" || grip === "ab") a.t = to.t;
    if (grip === "b" || grip === "ba") b.t = to.t;
    if (grip === "a" || grip === "ba") a.p = to.p;
    if (grip === "b" || grip === "ab") b.p = to.p;
    return { ...d, a, b };
  }
  const s = sign(d.tool);
  const beyond = (p: number, from: number, dir: number) => ((p - from) * dir < tick ? from + dir * tick : p);
  if (grip === "tp") return { ...d, tp: beyond(to.p, d.a.p, s) };
  if (grip === "sl") return { ...d, sl: beyond(to.p, d.a.p, -s) };
  if (grip === "right") return { ...d, b: { ...d.b, t: Math.max(to.t, d.a.t) } };
  const entry = beyond(beyond(to.p, d.sl, s), d.tp, -s);
  return { ...d, a: { t: Math.min(to.t, d.b.t), p: entry }, b: { ...d.b, p: entry } };
}
/** Seluruh gambar digeser. `time` memindahkan satu waktu, `by` menambah harga. */
export const shift = (d: Drawing, time: (t: number) => number, by: number): Drawing => ({
  ...d,
  a: { t: time(d.a.t), p: d.a.p + by },
  b: { t: time(d.b.t), p: d.b.p + by },
  ...(isPlan(d) ? { sl: d.sl + by, tp: d.tp + by } : {}),
});
/** Order block versi lama hanya kotak dari a ke b. Sisi dekat harga menjadi entry, sisi jauh menjadi SL. */
function upgrade(d: Drawing): Drawing[] {
  if ((d.tool !== "ob-bull" && d.tool !== "ob-bear") || (Number.isFinite(d.sl) && Number.isFinite(d.tp))) return [d];
  const [lo, hi] = [Math.min(d.a.p, d.b.p), Math.max(d.a.p, d.b.p)];
  if (lo === hi) return [];
  const [entry, sl] = d.tool === "ob-bull" ? [hi, lo] : [lo, hi];
  return [{ id: d.id, ...planOf(d.tool, { t: d.a.t, p: entry }, { t: d.b.t, p: sl }, 0) }];
}

/** Chart tamu menyimpan gambarnya sendiri, terpisah dari gambar pemilik di peramban yang sama. */
export type Space = "" | "tamu.";
const key = (s: Symbol4, space: Space) => `nyxtrade.${space}gambar.${s}`;
const LIMIT = 100;
const valid = (d: unknown): d is Drawing => {
  const x = d as Drawing | null;
  return !!x && typeof x.id === "string" && [x.a?.t, x.a?.p, x.b?.t, x.b?.p].every(Number.isFinite);
};
export function loadDrawings(s: Symbol4, space: Space = ""): Drawing[] {
  try {
    const v: unknown = JSON.parse(localStorage.getItem(key(s, space)) ?? "[]");
    return Array.isArray(v) ? v.filter(valid).flatMap(upgrade) : [];
  } catch {
    return [];
  }
}
export function saveDrawings(s: Symbol4, list: Drawing[], space: Space = ""): void {
  try {
    if (list.length) localStorage.setItem(key(s, space), JSON.stringify(list.slice(-LIMIT)));
    else localStorage.removeItem(key(s, space));
  } catch {
    /* Penyimpanan penuh atau dimatikan: gambar tetap ada sampai halaman ditutup. */
  }
}
