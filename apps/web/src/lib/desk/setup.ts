/**
 * Setup dari pola candle yang sudah terkonfirmasi: entry, SL, BE, dan TP. Hanya gambar, tidak pernah mengirim order.
 *
 * SL dan TP diletakkan menurut struktur harga. SL berada di luar ujung pola, di balik likuiditas yang menempel di sana.
 * TP berada sedikit di depan level kuat berikutnya. Jarak penyangganya sama dengan bawaan strategi sweep di server.
 */
import type { Candle, ChartLevel, ChartPattern, PatternFactor, PatternGrade } from "@/components/ui/types";

export type SetupState = "open" | "be" | "tp" | "sl" | "even" | "expired";
export interface Setup {
  side: "buy" | "sell";
  /** Nama pola dan arahnya, misalnya "Sweep Buy". */
  name: string;
  entry: number;
  sl: number;
  /** Harga saat profit sama dengan jarak SL. Sejak itu SL digeser ke entry. */
  be: number;
  tp: number;
  /** Alasan letak SL dan TP. Null bila TP hanya kelipatan jarak SL. */
  behind: string | null;
  target: string | null;
  /** Level kuat di antara entry dan BE. Harga bisa tertahan di sana. */
  block: string | null;
  /** Waktu candle pola dan candle konfirmasi, dalam detik. */
  from: number;
  at: number;
  spread: number;
  grade?: PatternGrade;
  score?: number;
  factors?: PatternFactor[];
}

const BUFFER = 0.35;
/** Ujung pola yang punya level kuat sedekat ini di baliknya biasanya ikut disapu. */
const HUNT = 0.5;
const MIN_SPREADS = 3;
/** SL yang lebih rapat dari satu candle biasa mudah kena oleh gerakan acak. */
const MIN_ATR = 0.8;
const FRONT = 0.1;
export const MIN_RR = 1.5;
const MAX_RR = 4;
const FALLBACK_RR = 2;
/** Setup yang belum kena SL atau TP setelah sekian candle dianggap lewat waktu. */
export const HOLD_BARS = 48;
const SWING = 3;
const SWING_BARS = 100;

const STRONG = new Set<ChartLevel["kind"]>(["liquidity", "session", "vah", "val", "poc"]);
const strong = (l: ChartLevel) => !l.swept && (STRONG.has(l.kind) || l.label === "R3" || l.label === "S3");

const unitOf = (c: Candle[], i: number, n = 14) => {
  let sum = 0;
  const from = Math.max(1, i - n + 1);
  for (let k = from; k <= i; k++)
    sum += Math.max(c[k]!.h - c[k]!.l, Math.abs(c[k]!.h - c[k - 1]!.c), Math.abs(c[k]!.l - c[k - 1]!.c));
  return sum / Math.max(1, i - from + 1);
};

/** Puncak dan lembah yang belum ditembus sampai candle `i`. */
export function swingsOf(c: Candle[], i: number): { price: number; label: string }[] {
  const out: { price: number; label: string }[] = [];
  let [top, low] = [-Infinity, Infinity];
  for (let k = i; k >= Math.max(SWING, i - SWING_BARS); k--) {
    const near = c.slice(k - SWING, k + SWING + 1);
    if (k <= i - SWING) {
      if (c[k]!.h > top && near.every((b) => b.h <= c[k]!.h)) out.push({ price: c[k]!.h, label: "puncak terakhir" });
      if (c[k]!.l < low && near.every((b) => b.l >= c[k]!.l)) out.push({ price: c[k]!.l, label: "lembah terakhir" });
    }
    top = Math.max(top, c[k]!.h);
    low = Math.min(low, c[k]!.l);
  }
  return out;
}

/** Null bila polanya belum terkonfirmasi. */
export function setupOf(c: Candle[], p: ChartPattern, levels: ChartLevel[], spread: number): Setup | null {
  const n = p.at + 1;
  if (p.state !== "ok" || p.at < 1 || !c[n]) return null;
  const d = p.side === "buy" ? 1 : -1;
  const unit = unitOf(c, n);
  if (!(unit > 0)) return null;
  /* Candle memakai Bid. Buy masuk di Ask, dan Sell keluar di Ask. */
  const entry = c[n]!.c + (d > 0 ? spread : 0);
  const part = c.slice(p.label === "Engulfing" || p.label === "Tweezer" ? p.at - 1 : p.at, n + 1);
  const tip = d > 0 ? Math.min(...part.map((b) => b.l)) : Math.max(...part.map((b) => b.h));
  const marks = [...levels.filter(strong), ...swingsOf(c, n)];

  const hunted = marks
    .filter((l) => (tip - l.price) * d > 0 && (tip - l.price) * d <= HUNT * unit)
    .sort((a, b) => (a.price - b.price) * d)[0];
  const far = hunted?.price ?? tip;
  const least = Math.max(MIN_SPREADS * spread, MIN_ATR * unit);
  let sl = far - d * BUFFER * unit + (d < 0 ? spread : 0);
  if ((entry - sl) * d < least) sl = entry - d * least;
  const risk = Math.abs(entry - sl);

  const ahead = marks
    .map((l) => ({ label: l.label, kind: "kind" in l, gap: (l.price - entry) * d }))
    .filter((l) => l.gap > 0)
    .sort((a, b) => a.gap - b.gap);
  const front = (gap: number) => gap - FRONT * unit - (d < 0 ? spread : 0);
  const goal = ahead.find((l) => front(l.gap) >= MIN_RR * risk && front(l.gap) <= MAX_RR * risk);
  /* Puncak dan lembah kecil ada di mana-mana, jadi hanya level kuat yang disebut menghalangi. */
  const block = ahead.find((l) => l.kind && l.gap < 0.8 * risk && l.gap > 0.25 * unit);
  return {
    side: p.side,
    name: p.text ?? p.label,
    entry,
    sl,
    be: entry + d * risk,
    tp: entry + d * (goal ? front(goal.gap) : FALLBACK_RR * risk),
    behind: hunted?.label ?? null,
    target: goal?.label ?? null,
    block: block?.label ?? null,
    from: c[p.at]!.t!,
    at: c[n]!.t!,
    spread,
    ...(p.grade ? { grade: p.grade } : {}),
    ...(p.score !== undefined ? { score: p.score } : {}),
    ...(p.factors ? { factors: p.factors } : {}),
  };
}

/**
 * Hasil setup dari candle setelah konfirmasi. Bila satu candle menyentuh SL dan TP sekaligus, urutannya tidak diketahui, jadi
 * dihitung kena SL.
 */
export function outcomeOf(s: Setup, c: Candle[]): { state: SetupState; end: number | null } {
  const d = s.side === "buy" ? 1 : -1;
  const add = d > 0 ? 0 : s.spread;
  let safe = false;
  const after = c.filter((b) => b.t! > s.at);
  for (const [i, b] of after.entries()) {
    const [worst, best] = d > 0 ? [b.l, b.h] : [b.h + add, b.l + add];
    if ((worst - (safe ? s.entry : s.sl)) * d <= 0) return { state: safe ? "even" : "sl", end: b.t! };
    if ((best - s.tp) * d >= 0) return { state: "tp", end: b.t! };
    if ((best - s.be) * d >= 0) safe = true;
    if (i + 1 >= HOLD_BARS) return { state: "expired", end: b.t! };
  }
  return { state: safe ? "be" : "open", end: null };
}
