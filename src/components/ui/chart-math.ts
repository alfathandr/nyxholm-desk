/** Perhitungan murni chart. Aturannya sama dengan komponen PriceChart di docs/desain. */
import type { BotId, Candle, ChartLevel, ChartOrder } from "./types";
import { BOTS } from "./base";

export const nf = (n: number, d: number) => n.toLocaleString("id-ID", { minimumFractionDigits: d, maximumFractionDigits: d });

/** Harga bulat di dalam rentang: kelipatan 1, 2, atau 5. */
export function priceTicks(lo: number, hi: number, about: number): number[] {
  const raw = (hi - lo) / about;
  if (!(raw > 0)) return [];
  const base = 10 ** Math.floor(Math.log10(raw));
  const gap = base * ([1, 2, 5].find((k) => k * base >= raw) ?? 10);
  const first = Math.ceil(lo / gap);
  return Array.from({ length: Math.max(0, Math.floor(hi / gap) - first + 1) }, (_, i) => (first + i) * gap);
}

const WIB = 7 * 3600;
const wib = (o: Intl.DateTimeFormatOptions) => new Intl.DateTimeFormat("id-ID", { timeZone: "Asia/Jakarta", ...o });
const DATE = wib({ day: "numeric", month: "short" });
const TIME = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Jakarta", hour: "2-digit", minute: "2-digit" });
/* Data contoh galeri memakai nomor urut, bukan waktu. */
const real = (t: number | undefined): t is number => t !== undefined && t > 1e9;
/** Tanggal dan jam WIB satu candle, untuk label garis bidik. */
export const stamp = (c: Candle): string => (real(c.t) ? `${DATE.format(c.t * 1000)} ${TIME.format(c.t * 1000)}` : "");

const SPANS = [1, 5, 15, 30, 60, 120, 240, 360, 720, 1440, 2880, 10080, 20160].map((m) => m * 60);
/** Label waktu di jam bulat, berjarak minimal 76 px. Candle pertama di hari baru diberi tanggal. */
export function timeTicks(c: Candle[], step: number, from: number, to: number): { at: number; text: string; day: boolean }[] {
  const [a, b] = [c[c.length - 2]?.t, c[c.length - 1]?.t];
  if (!real(a) || !real(b) || b <= a) return [];
  const span = SPANS.find((s) => (s / (b - a)) * step >= 76) ?? SPANS[SPANS.length - 1]!;
  const out: { at: number; text: string; day: boolean }[] = [];
  const slot = (t: number, s: number) => Math.floor((t + WIB) / s);
  for (let i = Math.max(1, from); i < to; i++) {
    const [p, t] = [c[i - 1]!.t!, c[i]!.t!];
    if (slot(p, span) === slot(t, span)) continue;
    const last = out[out.length - 1];
    if (last && (i - last.at) * step < 64) continue;
    const day = slot(p, 86400) !== slot(t, 86400);
    out.push({ at: i, day, text: day ? DATE.format(t * 1000) : TIME.format(t * 1000) });
  }
  return out;
}
export const LINE = {
  entry: ["--chart-entry", "0"],
  sl: ["--chart-sl", "4 3"],
  tp: ["--chart-tp", "4 3"],
  ai: ["--bot-ai", "2 3"],
  pending: ["--info", "6 3"],
  level: ["--warn", "0"],
} as const;
export const SHORT: Record<BotId, string> = {
  ai_autopilot: "AI",
  mm_hunter: "MM",
  hyper_scalper: "Scalper",
  trend_runner: "Runner",
  manual: "Manual",
  unknown: "Tanpa nama",
};
export const botVar = (b: BotId) => `var(--bot-${BOTS[b].v})`;

/** Bentuk penanda tiap bot, sama dengan Nyxholm: AI panah, MM belah ketupat, Scalper bintang, Runner segi enam, Manual lingkaran. */
export function glyph(bot: BotId, r: number, flip?: boolean): string {
  const f = flip ? -1 : 1;
  if (bot === "mm_hunter") return `M0 ${-r * 1.15}L${r} 0L0 ${r * 1.15}L${-r} 0Z`;
  if (bot === "hyper_scalper") {
    const k = r * 0.38;
    return `M0 ${-r * 1.2}L${k} ${-k}L${r * 1.2} 0L${k} ${k}L0 ${r * 1.2}L${-k} ${k}L${-r * 1.2} 0L${-k} ${-k}Z`;
  }
  if (bot === "trend_runner") {
    const p = (i: number) =>
      `${(Math.cos((Math.PI / 3) * i) * r * 1.1).toFixed(2)} ${(Math.sin((Math.PI / 3) * i) * r * 1.1).toFixed(2)}`;
    return "M" + Array.from({ length: 6 }, (_, i) => p(i)).join("L") + "Z";
  }
  if (bot === "ai_autopilot") return `M0 ${-r * 1.2 * f}L${r} ${r * 0.9 * f}L0 ${r * 0.35 * f}L${-r} ${r * 0.9 * f}Z`;
  return `M${-r} 0a${r} ${r} 0 1 0 ${r * 2} 0a${r} ${r} 0 1 0 ${-r * 2} 0Z`;
}

type Naming = readonly [head: string, tone: string, cssVar: string];
export const STOP: Record<NonNullable<ChartOrder["slKind"]>, Naming> = {
  sl: ["SL", "down", "--chart-sl"],
  sl_be: ["SL (BE)", "warn", "--warn"],
  sl_plus: ["SL+", "info", "--info"],
};
const PLAN: Record<"be" | "sl_plus" | "trail" | "runner" | "partial", Naming> = {
  be: ["BE", "warn", "--warn"],
  sl_plus: ["SL+", "info", "--info"],
  trail: ["Trailing", "info", "--info"],
  runner: ["Runner", "info", "--info"],
  partial: ["TP sebagian", "up", "--chart-tp"],
};

export interface OrderLevel {
  key: string;
  price: number;
  head: string;
  tone: string;
  v: string;
  money?: string | undefined;
  main?: boolean;
  locks?: boolean;
  done?: boolean | undefined;
  est?: boolean | undefined;
}

/** Semua titik satu order: TP, SL sekarang, dan pemicu BE, SL+, Trailing, TP sebagian. */
export function orderLevels(o: ChartOrder): OrderLevel[] {
  const out: OrderLevel[] = [];
  if (o.tp != null) out.push({ key: "tp", price: o.tp, head: "TP", tone: "up", v: "--chart-tp", money: o.tpMoney, main: true });
  if (o.sl != null) {
    const [head, tone, v] = STOP[o.slKind || "sl"];
    out.push({ key: "sl", price: o.sl, head, tone, v, money: o.slMoney, main: true });
  }
  (o.plan || []).forEach((p, i) => {
    const [head, tone, v] = PLAN[p.kind];
    out.push({
      key: "p" + i,
      price: p.price,
      head: p.label || head,
      tone,
      v,
      money: p.locks || p.money,
      locks: !!p.locks,
      done: p.done,
      est: p.estimated,
    });
  });
  return out;
}

/** Analisa otomatis: kelompok menentukan warna dan garis. Urutan = prioritas saat label digabung. */
export const LEVEL: Record<ChartLevel["kind"], readonly [cssVar: string, dash: string, width: number]> = {
  poc: ["--warn", "0", 1.6],
  vah: ["--warn", "4 3", 1],
  val: ["--warn", "4 3", 1],
  ppoc: ["--warn", "1 4", 1.4],
  liquidity: ["--info", "2 3", 1.2],
  session: ["--info", "1 5", 1.2],
  pivot: ["--text-muted", "6 4", 1],
  sr: ["--text-muted", "0", 1],
};
const RANK = Object.keys(LEVEL);

export interface LevelGroup {
  key: string;
  y: number;
  items: ChartLevel[];
  arrow?: string;
  v: string;
  swept: boolean;
  text: string;
}

/** Sebanyak mungkin nama yang muat, sisanya menjadi +n. */
export function shortList(a: string[], fit: number): string {
  for (let k = a.length; k > 1; k--) {
    const t = a.slice(0, k).join(", ") + (k < a.length ? ` +${a.length - k}` : "");
    if (t.length <= fit) return t;
  }
  return (a[0] ?? "") + (a.length > 1 ? ` +${a.length - 1}` : "");
}

/** Level yang berjarak kurang dari satu baris digabung dalam satu label. Yang di luar layar dikumpulkan di tepi dengan panah. */
export function groupLevels(levels: ChartLevel[], Y: (p: number) => number, top: number, H: number, fit: number): LevelGroup[] {
  const seen = levels.map((l) => ({ ...l, y: Y(l.price) })).sort((a, b) => a.y - b.y);
  const up = seen.filter((l) => l.y < top);
  const dn = seen.filter((l) => l.y > H);
  const out: { items: typeof seen; y: number; arrow?: string }[] = [];
  for (const l of seen.filter((q) => q.y >= top && q.y <= H)) {
    const g = out[out.length - 1];
    if (g && l.y - g.items[0]!.y < 15) g.items.push(l);
    else out.push({ items: [l], y: 0 });
  }
  for (const g of out) g.y = g.items.reduce((s, l) => s + l.y, 0) / g.items.length;
  if (up.length) out.unshift({ items: up.reverse(), y: top + 8, arrow: "\u2191" });
  if (dn.length) out.push({ items: dn, y: H - 8, arrow: "\u2193" });
  return out.map((g) => {
    const s = [...g.items].sort((a, b) => RANK.indexOf(a.kind) - RANK.indexOf(b.kind));
    return {
      ...g,
      key: g.items.map((l) => l.label).join(),
      v: LEVEL[s[0]!.kind][0],
      swept: s.every((l) => l.swept),
      text: shortList(
        s.map((l) => l.label),
        g.arrow ? fit - 3 : fit,
      ),
    };
  });
}

export interface VolumeRow {
  lo: number;
  hi: number;
  up: number;
  dn: number;
  t: number;
  va: boolean;
}

/** VPVR: volume per harga dari candle yang sedang terlihat, 24 baris, value area 70%. */
export function volumeByPrice(bars: Candle[], rows = 24): VolumeRow[] {
  if (!bars.some((b) => b.v)) return [];
  const lo = Math.min(...bars.map((b) => b.l));
  const hi = Math.max(...bars.map((b) => b.h));
  const st = (hi - lo) / rows || 1;
  const r = Array.from({ length: rows }, (_, i) => ({ lo: lo + i * st, hi: lo + (i + 1) * st, up: 0, dn: 0 }));
  for (const b of bars)
    for (const q of r) {
      const ov = Math.min(b.h, q.hi) - Math.max(b.l, q.lo);
      if (ov > 0) q[b.c >= b.o ? "up" : "dn"] += ((b.v || 0) * ov) / (b.h - b.l || 1);
    }
  const t = r.map((q) => q.up + q.dn);
  const sum = t.reduce((a, b) => a + b, 0);
  const max = Math.max(...t) || 1;
  let a = t.indexOf(max);
  let z = a;
  let acc = max;
  while (acc < sum * 0.7 && (a > 0 || z < rows - 1)) {
    if ((t[a - 1] ?? -1) >= (t[z + 1] ?? -1)) acc += t[--a]!;
    else acc += t[++z]!;
  }
  return r.map((q, i) => ({ ...q, t: t[i]! / max, va: i >= a && i <= z }));
}

/** Susun label vertikal supaya tidak bertumpuk. */
export function stack<T extends { y: number; h?: number }>(
  items: T[],
  min: number,
  max: number,
  gapOf: number,
): (T & { ty: number })[] {
  const a = items.map((t) => ({ ...t, ty: 0 })).sort((x, y) => x.y - y.y);
  const half = (t: { h?: number }) => (t.h || gapOf) / 2;
  const gap = (p: { h?: number }, q: { h?: number }) => (typeof p.h === "number" ? half(p) + half(q) + 1 : gapOf);
  a.forEach((t, i) => {
    t.ty = Math.max(min, t.y, i ? a[i - 1]!.ty + gap(a[i - 1]!, t) : min);
  });
  for (let i = a.length - 1; i >= 0; i--)
    a[i]!.ty = Math.min(a[i]!.ty, i === a.length - 1 ? max : a[i + 1]!.ty - gap(a[i]!, a[i + 1]!));
  return a;
}
