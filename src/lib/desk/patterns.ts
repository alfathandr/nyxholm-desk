/** Pola candle dan konfirmasinya. Sweep dan Tweezer dari server, Engulfing dan Hammer dari candle yang sudah tutup. */
import type { Candle, ChartPattern } from "@/components/ui/types";

export type PatternKind = "sweep" | "engulfing" | "tweezer" | "hammer";
/** Yang terkuat dulu. Satu candle hanya menampilkan satu pola. */
const ORDER: PatternKind[] = ["sweep", "engulfing", "tweezer", "hammer"];
export interface Found {
  at: number;
  side: "buy" | "sell";
  kind: PatternKind;
}
export interface Place {
  /** Harga level penting. */
  levels: number[];
  zones: { from: number; top: number; bottom: number }[];
}
/** Jumlah candle terakhir yang diperiksa. */
export const LOOKBACK = 60;
const SWING = 20;
const NEAR = 0.3;

const atr = (c: Candle[], i: number, n = 14) => {
  let sum = 0;
  for (let k = i - n + 1; k <= i; k++)
    sum += Math.max(c[k]!.h - c[k]!.l, Math.abs(c[k]!.h - c[k - 1]!.c), Math.abs(c[k]!.l - c[k - 1]!.c));
  return sum / n;
};

/** Hammer, Shooting Star, dan Engulfing di dekat level penting. Bentuknya sama dengan definisi di server. */
export function shapesOf(c: Candle[], place: Place, back = LOOKBACK): Found[] {
  const out: Found[] = [];
  /* Candle terakhir masih berjalan. */
  for (let i = Math.max(SWING, c.length - 1 - back); i < c.length - 1; i++) {
    const [p, q] = [c[i - 1]!, c[i]!];
    const range = q.h - q.l;
    const unit = atr(c, i);
    if (!(range >= unit * 0.8)) continue;
    const [low, high] = [Math.min(q.o, q.c), Math.max(q.o, q.c)];
    const body = high - low;
    /* `far` ujung penolakan, `edge` badan candle di sisi yang sama. */
    const near = (side: "buy" | "sell", far: number) => {
      const d = side === "buy" ? 1 : -1;
      const edge = side === "buy" ? low : high;
      const before = c.slice(i - SWING, i - 1);
      const swing = side === "buy" ? Math.min(...before.map((b) => b.l)) : Math.max(...before.map((b) => b.h));
      const hit = (v: number) => (v - far) * d >= -NEAR * unit && (edge - v) * d >= 0;
      return (
        (far - swing) * d <= NEAR * unit ||
        place.levels.some(hit) ||
        place.zones.some((z) => z.from < i && z.top >= Math.min(far, edge) && z.bottom <= Math.max(far, edge))
      );
    };
    const add = (kind: PatternKind, side: "buy" | "sell", far: number) => near(side, far) && out.push({ at: i, side, kind });
    /* Badan yang biasa saja menelan candle kecil belum berarti apa-apa. */
    const strong = body >= unit * 0.6;
    if (strong && p.c < p.o && q.c > q.o && q.o <= p.c && q.c >= p.o) add("engulfing", "buy", Math.min(p.l, q.l));
    if (strong && p.c > p.o && q.c < q.o && q.o >= p.c && q.c <= p.o) add("engulfing", "sell", Math.max(p.h, q.h));
    if (low - q.l >= body * 2 && q.h - high <= range * 0.25) add("hammer", "buy", q.l);
    if (q.h - high >= body * 2 && low - q.l <= range * 0.25) add("hammer", "sell", q.h);
  }
  return out;
}

/**
 * Candle berikutnya menentukan hasilnya, setelah tutup.
 * Sweep memakai aturan bot: tutup melewati badan candle sweep tanpa melewati ujungnya. Pola lain harus tutup melewati ujung
 * candle polanya.
 */
export function stateOf(c: Candle[], f: Found): ChartPattern["state"] {
  const [p, n] = [c[f.at]!, c[f.at + 1]];
  if (!n || f.at + 1 >= c.length - 1) return "wait";
  const buy = f.side === "buy";
  if (f.kind !== "sweep") return (buy ? n.c > p.h : n.c < p.l) ? "ok" : "fail";
  return (buy ? n.c > Math.max(p.o, p.c) && n.l >= p.l : n.c < Math.min(p.o, p.c) && n.h <= p.h) ? "ok" : "fail";
}

const NAME: Record<PatternKind, string> = { sweep: "Sweep", engulfing: "Engulfing", tweezer: "Tweezer", hammer: "Hammer" };
export function patternsOf(c: Candle[], found: Found[]): ChartPattern[] {
  const best = new Map<number, Found>();
  for (const f of found) {
    const old = best.get(f.at);
    if (!old || ORDER.indexOf(f.kind) < ORDER.indexOf(old.kind)) best.set(f.at, f);
  }
  return [...best.values()].map((f) => ({
    at: f.at,
    side: f.side,
    label: NAME[f.kind],
    state: stateOf(c, f)!,
    text: `${f.kind === "hammer" && f.side === "sell" ? "Star" : NAME[f.kind]} ${f.side === "buy" ? "Buy" : "Sell"}`,
  }));
}
