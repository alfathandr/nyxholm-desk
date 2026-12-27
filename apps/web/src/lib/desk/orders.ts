/** Posisi, order, dan riwayat backend menjadi bentuk yang dibaca komponen. */
import { groupOf } from "@/components/ui/bot-id";
import type {
  BotId,
  Candle,
  ChartMarker,
  ChartOrder,
  Mode,
  OrderPlanLevel,
  PositionCardProps,
  Symbol4,
  TradeRowProps,
} from "@/components/ui/types";
import type { BotChartActivity, BotChartPosition, BotTrade, ExitLevel } from "@/lib/api/types/bots";
import type { TradingHistoryItem, TradingOrder, TradingPosition } from "@/lib/api/types/trading";
import { clock, dayName, duration, EMPTY, lot, price, rMultiple, tone, toNumber } from "@/lib/format";
import { cash, digitsOf, modeOf, ownerOf, symbolOf, valueAt, type Desk } from "./base";

type SlKind = NonNullable<ChartOrder["slKind"]>;
const SL_LABEL: Record<SlKind, string> = { sl: "SL", sl_be: "BE", sl_plus: "SL+" };

/** SL di entry berarti impas, SL yang sudah melewati entry berarti mengunci untung. */
export function stopKind(p: TradingPosition, active: BotChartPosition | undefined): SlKind {
  if (active?.slState === "be_plus") return "sl_be";
  if (active?.slState === "trailing") return "sl_plus";
  const [entry, sl] = [toNumber(p.openPrice), toNumber(p.stopLoss)];
  if (entry === null || sl === null) return "sl";
  const d = (sl - entry) * (p.side === "buy" ? 1 : -1);
  return d === 0 ? "sl_be" : d > 0 ? "sl_plus" : "sl";
}

export interface PositionView extends Omit<PositionCardProps, "onEdit" | "onBreakeven" | "onClose" | "onShare"> {
  id: string;
  mode: Mode;
  raw: TradingPosition;
}
export function positionView(
  d: Desk,
  p: TradingPosition,
  activity: BotChartActivity | undefined,
  guarded: ReadonlySet<string>,
  now: number,
): PositionView {
  const digits = digitsOf(d, p.instrument, p.openPrice);
  const active = activity?.positions.find((x) => x.positionId === p.id);
  const [entry, current, sl, tp] = [p.openPrice, p.currentPrice, p.stopLoss, p.takeProfit].map(toNumber);
  const span = sl != null && tp != null ? tp - sl : 0;
  const along = (v: number | null | undefined) =>
    v == null || sl == null || !span ? undefined : Math.max(0, Math.min(100, ((v - sl) / span) * 100));
  const bot = ownerOf(p);
  return {
    id: p.id,
    raw: p,
    symbol: symbolOf(p.instrument) ?? (p.instrument as Symbol4),
    bot,
    mode: modeOf(d),
    side: p.side,
    lot: lot(p.volume),
    entry: price(entry, digits),
    current: price(current, digits),
    sl: price(sl, digits),
    tp: price(tp, digits),
    slLabel: active?.slState === "trailing" ? "Trailing" : SL_LABEL[stopKind(p, active)],
    pnl: cash(d, p.floatingPnl),
    tone: tone(p.floatingPnl),
    r: rMultiple(active?.rMultiple),
    age: duration(Math.max(0, now - Date.parse(p.openedAt)) / 1000),
    aiGuard: guarded.has(bot),
    ...(p.trailingDistance ? { trailing: `Trailing ${price(p.trailingDistance, digits)}` } : {}),
    ...(p.scaleOut
      ? {
          scaleOut: `TP1 ${lot(p.scaleOut.closeVolume)} lot @ ${price(p.scaleOut.targetPrice, digits)}${p.scaleOut.moveSlToBe ? " · SL ke BE" : ""}`,
        }
      : {}),
    ...(along(current) === undefined ? {} : { progress: along(current)!, entryAt: along(entry)! }),
  };
}

/** Letak candle yang memuat satu waktu. -1 bila lebih tua dari candle pertama. */
export function indexAt(candles: Candle[], seconds: number): number {
  let [lo, hi] = [0, candles.length - 1];
  if (!candles.length || seconds < candles[0]!.t!) return -1;
  while (lo < hi) {
    const m = (lo + hi + 1) >> 1;
    if (candles[m]!.t! <= seconds) lo = m;
    else hi = m - 1;
  }
  return lo;
}
const seconds = (iso: string) => Date.parse(iso) / 1000;

function planOf(d: Desk, p: TradingPosition, levels: ExitLevel[]): OrderPlanLevel[] {
  const worth = (at: number, volume: number | string) =>
    valueAt(d, { symbol: p.instrument, side: p.side, entry: p.openPrice, price: at, volume });
  return levels.flatMap((l) => {
    /* Target yang sudah kena tidak ditampilkan. Hasilnya sudah terlihat dari letak SL sekarang. */
    if (l.done || l.kind === "partial_skipped") return [];
    const lock = l.newStopLoss === null ? null : worth(l.newStopLoss, p.volume);
    const part = l.kind === "partial" && l.closeVolume ? worth(l.price, l.closeVolume) : null;
    return [
      {
        kind: l.kind,
        price: l.price,
        estimated: l.estimated,
        ...(lock === null ? {} : { locks: cash(d, lock) }),
        ...(part === null ? {} : { money: cash(d, part) }),
      },
    ];
  });
}

/** Order di chart: posisi broker. */
export function chartOrders(
  d: Desk,
  symbol: Symbol4,
  positions: TradingPosition[],
  activity: BotChartActivity | undefined,
  candles: Candle[],
): ChartOrder[] {
  const at = (iso: string | null | undefined) => (iso ? Math.max(0, indexAt(candles, seconds(iso))) : 0);
  const mine = positions.filter((p) => symbolOf(p.instrument) === symbol);
  return mine.map((p): ChartOrder => {
    const active = activity?.positions.find((x) => x.positionId === p.id);
    const [sl, tp] = [toNumber(p.stopLoss), toNumber(p.takeProfit)];
    const worth = (v: number) => cash(d, valueAt(d, { symbol, side: p.side, entry: p.openPrice, price: v, volume: p.volume }));
    const levels = active?.exitPlan ?? activity?.exitPlans?.[p.id] ?? [];
    const plan = planOf(d, p, levels);
    if (p.scaleOut && !plan.some((l) => l.kind === "partial")) {
      const target = toNumber(p.scaleOut.targetPrice);
      const part = target === null ? null : valueAt(d, { symbol, side: p.side, entry: p.openPrice, price: target, volume: p.scaleOut.closeVolume });
      if (target !== null) {
        plan.push({
          kind: "partial",
          price: target,
          estimated: false,
          ...(part === null ? {} : { money: cash(d, part) }),
        });
      }
    }
    return {
      id: p.id,
      bot: ownerOf(p),
      side: p.side,
      lot: lot(p.volume),
      mode: modeOf(d),
      entry: Number(p.openPrice),
      at: at(p.openedAt),
      pnl: cash(d, p.floatingPnl),
      tone: tone(p.floatingPnl),
      slKind: stopKind(p, active),
      plan,
      ...(active?.rMultiple == null ? {} : { r: rMultiple(active.rMultiple) }),
      ...(sl === null ? {} : { sl, slMoney: worth(sl) }),
      ...(tp === null ? {} : { tp, tpMoney: worth(tp) }),
    };
  });
}

const CLOSING = new Set<TradingHistoryItem["kind"]>(["close", "sl", "tp", "stop_out"]);
export const closings = (items: TradingHistoryItem[]) => items.filter((h) => CLOSING.has(h.kind));

/** Penanda entry posisi terbuka selalu ada. Entry dan exit yang sudah selesai hanya saat `past` menyala. */
export function chartMarkers(
  d: Desk,
  symbol: Symbol4,
  orders: ChartOrder[],
  activity: BotChartActivity | undefined,
  history: TradingHistoryItem[],
  candles: Candle[],
  past: boolean,
): ChartMarker[] {
  const live = orders.map((o): ChartMarker => ({ at: o.at, side: o.side, bot: o.bot, kind: "entry", orderId: o.id }));
  if (!past) return live;
  const open = new Set(orders.map((o) => o.id));
  const out = new Map<string, ChartMarker>();
  const put = (key: string, iso: string, m: Omit<ChartMarker, "at">) => {
    const at = indexAt(candles, seconds(iso));
    if (at >= 0 && !out.has(key)) out.set(key, { at, ...m });
  };
  for (const h of history) {
    if (symbolOf(h.instrument) !== symbol || (h.positionId && open.has(h.positionId))) continue;
    const side = h.direction ?? null;
    if (h.kind === "open" && (h.direction ?? h.side))
      put(`in:${h.positionId}`, h.timestamp, { side: (h.direction ?? h.side)!, bot: ownerOf(h), kind: "entry" });
    if (CLOSING.has(h.kind) && side)
      put(`out:${h.positionId}:${h.timestamp}`, h.timestamp, { side, bot: ownerOf(h), kind: "exit", pnl: cash(d, h.netPnl) });
  }
  for (const m of activity?.markers ?? []) {
    if (m.positionId && open.has(m.positionId)) continue;
    if (m.kind === "entry") put(`in:${m.positionId}`, m.time, { side: m.side, bot: ownerOf(m), kind: "entry" });
  }
  return [...out.values(), ...live];
}

export const EXIT: Record<NonNullable<TradingHistoryItem["exitReason"]>, TradeRowProps["exit"]> = {
  SL_HIT: "SL",
  SL_PLUS_HIT: "SL_PLUS",
  BE_HIT: "BE",
  TP_HIT: "TP",
  TP_PARTIAL: "TP",
  AI_CLOSE: "AI",
  MANUAL_CLOSE: "MANUAL",
  BOT_CLOSE: "BOT",
  STOP_OUT: "SYSTEM",
  KILL_SWITCH: "SYSTEM",
  UNKNOWN: "UNKNOWN",
};
export interface TradeView extends Omit<TradeRowProps, "onShare"> {
  id: string;
  /** Waktu tutup dalam milidetik, untuk urutan dan pengelompokan per hari. */
  at: number;
}
export const tradeViews = (d: Desk, items: TradingHistoryItem[]): TradeView[] => {
  /* Deal penutup Exness tidak membawa harga entry. Harganya ada di deal pembuka posisi yang sama. */
  const entries = new Map(
    items.flatMap((h) => (h.kind === "open" && h.positionId ? [[h.positionId, h.entryPrice] as const] : [])),
  );
  const newest = closings(items).sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp));
  return newest.map((h) => {
    const entry = h.entryPrice ?? entries.get(h.positionId ?? "");
    const digits = digitsOf(d, h.instrument, entry ?? h.exitPrice);
    return {
      id: h.id,
      symbol: symbolOf(h.instrument) ?? (h.instrument as Symbol4),
      bot: ownerOf(h),
      /* `side` pada deal penutup adalah sisi deal, bukan arah posisi. */
      side: h.direction ?? null,
      lot: lot(h.volume),
      open: price(entry, digits),
      close: price(h.exitPrice, digits),
      exit: EXIT[h.exitReason ?? "UNKNOWN"] ?? "UNKNOWN",
      pnl: cash(d, h.netPnl),
      tone: tone(h.netPnl),
      time: clock(h.timestamp),
      at: Date.parse(h.timestamp),
    };
  });
};
/** Baris yang sudah urut, dikelompokkan per hari WIB. */
export function byDay<T extends { at: number }>(rows: T[], now: number): { day: string; rows: T[] }[] {
  const out: { day: string; rows: T[] }[] = [];
  for (const r of rows) {
    const day = dayName(r.at, now);
    const last = out[out.length - 1];
    if (last && last.day === day) last.rows.push(r);
    else out.push({ day, rows: [r] });
  }
  return out;
}

/** R trade tertutup memakai SL awal, yang hanya ada pada trade bot Python. */
export function tradeR(t: BotTrade | undefined): string {
  if (!t || t.exitPrice === null) return EMPTY;
  const risk = (t.entryPrice - t.initialSl) * (t.side === "buy" ? 1 : -1);
  return risk > 0 ? rMultiple(((t.exitPrice - t.entryPrice) * (t.side === "buy" ? 1 : -1)) / risk) : EMPTY;
}

export interface PendingView {
  id: string;
  symbol: Symbol4;
  text: string;
  price: number | null;
  raw: TradingOrder;
}
/** Hanya order yang menunggu. SL dan TP milik posisi juga dikirim di daftar ini dan sudah tampil di posisinya. */
export const pendingViews = (d: Desk, orders: TradingOrder[]): PendingView[] =>
  orders
    .filter((o) => o.orderType !== "sltp" && (o.state === "placed" || o.state === "pending_new"))
    .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))
    .map((o) => {
      const at = toNumber(o.price);
      const side = o.side ? (o.side === "buy" ? "Buy" : "Sell") : "Order";
      return {
        id: o.id,
        raw: o,
        price: at,
        symbol: symbolOf(o.instrument) ?? (o.instrument as Symbol4),
        text: `${side} ${o.orderType === "limit" ? "Limit" : "Stop"} ${lot(o.volume)} lot di ${price(at, digitsOf(d, o.instrument, o.price))}`,
      };
    });

/** Per tombol filter: semua bot impor dihitung bersama. */
export const countBy = (orders: { bot: BotId }[]): Partial<Record<BotId, number>> => {
  const out: Partial<Record<BotId, number>> = {};
  for (const o of orders) out[groupOf(o.bot)] = (out[groupOf(o.bot)] ?? 0) + 1;
  return out;
};
