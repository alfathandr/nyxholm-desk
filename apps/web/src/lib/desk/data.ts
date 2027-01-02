"use client";

import { QueryClient, useQueries, useQuery, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { groupOf } from "@/components/ui/bot-id";
import type { BotId, Candle, Symbol4 } from "@/components/ui/types";
import { accountsApi } from "@/lib/api/accounts";
import { botsApi } from "@/lib/api/bots";
import { ApiError } from "@/lib/api/http";
import { autopilotApi, tradingApi } from "@/lib/api/trading";
import type { TradingAutopilotState } from "@/lib/api/types/autopilot";
import type { BotChartActivity, PythonBotId } from "@/lib/api/types/bots";
import type { TradingHistoryItem, TradingTimeframe } from "@/lib/api/types/trading";
import type { TradingQuote } from "@/lib/api/types/trading";
import { price, toNumber } from "@/lib/format";
import { useAdmin } from "@/lib/session";
import { historyFrom } from "./account";
import { digitsOf, isDemo, quoteOf, spreadText, SYMBOL_NAME, SYMBOLS, symbolOf, type Desk } from "./base";
import { keys } from "./keys";
import { nameClosed, nameOpen, type OwnerSource } from "./owners";
import { useLink, useLiveBars, useLiveQuote, useLiveQuotes } from "./link";
import { shareTimeframe, type ClosedOrder } from "./share";
import { basisOf, CHECK_EVERY, nextCheck, signalBody, signalOf, type Basis, type Signal } from "./signal";
import { barsOf, candlesOf, dayStats, rangeText, withLive, withPrice, type InstrumentView } from "./market";

export const makeClient = () =>
  new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 2000,
        /* Penolakan 4xx tidak berubah dengan diulang. */
        retry: (n, e) => !(e instanceof ApiError && e.status >= 400 && e.status < 500) && n < 2,
        retryDelay: (n) => 1000 * 2 ** n,
      },
    },
  });

/** Selama WebSocket terbuka, REST hanya menjadi pemeriksaan berkala. */
const useBeat = (open: number, closed: number) => (useLink().socket === "open" ? open : closed);

const statusQuery = {
  queryKey: keys.status,
  queryFn: ({ signal }: { signal: AbortSignal }) => tradingApi.status(signal),
} as const;

export const useStatus = () => useQuery({ ...statusQuery, refetchInterval: useBeat(15_000, 5000) });
const useHasAccount = () =>
  useQuery({ ...statusQuery, refetchInterval: useBeat(15_000, 5000), select: (d) => d.mode !== "none" }).data ?? true;
/** Tanpa akun Exness tidak ada saldo untuk ditanyakan, dan server menolaknya. */
export const useAccount = () =>
  useQuery({
    enabled: useHasAccount(),
    queryKey: keys.account,
    queryFn: ({ signal }) => tradingApi.account(signal),
    refetchInterval: useBeat(15_000, 5000),
  });
export const usePositions = (background = false) =>
  useQuery({
    refetchIntervalInBackground: background,
    queryKey: keys.positions,
    queryFn: async ({ signal }) => {
      const r = await tradingApi.positions(signal);
      return { ...r, items: await nameOpen(r.items, signal) };
    },
    refetchInterval: useBeat(20_000, 5000),
  });
export const useOrders = () =>
  useQuery({ queryKey: keys.orders, queryFn: ({ signal }) => tradingApi.orders(signal), refetchInterval: useBeat(60_000, 5000) });
/** AI Autopilot hanya untuk admin. Untuk pengguna lain datanya null, tanpa bertanya ke server. */
export const useAutopilot = () => {
  const admin = useAdmin();
  const beat = useBeat(15_000, 5000);
  return useQuery({
    queryKey: keys.autopilot,
    queryFn: ({ signal }): Promise<TradingAutopilotState | null> => (admin ? autopilotApi.state(50, signal) : Promise.resolve(null)),
    refetchInterval: admin ? beat : false,
  });
};
export const useBots = () =>
  useQuery({ queryKey: keys.bots, queryFn: ({ signal }) => botsApi.overview(signal), refetchInterval: useBeat(10_000, 5000) });

const PYTHON = new Set<BotId>(["mm_hunter", "trend_runner", "custom"]);
const PAGE = 100;
const PAGES = 10;
export interface History {
  items: TradingHistoryItem[];
  /** Riwayat lebih panjang daripada yang dimuat, jadi angka periode terpanjang tidak lengkap. */
  truncated: boolean;
}
export async function loadHistory(page: typeof tradingApi.history, bots: OwnerSource, signal: AbortSignal): Promise<History> {
  const from = historyFrom();
  const items: TradingHistoryItem[] = [];
  let cursor: string | undefined;
  for (let i = 0; i < PAGES; i++) {
    const r = await page({ limit: PAGE, ...(cursor ? { cursor } : {}) }, signal);
    items.push(...r.items);
    const oldest = r.items[r.items.length - 1];
    if (!r.nextCursor || r.nextCursor === cursor || !oldest || Date.parse(oldest.timestamp) < from)
      return { items: await nameClosed(items, signal, bots), truncated: false };
    cursor = r.nextCursor;
  }
  return { items: await nameClosed(items, signal, bots), truncated: true };
}
export const useHistory = () =>
  useQuery({
    queryKey: keys.history,
    refetchInterval: 30_000,
    queryFn: ({ signal }) => loadHistory(tradingApi.history, botsApi, signal),
  });

export const usePastOrders = () =>
  useQuery({ queryKey: keys.pastOrders, queryFn: ({ signal }) => tradingApi.pastOrders({ limit: 50 }, signal), refetchInterval: 30_000 });
export const useConditions = (s: Symbol4) =>
  useQuery({ queryKey: keys.conditions(s), queryFn: ({ signal }) => tradingApi.conditions(s, signal), staleTime: 60_000, refetchInterval: 300_000, retry: false });
/** Alarm berbunyi di server. `background`: tetap diperiksa saat tab tidak terlihat, untuk notifikasi. */
export const useAlarms = (background = false) =>
  useQuery({
    enabled: useHasAccount(),
    queryKey: keys.alarms,
    queryFn: ({ signal }) => tradingApi.alarms(signal),
    refetchInterval: 5000,
    refetchIntervalInBackground: background,
  });
/** Uji data lampau berjalan di server. Selama berjalan, kemajuannya ditanyakan setiap detik. */
export const useReplay = (bot: PythonBotId) =>
  useQuery({
    queryKey: keys.replay(bot),
    queryFn: ({ signal }) => botsApi.replay(bot, signal),
    refetchInterval: (q) => (q.state.data?.running ? 1000 : false),
  });
export const useSignalReport = () =>
  useQuery({
    queryKey: keys.signalReport,
    queryFn: ({ signal }) => botsApi.signalReport(signal),
    refetchInterval: (q) => (q.state.data?.running ? 1000 : false),
  });

export const useLimits = () =>
  useQuery({ queryKey: keys.limits, queryFn: ({ signal }) => tradingApi.riskLimits(signal), refetchInterval: 60_000 });
export const useBotConfig = (bot: PythonBotId) =>
  useQuery({ queryKey: keys.botConfig(bot), queryFn: ({ signal }) => botsApi.config(bot, signal) });
/** Hanya diminta oleh pengguna yang boleh mengimpor bot. */
export const useCustomBots = (enabled: boolean) =>
  useQuery({ queryKey: keys.customBots, queryFn: ({ signal }) => botsApi.custom(signal), refetchInterval: 30_000, enabled });
/** Dimuat lebih dulu, karena salinan ke papan klip harus terjadi tepat saat tombol ditekan. */
export const useBotGuide = (enabled: boolean) =>
  useQuery({ queryKey: keys.botGuide, queryFn: ({ signal }) => botsApi.guide(signal), staleTime: Infinity, enabled });
export const useSpecs = () =>
  useQuery({ queryKey: keys.specs, queryFn: ({ signal }) => tradingApi.specs(signal), refetchInterval: 60_000 });
export const useExposure = () =>
  useQuery({ queryKey: keys.exposure, queryFn: ({ signal }) => botsApi.exposure(signal), refetchInterval: 15_000 });
export const useAccounts = () =>
  useQuery({ queryKey: keys.accounts, queryFn: ({ signal }) => accountsApi.list(signal), refetchInterval: 60_000 });
export const useEvents = (enabled: boolean) =>
  useQuery({ queryKey: keys.events, queryFn: ({ signal }) => tradingApi.events({ limit: 30 }, signal), enabled });
/** Tanpa `bot`, semua bot sekaligus. */
export const useAudit = (bot?: string, enabled = true) =>
  useQuery({
    queryKey: keys.audit(bot ?? "semua"),
    queryFn: ({ signal }) => botsApi.audit({ limit: 60, ...(bot ? { botId: bot } : {}) }, signal),
    refetchInterval: 15_000,
    enabled,
  });
export const useBook = (symbol: Symbol4, enabled: boolean) =>
  useQuery({
    queryKey: keys.book(symbol),
    queryFn: ({ signal }) => tradingApi.orderBook(20, signal),
    refetchInterval: 3000,
    enabled,
  });

export const useActiveSymbol = (): Symbol4 | null =>
  useQuery({
    ...statusQuery,
    refetchInterval: useBeat(15_000, 5000),
    select: (d) => symbolOf(d.instrument),
  }).data ?? null;

/** Data dasar untuk semua hitungan uang dan digit. */
export function useDesk(): Desk {
  const specs = useSpecs().data?.items;
  const account = useAccount().data;
  const demo = isDemo(useAccounts().data);
  return useMemo(() => ({ specs: specs ?? [], account, demo }), [specs, account, demo]);
}

const activityQuery = (s: Symbol4, beat: number) => ({
  queryKey: keys.activity(s),
  queryFn: ({ signal }: { signal: AbortSignal }) => botsApi.chartActivity(s, signal),
  refetchInterval: beat,
});
export const useActivity = (s: Symbol4) => useQuery(activityQuery(s, useBeat(15_000, 5000)));
export function useActivities(symbols: Symbol4[]): Partial<Record<Symbol4, BotChartActivity>> {
  const beat = useBeat(15_000, 5000);
  const list = SYMBOLS.filter((s) => symbols.includes(s));
  return useQueries({
    queries: list.map((s) => activityQuery(s, beat)),
    combine: (r) =>
      Object.fromEntries(list.flatMap((s, i) => (r[i]?.data ? [[s, r[i].data]] : []))) as Partial<
        Record<Symbol4, BotChartActivity>
      >,
  });
}

/** Harga dan ringkasan hari ini untuk semua instrumen. Tidak mengubah instrumen aktif. */
type Watch = Awaited<ReturnType<typeof botsApi.watchChart>> | null | undefined;
type Status = ReturnType<typeof useStatus>["data"];

const watchQuery = (s: Symbol4, active: Symbol4 | null | undefined) => ({
  queryKey: keys.watch(s, "H1"),
  queryFn: ({ signal }: { signal: AbortSignal }) => botsApi.watchChart({ instrument: s, timeframe: "H1", count: 48 }, signal),
  refetchInterval: s === active ? 60_000 : 15_000,
});
/* null berarti sudah dicoba dan gagal, undefined berarti belum dijawab. */
const answered = (q: { data?: Awaited<ReturnType<typeof botsApi.watchChart>>; errorUpdateCount: number }): Watch =>
  q.data ?? (q.errorUpdateCount ? null : undefined);

function viewOf(symbol: Symbol4, seen: Watch, lq: TradingQuote | null | undefined, status: Status, desk: Desk): InstrumentView {
  const w = seen ?? undefined;
  const isActive = symbol === symbolOf(status?.instrument);
  const q = lq
    ? quoteOf(lq)
    : isActive
      ? quoteOf(status?.quote)
      : w?.quote
        ? { bid: w.quote.bid, ask: w.quote.ask }
        : null;
  const h1 = barsOf(w);
  const last = q?.bid ?? h1[h1.length - 1]?.c ?? null;
  const digits = digitsOf(desk, symbol, lq?.bid ?? (isActive ? status?.quote?.bid : last));
  const day = dayStats(h1, last);
  const hours = desk.specs.find((x) => symbolOf(x.instrument) === symbol)?.marketHours;
  return {
    symbol,
    name: SYMBOL_NAME[symbol],
    digits,
    quote: q,
    last,
    price: price(last, digits),
    spread: lq?.spreadPrice
      ? price(lq.spreadPrice, digits)
      : isActive && status?.quote?.spreadPrice
        ? price(status.quote.spreadPrice, digits)
        : spreadText(q, digits),
    day,
    low: rangeText(day.low, digits),
    high: rangeText(day.high, digits),
    closed: isActive && status?.marketHours ? !status.marketHours.isOpen : hours?.isOpen === false,
    active: isActive,
    loading: last === null && seen === undefined,
  };
}

export function useInstruments(): InstrumentView[] {
  const status = useStatus().data;
  const active = symbolOf(status?.instrument);
  const desk = useDesk();
  const live = useLiveQuotes();
  const watch = useQueries({
    queries: SYMBOLS.map((s) => watchQuery(s, active)),
    combine: (r) => r.map(answered),
  });
  return useMemo(
    () => SYMBOLS.map((symbol, i) => viewOf(symbol, watch[i], live[symbol], status, desk)),
    [watch, status, desk, live],
  );
}

/** Satu instrumen saja. Komponen yang memakainya tidak digambar ulang oleh tick instrumen lain. */
export function useInstrument(symbol: Symbol4): InstrumentView {
  const status = useStatus().data;
  const desk = useDesk();
  const live = useLiveQuote(symbol);
  const watch = answered(useQuery(watchQuery(symbol, symbolOf(status?.instrument))));
  return useMemo(() => viewOf(symbol, watch, live, status, desk), [symbol, watch, live, status, desk]);
}

export interface ChartData {
  candles: Candle[];
  query: Pick<UseQueryResult, "data" | "isError" | "error" | "errorUpdateCount" | "dataUpdatedAt" | "refetch" | "isFetching">;
  /** Hanya untuk instrumen aktif. */
  full: Awaited<ReturnType<typeof tradingApi.candles>> | undefined;
  empty: string | null;
}
const COUNT = 300;
/** Candle instrumen aktif membawa volume dan analisa. Instrumen lain hanya dibaca lewat `watch-chart`. */
/** `background`: tetap diperbarui saat tab tidak terlihat, untuk notifikasi. */
export function useChart(symbol: Symbol4, tf: TradingTimeframe, count = COUNT, background = false): ChartData {
  const state = useStatus();
  const status = state.data;
  const active = symbolOf(status?.instrument);
  const own = symbol === active;
  const live = useLiveQuote(symbol);
  const full = useQuery({
    queryKey: keys.candles(symbol, tf),
    queryFn: ({ signal }) => tradingApi.candles({ timeframe: tf, count: COUNT }, signal),
    refetchInterval: 15_000,
    refetchIntervalInBackground: background,
    enabled: own,
  });
  const watch = useQuery({
    queryKey: [...keys.watch(symbol, tf), count],
    queryFn: ({ signal }) => botsApi.watchChart({ instrument: symbol, timeframe: tf, count }, signal),
    refetchInterval: live ? 15_000 : 5000,
    refetchIntervalInBackground: background,
    enabled: active !== null && !own,
  });
  /* Setelah instrumen aktif diganti di tempat lain, jawaban lama bisa milik instrumen sebelumnya. */
  const mine = own && symbolOf(full.data?.instrument) === symbol ? full.data : undefined;
  const base = useMemo(() => (own ? candlesOf(mine) : barsOf(watch.data)), [own, mine, watch.data]);
  const bid = live ? toNumber(live.bid) : own ? toNumber(status?.quote?.bid) : (watch.data?.quote?.bid ?? null);
  const at = live
    ? Date.parse(live.sourceTimestamp ?? "") / 1000
    : own
      ? Date.parse(status?.quote?.sourceTimestamp ?? "") / 1000
      : (watch.data?.quote?.at ?? 0);
  const bars = useLiveBars(symbol, tf);
  const candles = useMemo(
    () => withPrice(withLive(base, bars, tf), bid, Number.isFinite(at) ? at : 0, tf),
    [base, bars, bid, at, tf],
  );
  return {
    candles,
    full: mine,
    /* Sebelum status dijawab, belum diketahui harus membaca dari endpoint yang mana. */
    query: active === null ? state : own ? full : watch,
    empty:
      status?.marketFeedSource === "disconnected"
        ? "Sumber harga belum tersambung di server."
        : !own && watch.data && !watch.data.available
          ? "Belum ada candle untuk instrumen ini."
          : null,
  };
}

/** Bot yang strateginya dipakai rekomendasi entry. Setelannya selalu dibaca server, tidak ada angka strategi di sini. */
const SIGNAL_BOT: PythonBotId = "mm_hunter";
/**
 * Sinyal terakhir strategi bot, tanpa melihat apakah botnya menyala, dijeda, atau cooldown. Dihitung server sekali setiap
 * candle M5 tutup, dan saat setelan botnya berubah.
 */
export function useSignal(view: InstrumentView, enabled: boolean, background = false) {
  const client = useQueryClient();
  const bots = useBots().data;
  const revision = bots?.items.find((b) => b.botId === SIGNAL_BOT)?.configRevision ?? null;
  const key = keys.signal(view.symbol, revision);
  const { quote, digits, closed } = view;
  return useQuery({
    queryKey: key,
    queryFn: async ({ signal }): Promise<{ basis: Basis; signal: Signal | null }> => {
      const spread = quote ? Number(Math.max(quote.ask - quote.bid, 10 ** -digits).toFixed(digits)) : null;
      const basis = basisOf(client.getQueryData(key), spread, Date.now() / 1000);
      return { basis, signal: signalOf(await botsApi.backtest(SIGNAL_BOT, signalBody(view.symbol, basis), signal)) };
    },
    enabled: enabled && !!bots,
    refetchIntervalInBackground: background,
    staleTime: CHECK_EVERY,
    retry: false,
    refetchInterval: (q) =>
      closed ? false : Math.max(1000, nextCheck(Math.max(q.state.dataUpdatedAt, q.state.errorUpdatedAt)) - Date.now()),
  });
}

/**
 * Bar untuk gambar order, dibaca sekali. Null selama memuat. Daftar kosong bila tidak bisa diambil,
 * dan gambarnya memakai harga entry dan harga terakhir saja.
 */
export function useShareBars(symbol: Symbol4 | undefined, openedAt: number | null, enabled = true): Candle[] | null {
  const [now] = useState(() => Date.now());
  const known = symbol !== undefined && openedAt !== null && Number.isFinite(openedAt);
  const tf = shareTimeframe(openedAt ?? now, now);
  const q = useQuery({
    queryKey: keys.line(symbol ?? "XAUUSD", tf),
    queryFn: ({ signal }) => botsApi.watchChart({ instrument: symbol!, timeframe: tf, count: 500 }, signal),
    enabled: enabled && known,
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
  });
  return useMemo(() => {
    if (!enabled || !symbol) return null;
    if (!known) return [];
    return q.data ? barsOf(q.data) : q.isFetching ? null : [];
  }, [enabled, symbol, known, q.data, q.isFetching]);
}
/** Catatan trade bot Python yang menutup order ini. AI dan order manual tidak punya catatan seperti ini. */
export function useShareTrade(o: ClosedOrder | null) {
  const position = o?.item.positionId;
  const python = !!o && !!position && PYTHON.has(groupOf(o.bot));
  const q = useQuery({
    queryKey: keys.trade(position ?? ""),
    queryFn: ({ signal }) =>
      botsApi.trades(
        {
          botId: o!.bot,
          since: new Date(o!.closedAt - 5 * 60_000).toISOString(),
          until: new Date(o!.closedAt + 86_400_000).toISOString(),
          limit: 500,
        },
        signal,
      ),
    enabled: python,
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
  });
  return { trade: q.data?.items.find((t) => t.positionId === position), ready: !!o && (!python || !q.isFetching) };
}
