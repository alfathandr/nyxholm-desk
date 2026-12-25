/** Data tamu menjadi bentuk yang dibaca komponen. */
import type {
  AiFeedDecision,
  AiLiveState,
  Candle,
  ChartMarker,
  ChartOrder,
  MarketCardProps,
  PositionCardProps,
  Symbol4,
  TradeRowProps,
} from "@/components/ui/types";
import { AccessExpiredError, ApiError } from "./api/errors";
import { publicApi, type GuestBoard, type GuestInstrument, type GuestPosition, type PublicChartResponse } from "./api/public";
import { ownerOf, plain, SYMBOL_NAME, SYMBOLS, symbolOf, usd } from "./desk/base";
import { candlesOf, dayStats } from "./desk/market";
import { EXIT, indexAt } from "./desk/orders";
import type { Signal } from "./desk/signal";
import { clock, duration, lot, price, rMultiple, tone, toNumber, percent } from "./format";

const text = (v: number | null | undefined) => (v == null ? null : String(v));

/**
 * Pengganti `board` selama server belum menyediakannya: hanya instrumen aktif, dari chart publik.
 * Lot, PnL, pembuat, dan waktu buka tidak dikirim di sana, jadi nilainya kosong.
 */
export function boardFromChart(h1: PublicChartResponse, now = Date.now()): GuestBoard {
  const symbol = symbolOf(h1.instrument) ?? h1.instrument;
  const last = h1.quote?.bid ?? h1.items.at(-1)?.close ?? null;
  const day = dayStats(candlesOf(h1), toNumber(last), now);
  const a = h1.activity;
  return {
    updatedAt: new Date(now).toISOString(),
    activeInstrument: symbol,
    chat: false,
    autopilot: { phase: a?.autopilotPhase ?? "off", running: false, guarding: false, lastCycleAt: null, nextCycleAt: null },
    instruments: [
      {
        symbol,
        digits: last?.split(".")[1]?.length ?? 2,
        price: last,
        changePct: day.diff,
        spark: day.spark,
        watched: a?.autopilotActive ?? false,
        marketOpen: null,
        isStale: h1.quote?.isStale ?? true,
      },
    ],
    positions: (a?.positions ?? []).map((p, i) => ({
      id: `${p.side}-${p.entryPrice}-${i}`,
      symbol,
      botId: null,
      side: p.side,
      volume: null,
      entryPrice: String(p.entryPrice),
      currentPrice: (p.side === "buy" ? h1.quote?.bid : h1.quote?.ask) ?? null,
      stopLoss: text(p.stopLoss),
      takeProfit: text(p.takeProfit),
      stopKind: p.stopKind,
      pnlUsd: null,
      rMultiple: null,
      openedAt: null,
    })),
    trades: [],
    decisions: (a?.decisions ?? []).map((d) => ({
      id: `${d.cycle}-${d.time}`,
      /* Log AI di chart publik tidak menyebut instrumennya. */
      symbol: null,
      botId: "ai_autopilot",
      cycle: d.cycle,
      at: new Date(d.time * 1000).toISOString(),
      price: text(d.bid),
      outcome:
        d.outcome === "skipped"
          ? "skipped"
          : d.outcome === "unavailable"
            ? "error"
            : a?.chatActions?.[d.cycle]?.length
              ? "executed"
              : "hold",
      market: d.commentary?.market ?? null,
      positions: d.commentary?.positions ?? null,
      decision: d.commentary?.decision ?? null,
      actions: [],
    })),
  };
}

export type Board = GuestBoard & {
  /** Server belum punya `board`, jadi hanya instrumen aktif yang ada dan riwayat tidak tersedia. */
  limited: boolean;
};
/** Pemilik mematikan halaman publik. */
export const isClosed = (e: unknown) => e instanceof ApiError && [e.message, e.code].includes("public_chart_disabled");

const RECHECK = 300_000;
let missingUntil = 0;
export async function loadBoard(signal?: AbortSignal): Promise<Board> {
  if (Date.now() >= missingUntil)
    try {
      return { ...(await publicApi.board(signal)), limited: false };
    } catch (e) {
      /* 404 dan 401: rute belum ada. Pengalihan: path-nya belum dibuka di Cloudflare Access. */
      const missing = e instanceof AccessExpiredError || (e instanceof ApiError && [401, 404].includes(e.status) && !isClosed(e));
      if (!missing) throw e;
      missingUntil = Date.now() + RECHECK;
    }
  return { ...boardFromChart(await publicApi.chart({ timeframe: "H1", count: 100 }, signal)), limited: true };
}

export interface GuestView {
  symbol: Symbol4;
  name: string;
  digits: number;
  price: string;
  change: string;
  tone: ReturnType<typeof tone>;
}
const instrumentView = (i: GuestInstrument, symbol: Symbol4): GuestView => {
  const change = percent(i.changePct);
  return {
    symbol,
    name: SYMBOL_NAME[symbol],
    digits: i.digits,
    price: price(i.price, i.digits),
    change,
    tone: tone(i.changePct),
  };
};
export const instruments = (b: GuestBoard): GuestView[] =>
  SYMBOLS.flatMap((s) => {
    const i = b.instruments.find((x) => symbolOf(x.symbol) === s);
    return i ? [instrumentView(i, s)] : [];
  });
const digitsIn = (b: GuestBoard, s: string) => b.instruments.find((x) => symbolOf(x.symbol) === symbolOf(s))?.digits ?? 2;
const at = <T extends { symbol: string | null }>(list: T[], s: Symbol4) => list.filter((x) => symbolOf(x.symbol) === s);

/** Keputusan yang tidak menyebut instrumen hanya ditampilkan di instrumen aktif. */
export function decisionsOf(b: GuestBoard, s: Symbol4): (AiFeedDecision & { at: number })[] {
  const active = symbolOf(b.activeInstrument) === s;
  return b.decisions
    .filter((d) => (d.symbol ? symbolOf(d.symbol) === s : active))
    .map((d) => ({
      id: d.id,
      type: "decision" as const,
      bot: ownerOf(d),
      at: Date.parse(d.at),
      time: clock(d.at, true),
      decision: d.outcome,
      guard: d.outcome === "guard",
      lines: [
        { label: "Kondisi pasar", text: plain(d.market) },
        { label: "Status posisi", text: plain(d.positions) },
        { label: "Keputusan", text: plain(d.decision) },
      ].filter((l) => l.text),
      actions: d.actions.map(plain).filter(Boolean),
      ...(d.symbol ? { symbol: s } : {}),
      ...(d.cycle === null ? {} : { cycle: d.cycle }),
      ...(d.price ? { price: price(d.price, digitsIn(b, s)) } : {}),
    }))
    .sort((x, y) => x.at - y.at);
}
export const lastWord = (list: AiFeedDecision[]) =>
  list.findLast((d) => d.lines.some((l) => l.label === "Keputusan"))?.lines.find((l) => l.label === "Keputusan")?.text;

export function marketCards(b: GuestBoard, href: (s: Symbol4) => string): MarketCardProps[] {
  return instruments(b).map((v) => {
    const raw = b.instruments.find((x) => symbolOf(x.symbol) === v.symbol)!;
    const n = at(b.positions, v.symbol).length;
    return {
      symbol: v.symbol,
      name: v.name,
      price: v.price,
      change: v.change,
      tone: v.tone,
      spark: raw.spark,
      status: n ? `${n} posisi` : raw.marketOpen === false ? "Pasar tutup" : raw.watched ? "Memantau" : "Tidak ada posisi",
      statusTone: n ? "up" : raw.watched && raw.marketOpen !== false ? "info" : "idle",
      note: lastWord(decisionsOf(b, v.symbol)) ?? "",
      href: href(v.symbol),
    };
  });
}

const SL = { sl: "SL", break_even: "BE", sl_plus: "SL+" };
const SL_KIND = { sl: "sl", break_even: "sl_be", sl_plus: "sl_plus" } as const;
export type PositionRow = Omit<PositionCardProps, "mode"> & { id: string };
const positionRow = (b: GuestBoard, p: GuestPosition, symbol: Symbol4, now: number): PositionRow => {
  const digits = digitsIn(b, symbol);
  const [entry, current, sl, tp] = [p.entryPrice, p.currentPrice, p.stopLoss, p.takeProfit].map(toNumber);
  const span = sl != null && tp != null ? tp - sl : 0;
  const along = (v: number) => Math.max(0, Math.min(100, ((v - sl!) / span) * 100));
  return {
    id: p.id,
    symbol,
    bot: ownerOf(p),
    side: p.side,
    lot: lot(p.volume),
    entry: price(entry, digits),
    current: price(current, digits),
    sl: price(sl, digits),
    slLabel: SL[p.stopKind],
    tp: price(tp, digits),
    pnl: usd(p.pnlUsd),
    tone: tone(p.pnlUsd),
    r: rMultiple(p.rMultiple),
    age: p.openedAt ? duration(Math.max(0, now - Date.parse(p.openedAt)) / 1000) : "-",
    ...(span && entry != null && current != null ? { progress: along(current), entryAt: along(entry) } : {}),
  };
};
export const positionRows = (b: GuestBoard, now: number): PositionRow[] =>
  b.positions.flatMap((p) => {
    const s = symbolOf(p.symbol);
    return s ? [positionRow(b, p, s, now)] : [];
  });

export const tradeRows = (b: GuestBoard): (TradeRowProps & { id: string })[] =>
  b.trades
    .flatMap((t) => {
      const symbol = symbolOf(t.symbol);
      if (!symbol) return [];
      const digits = digitsIn(b, symbol);
      return [
        {
          id: t.id,
          at: Date.parse(t.closedAt),
          symbol,
          bot: ownerOf(t),
          side: t.side,
          lot: lot(t.volume),
          open: price(t.entryPrice, digits),
          close: price(t.exitPrice, digits),
          exit: EXIT[t.exitReason ?? "UNKNOWN"] ?? "UNKNOWN",
          pnl: usd(t.pnlUsd),
          tone: tone(t.pnlUsd),
          time: clock(t.closedAt),
        },
      ];
    })
    .sort((x, y) => y.at - x.at)
    .map(({ at: _, ...t }) => t);

/** Penanda entry hanya digambar bila waktu bukanya dikirim. */
export function chartOf(
  b: GuestBoard,
  s: Symbol4,
  candles: Candle[],
  past = false,
): { orders: ChartOrder[]; markers: ChartMarker[] } {
  const mine = at(b.positions, s);
  const orders = mine.map((p): ChartOrder => {
    const [sl, tp] = [toNumber(p.stopLoss), toNumber(p.takeProfit)];
    return {
      id: p.id,
      bot: ownerOf(p),
      side: p.side,
      lot: lot(p.volume),
      entry: Number(p.entryPrice),
      at: p.openedAt ? Math.max(0, indexAt(candles, Date.parse(p.openedAt) / 1000)) : 0,
      pnl: usd(p.pnlUsd),
      tone: tone(p.pnlUsd),
      slKind: SL_KIND[p.stopKind],
      ...(p.rMultiple === null ? {} : { r: rMultiple(p.rMultiple) }),
      ...(sl === null ? {} : { sl }),
      ...(tp === null ? {} : { tp }),
    };
  });
  const timed = new Set(mine.filter((p) => p.openedAt).map((p) => p.id));
  const closed = (past ? at(b.trades, s) : []).flatMap((t): ChartMarker[] => {
    const i = indexAt(candles, Date.parse(t.closedAt) / 1000);
    return i < 0 ? [] : [{ at: i, side: t.side, bot: ownerOf(t), kind: "exit", pnl: usd(t.pnlUsd) }];
  });
  const entries = orders
    .filter((o) => timed.has(o.id))
    .map((o): ChartMarker => ({ at: o.at, side: o.side, bot: o.bot, kind: "entry", orderId: o.id }));
  return { orders, markers: [...closed, ...entries] };
}

/** Sinyal dari server. Undefined berarti server belum menyediakannya, jadi tombolnya tidak ditampilkan. */
export function signalFrom(r: PublicChartResponse | undefined): Signal | null | undefined {
  const v = r?.recommendation;
  if (!v) return v;
  const [entry, sl, tp] = [toNumber(v.entryPrice), toNumber(v.stopLoss), toNumber(v.takeProfit)];
  if (entry === null || sl === null) return null;
  return { side: v.side, entry, sl, tp, at: Date.parse(v.openedAt) / 1000, state: v.outcome };
}

/** Kontrak standar per lot. Uang di chart tamu memakai USD dan akun standar, tidak ada hubungannya dengan akun pemilik. */
const CONTRACT: Record<Symbol4, number> = { XAUUSD: 100, BTCUSD: 1, ETHUSD: 1, EURUSD: 100_000 };
export const GUEST_LOT = 0.01;
export const guestMoney = (s: Symbol4, side: "buy" | "sell", entry: number, exit: number): string =>
  usd((side === "buy" ? exit - entry : entry - exit) * GUEST_LOT * CONTRACT[s]);

export function liveOf(b: GuestBoard, now: number): AiLiveState {
  const symbol = symbolOf(b.activeInstrument) ?? "XAUUSD";
  const a = b.autopilot;
  if (a.phase === "off") return { state: "standby", symbol, note: "AI sedang tidak berjalan", progress: 0 };
  if (a.running) return { state: "analyzing", symbol, note: symbol, task: "" };
  const state = a.guarding ? "guard" : "monitoring";
  const [from, to] = [Date.parse(a.lastCycleAt ?? ""), Date.parse(a.nextCycleAt ?? "")];
  if (!Number.isFinite(to)) return { state, symbol, note: symbol, progress: 0 };
  const left = Math.max(0, Math.ceil((to - now) / 1000));
  const countdown = [Math.floor(left / 60), left % 60].map((n) => String(n).padStart(2, "0")).join(":");
  return {
    state,
    symbol,
    note: `Analisa berikutnya ${countdown}`,
    countdown,
    progress: to > from ? Math.max(0, Math.min(100, ((now - from) / (to - from)) * 100)) : 0,
  };
}
