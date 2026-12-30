/** Candle, perubahan hari ini, dan lapisan analisa chart. */
import type { Found } from "./patterns";
import type { Candle, ChartLevel, PriceChartProps, Symbol4, Tone } from "@/components/ui/types";
import type { WatchChartResponse } from "@/lib/api/types/bots";
import type { TradingOrderBookResponse, TradingOrderBookWhaleWall } from "@/lib/api/types/market";
import type { TradingChartMarketContext, TradingChartVolumeProfile } from "@/lib/api/types/autopilot";
import type {
  TradingCalendarEvent,
  TradingCandlesResponse,
  TradingCandlesWithStructures,
  TradingTimeframe,
} from "@/lib/api/types/trading";
import { clock, EMPTY, percent, price, toNumber } from "@/lib/format";
import { type Quote } from "./base";
import { indexAt } from "./orders";

export const TIMEFRAMES: TradingTimeframe[] = ["M1", "M5", "M15", "H1", "H4"];
export const SECONDS: Record<TradingTimeframe, number> = { M1: 60, M5: 300, M15: 900, H1: 3600, H4: 14_400 };
const DAY = 86_400;

export const candlesOf = (r: Pick<TradingCandlesResponse, "items"> | undefined): Candle[] =>
  (r?.items ?? []).map((b) => ({
    t: b.time,
    o: Number(b.open),
    h: Number(b.high),
    l: Number(b.low),
    c: Number(b.close),
    v: Number(b.volume ?? 0),
  }));
export const barsOf = (r: WatchChartResponse | undefined): Candle[] =>
  (r?.bars ?? []).map((b) => ({ t: b.time, o: b.open, h: b.high, l: b.low, c: b.close }));

/**
 * Gabungkan candle REST dengan candle yang disusun engine dari setiap tick. High dan Low hanya melebar.
 * Candle yang menurut REST sudah selesai tetap memakai Close dari REST.
 */
export function withLive(c: Candle[], live: readonly Candle[], tf: TradingTimeframe): Candle[] {
  let out = c;
  for (const b of live) {
    const end = out[out.length - 1];
    if (!end) return c;
    if (b.t! > end.t!) {
      /* Jarak lebih dari satu candle berarti ada data yang belum dimuat. */
      if (b.t! - end.t! <= SECONDS[tf]) out = [...out.slice(1), { ...b, v: 0 }];
      continue;
    }
    let i = out.length - 1;
    while (i >= 0 && out[i]!.t! > b.t!) i--;
    const old = out[i];
    if (!old || old.t !== b.t) continue;
    const next = { ...old, h: Math.max(old.h, b.h), l: Math.min(old.l, b.l), c: i === out.length - 1 ? b.c : old.c };
    if (next.h === old.h && next.l === old.l && next.c === old.c) continue;
    out = out.slice();
    out[i] = next;
  }
  return out;
}

/** Gerakkan candle terakhir dengan harga Bid terbaru, atau buka candle baru saat waktunya tiba. */
export function withPrice(c: Candle[], bid: number | null, at: number, tf: TradingTimeframe): Candle[] {
  const last = c[c.length - 1];
  if (!last || bid === null) return c;
  const start = Math.floor(at / SECONDS[tf]) * SECONDS[tf];
  if (start > last.t!) {
    /* Satu candle saja. Jarak lebih dari itu berarti ada data yang belum dimuat. */
    if (start - last.t! > SECONDS[tf]) return c;
    return [...c.slice(1), { t: start, o: last.c, h: Math.max(last.c, bid), l: Math.min(last.c, bid), c: bid, v: 0 }];
  }
  if (last.c === bid) return c;
  return [...c.slice(0, -1), { ...last, c: bid, h: Math.max(last.h, bid), l: Math.min(last.l, bid) }];
}

export interface DayStats {
  /** Persen dari harga buka hari ini. */
  diff: number | null;
  change: string;
  tone: Tone;
  low: number | null;
  high: number | null;
  spark: number[];
}
/** Dari bar H1. Hari berjalan dimulai 00:00 UTC, sama dengan hari candle D1 broker. */
export function dayStats(h1: Candle[], last: number | null, now = Date.now()): DayStats {
  const from = Math.floor(now / 1000 / DAY) * DAY;
  /* Akhir pekan tidak punya bar hari ini: pakai hari perdagangan terakhir. */
  const end = h1[h1.length - 1]?.t;
  const start = end === undefined ? from : Math.min(from, Math.floor(end / DAY) * DAY);
  const day = h1.filter((b) => b.t! >= start);
  const open = day[0]?.o;
  const at = last ?? day[day.length - 1]?.c ?? null;
  const diff = open && at !== null ? ((at - open) / open) * 100 : null;
  const shown = percent(diff);
  return {
    diff,
    change: shown,
    tone: diff === null || !/[1-9]/.test(shown) ? "flat" : diff > 0 ? "up" : "down",
    low: day.length ? Math.min(...day.map((b) => b.l), at ?? Infinity) : null,
    high: day.length ? Math.max(...day.map((b) => b.h), at ?? -Infinity) : null,
    spark: h1.slice(-24).map((b) => b.c),
  };
}

const PIVOTS = ["p", "r1", "r2", "r3", "s1", "s2", "s3"] as const;
const SESSION = /asia|london|new.?york|\bny\b|session|sesi/i;
export interface Analysis {
  pivots: ChartLevel[];
  liquidity: ChartLevel[];
  profile: ChartLevel[];
  zones: NonNullable<PriceChartProps["zones"]>;
  /** Sweep dan Tweezer dari server. */
  patterns: Found[];
  market: TradingChartMarketContext | null;
  volumeProfile: TradingChartVolumeProfile | null;
  events: TradingCalendarEvent[];
}
/** Semua lapisan ini hanya dikirim untuk instrumen aktif. */
export function analysisOf(
  r: Pick<TradingCandlesWithStructures, "dailyPivot" | "structures" | "economicCalendar"> | undefined,
  candles: Candle[],
): Analysis {
  const s = r?.structures;
  const at = (kind: ChartLevel["kind"], label: string, v: number | string | null | undefined): ChartLevel[] => {
    const n = toNumber(v);
    return n ? [{ kind, label, price: n }] : [];
  };
  const v = s?.volumeProfile;
  return {
    pivots: r?.dailyPivot ? PIVOTS.flatMap((k) => at("pivot", k.toUpperCase(), r.dailyPivot![k])) : [],
    liquidity: (s?.liquidityZones ?? []).map((z) => ({
      kind: SESSION.test(`${z.kind} ${z.label}`) ? ("session" as const) : ("liquidity" as const),
      label: z.label,
      price: z.price,
      swept: z.status === "swept_rejected",
    })),
    profile: v
      ? [...at("poc", "POC", v.poc), ...at("vah", "VAH", v.vah), ...at("val", "VAL", v.val), ...at("ppoc", "pPOC", v.prevDayPoc)]
      : [],
    zones: (s?.fvgs ?? []).map((f) => ({
      from: Math.max(0, indexAt(candles, f.formedAt)),
      top: f.high,
      bottom: f.low,
      label: "FVG",
    })),
    patterns: (s?.patternMarkers ?? []).flatMap((m) => {
      const i = indexAt(candles, m.time);
      return i < 0
        ? []
        : [
            {
              at: i,
              side: m.side,
              kind: m.kind.startsWith("tweezer") ? "tweezer" : "sweep",
              trendContext: m.trendContext ?? null,
              muted: m.muted,
            },
          ];
    }),
    market: s?.marketContext ?? null,
    volumeProfile: v ?? null,
    events: r?.economicCalendar?.events ?? [],
  };
}

export interface NearLevel {
  label: string;
  price: string;
  gap: string;
}
/** Delapan level terdekat dari harga, diurutkan dari yang tertinggi. */
export function nearLevels(levels: ChartLevel[], last: number | null, digits: number, max = 8): NearLevel[] {
  if (last === null) return [];
  const seen = new Set<string>();
  return levels
    .filter((l) => !l.swept)
    .sort((a, b) => Math.abs(a.price - last) - Math.abs(b.price - last))
    .filter((l) => !seen.has(l.label) && seen.add(l.label))
    .slice(0, max)
    .sort((a, b) => b.price - a.price)
    .map((l) => ({
      label: l.label,
      price: price(l.price, digits),
      gap: `${l.price > last ? "+" : l.price < last ? "-" : ""}${price(Math.abs(l.price - last), digits)}`,
    }));
}

const compact = (v: number) =>
  v >= 1e6 ? `$${price(v / 1e6, 1)} jt` : v >= 1000 ? `$${price(v / 1000, 0)} rb` : `$${price(v, 0)}`;
export const wallsOf = (
  r: { supported: boolean; whaleWalls?: Pick<TradingOrderBookWhaleWall, "side" | "price" | "notionalUsd">[] } | undefined,
): NonNullable<PriceChartProps["walls"]> =>
  (r?.supported ? (r.whaleWalls ?? []) : []).map((w) => ({
    side: w.side === "bid" ? "buy" : "sell",
    price: Number(w.price),
    size: Number(w.notionalUsd),
    label: compact(Number(w.notionalUsd)),
  }));

export function bookOf(r: TradingOrderBookResponse, digits: number, rows = 6) {
  const side = (list: TradingOrderBookResponse["bids"]) =>
    list.slice(0, rows).map((l) => ({
      price: price(l.price, digits),
      size: price(l.size, 2),
      total: Number(l.total),
      wall: l.isWall,
    }));
  const [bid, ask] = [Number(r.bidVolumeTotal), Number(r.askVolumeTotal)];
  return {
    bids: side(r.bids),
    asks: side(r.asks).reverse(),
    spread: price(r.spread, digits),
    buyPressure: bid + ask > 0 ? Math.round((bid / (bid + ask)) * 100) : 50,
  };
}

const dayFmt = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Jakarta", day: "2-digit", month: "2-digit" });
/** Label waktu dibagi rata sepanjang candle, dengan jarak sekitar 12 candle. */
export function timeLabels(c: Candle[], tf: TradingTimeframe): string[] {
  const n = Math.floor(c.length / 14);
  return Array.from({ length: n }, (_, i) => {
    const t = c[Math.round(((i + 0.5) / n) * c.length)]!.t! * 1000;
    return tf === "H4" ? dayFmt.format(t) : clock(t);
  });
}

export interface InstrumentView {
  symbol: Symbol4;
  name: string;
  digits: number;
  quote: Quote | null;
  last: number | null;
  price: string;
  spread: string;
  day: DayStats;
  low: string;
  high: string;
  closed: boolean;
  active: boolean;
  /** Harga pertama belum dijawab server. */
  loading: boolean;
}
export const rangeText = (v: number | null, digits: number) => (v === null ? EMPTY : price(v, digits));
