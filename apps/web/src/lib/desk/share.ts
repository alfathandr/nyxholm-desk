/** Isi gambar yang dibagikan. Nama dan nomor akun tidak pernah masuk ke sini. */
import { isCustom } from "@/components/ui/bot-id";
import type {
  BotId,
  Candle,
  Mode,
  ShareOrderData,
  SharePortfolioData,
  Symbol4,
} from "@/components/ui/types";
import type { BotTrade } from "@/lib/api/types/bots";
import type {
  TradingHistoryItem,
  TradingTimeframe,
} from "@/lib/api/types/trading";
import {
  clock,
  duration,
  EMPTY,
  percent,
  price,
  tone,
  toNumber,
} from "@/lib/format";
import {
  performance,
  periodBase,
  PERIODS,
  periodStart,
  trades,
} from "./account";
import {
  BOT_ORDER,
  cash,
  digitsOf,
  modeOf,
  ownerOf,
  symbolOf,
  type Desk,
} from "./base";
import type { History } from "./data";
import { SECONDS, TIMEFRAMES } from "./market";
import { indexAt, tradeR, type PositionView, type TradeView } from "./orders";

const dateFmt = new Intl.DateTimeFormat("id-ID", {
  day: "numeric",
  month: "short",
  year: "numeric",
  timeZone: "Asia/Jakarta",
});
const day = (t: number) => dateFmt.format(t);
const moment = (t: number) => `${day(t)}, ${clock(t)} WIB`;
function span(from: number, to: number): string {
  if (day(from) === day(to)) return day(to);
  const [a, b] = [day(from).split(" "), day(to).split(" ")];
  while (a.length > 1 && a[a.length - 1] === b[a.length - 1]) a.pop();
  return `${a.join(" ")} sampai ${b.join(" ")}`;
}

const TITLE = {
  "Hari ini": "PnL hari ini",
  "7 hari": "PnL 7 hari",
  "Bulan ini": "PnL bulan ini",
} as const;
const FILE = {
  "Hari ini": "hari-ini",
  "7 hari": "7-hari",
  "Bulan ini": "bulan-ini",
} as const;
/** Satu isi per periode, dengan angka yang sama dengan kartu Performa. */
export function sharePortfolio(
  d: Desk,
  h: History,
  mode: Mode,
  now = Date.now(),
): { value: string; label: string; data: SharePortfolioData }[] {
  /* Periode yang riwayatnya tidak termuat seluruhnya tidak ditawarkan, karena angkanya pasti kurang. */
  const reach = h.truncated
    ? Math.min(...h.items.map((x) => Date.parse(x.timestamp)))
    : -Infinity;
  return PERIODS.filter((p) => periodStart(p, now) >= reach).map((p) => {
    const from = periodStart(p, now);
    const inside = h.items.filter((x) => Date.parse(x.timestamp) >= from);
    const list = trades(inside);
    const total = list.reduce((s, t) => s + t.pnl, 0);
    const base = periodBase(d, inside, total);
    const pct = (v: number) =>
      base === null ? EMPTY : percent((v / base) * 100);
    const { curve, stats } = performance(d, h.items, p, now);
    const by = new Map<BotId, number>();
    for (const t of list) by.set(t.bot, (by.get(t.bot) ?? 0) + t.pnl);
    const mine = [...by.keys()].filter(isCustom);
    const order: BotId[] = [...BOT_ORDER.flatMap((b) => (b === "custom" ? mine : [b])), "python_bot", "unknown"];
    return {
      value: FILE[p],
      label: p,
      data: {
        title: TITLE[p],
        period: p,
        date: span(from, now),
        mode,
        pct: pct(total),
        note: "dari saldo awal periode",
        pnl: cash(d, total),
        balance: cash(d, d.account?.equity, false),
        tone: tone(total),
        curve: curve.length > 1 ? curve : [0, 0],
        stats: stats.slice(1).map(({ label, value }) => ({ label, value })),
        bots: order.flatMap((bot) => {
          const v = by.get(bot);
          return v === undefined
            ? []
            : [{ bot, pct: pct(v), pnl: cash(d, v), tone: tone(v) }];
        }),
      },
    };
  });
}

/** Perubahan harga menurut arah order, dalam persen. */
export const moved = (entry: number, now: number, side: "buy" | "sell") =>
  percent(((now - entry) / entry) * 100 * (side === "buy" ? 1 : -1));

const BEFORE = 24;
const BARS = 500;
/** Timeframe terkecil yang masih memuat harga sebelum entry dalam 500 bar terakhir. */
export const shareTimeframe = (
  openedAt: number,
  now: number,
): TradingTimeframe =>
  TIMEFRAMES.find(
    (tf) => (now - openedAt) / 1000 / SECONDS[tf] + BEFORE < BARS,
  ) ?? "H4";

/** Garis harga: beberapa bar sebelum entry, harga entry, bar selama order, lalu harga terakhir. */
export function shareLine(
  bars: Candle[],
  entry: number,
  last: number,
  openedAt: number | null,
  until: number,
) {
  const at = openedAt === null ? -1 : indexAt(bars, openedAt / 1000);
  if (at < 0) return { line: [entry, last], entryAt: 0 };
  const end = Math.max(at, indexAt(bars, until / 1000));
  const before = bars.slice(Math.max(0, at - BEFORE), at).map((b) => b.c);
  const during = bars.slice(at, end).map((b) => b.c);
  return { line: [...before, entry, ...during, last], entryAt: before.length };
}

const ratio = (
  tp: number | null | undefined,
  entry: number,
  sl: number | null | undefined,
) =>
  tp == null || sl == null || sl === entry
    ? EMPTY
    : `1 : ${price(Math.abs(tp - entry) / Math.abs(entry - sl), 1)}`;

export function sharePosition(
  d: Desk,
  p: PositionView,
  bars: Candle[],
  now = Date.now(),
): ShareOrderData {
  const [entry, last] = [Number(p.raw.openPrice), Number(p.raw.currentPrice)];
  const opened = toNumber(Date.parse(p.raw.openedAt));
  const [sl, tp] = [toNumber(p.raw.stopLoss), toNumber(p.raw.takeProfit)];
  return {
    symbol: p.symbol,
    side: p.side,
    bot: p.bot,
    mode: p.mode,
    status: "Berjalan",
    date: moment(now),
    duration:
      opened === null ? EMPTY : duration(Math.max(0, now - opened) / 1000),
    lot: p.lot,
    r: p.r ?? EMPTY,
    pct: moved(entry, last, p.side),
    pnl: p.pnl,
    tone: p.tone ?? "flat",
    entry: p.entry,
    price: p.current,
    priceLabel: "Harga kini",
    sl: p.sl ?? EMPTY,
    tp: p.tp ?? EMPTY,
    /* Setelah SL digeser, jarak rencananya tidak diketahui lagi. */
    rr: p.slLabel === "SL" ? ratio(tp, entry, sl) : EMPTY,
    ...shareLine(bars, entry, last, opened, now),
  };
}

const STATUS: Record<TradeView["exit"], string> = {
  TP: "Ditutup di TP",
  SL: "Ditutup di SL",
  SL_PLUS: "Ditutup di SL+",
  BE: "Ditutup di BE",
  AI: "Ditutup AI",
  BOT: "Ditutup bot",
  MANUAL: "Ditutup manual",
  SYSTEM: "Ditutup sistem",
  UNKNOWN: "Ditutup",
};
export interface ClosedOrder {
  view: TradeView;
  item: TradingHistoryItem;
  symbol: Symbol4;
  side: "buy" | "sell";
  bot: BotId;
  entry: number;
  exit: number;
  closedAt: number;
  openedAt: number | null;
}
/** Null bila arah atau salah satu harganya tidak dikirim. Order seperti itu tidak bisa digambar. */
export function closedOrder(
  view: TradeView | undefined,
  items: TradingHistoryItem[],
): ClosedOrder | null {
  const item = view && items.find((h) => h.id === view.id);
  const symbol = symbolOf(item?.instrument);
  if (!view || !item || !view.side || !symbol) return null;
  const open = item.positionId
    ? items.find((h) => h.kind === "open" && h.positionId === item.positionId)
    : undefined;
  const [entry, exit] = [
    toNumber(item.entryPrice ?? open?.entryPrice),
    toNumber(item.exitPrice),
  ];
  if (!entry || !exit) return null;
  const openedAt = open ? toNumber(Date.parse(open.timestamp)) : null;
  return {
    view,
    item,
    symbol,
    side: view.side,
    bot: ownerOf(item),
    entry,
    exit,
    closedAt: Date.parse(item.timestamp),
    openedAt,
  };
}
/** SL awal, TP awal, dan R hanya tercatat pada trade bot Python. */
export function shareTrade(
  d: Desk,
  o: ClosedOrder,
  trade: BotTrade | undefined,
  bars: Candle[],
): ShareOrderData {
  const opened =
    o.openedAt ?? (trade ? toNumber(Date.parse(trade.openedAt)) : null);
  const digits = digitsOf(d, o.item.instrument, o.entry);
  return {
    symbol: o.symbol,
    side: o.side,
    bot: o.bot,
    mode: modeOf(d),
    status: STATUS[o.view.exit],
    date: moment(o.closedAt),
    duration:
      opened === null
        ? EMPTY
        : duration(Math.max(0, o.closedAt - opened) / 1000),
    lot: o.view.lot,
    /* Harga tutup baris ini, bukan rata-rata posisi, supaya R cocok dengan angka lain di gambar. */
    r: tradeR(trade && { ...trade, exitPrice: o.exit }),
    pct: moved(o.entry, o.exit, o.side),
    pnl: o.view.pnl,
    tone: o.view.tone,
    entry: price(o.entry, digits),
    price: price(o.exit, digits),
    priceLabel: "Harga tutup",
    sl: price(trade?.initialSl, digits),
    tp: price(trade?.initialTp, digits),
    rr: ratio(trade?.initialTp, o.entry, trade?.initialSl),
    ...shareLine(bars, o.entry, o.exit, opened, o.closedAt),
  };
}
