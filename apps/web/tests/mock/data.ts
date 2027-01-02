/** Data contoh untuk mock API. Angkanya mengikuti contoh di docs/desain/ui/data.js. Tidak dipakai aplikasi. */
import { randomUUID } from "node:crypto";
import type { ExnessAccount } from "../../src/lib/api/types/accounts.ts";
import type { TradingAutopilotState } from "../../src/lib/api/types/autopilot.ts";
import type { GuestBoard, GuestDecision, PublicActivity, PublicSignal } from "../../src/lib/api/public.ts";
import type {
  BacktestResult,
  BotAuditItem,
  BotChartActivity,
  BotConfig,
  BotDefinition,
  BotExposure,
  BotRisk,
  BotSummary,
  BotTrade,
  CustomBot,
  PythonBotId,
  ReplayRecord,
  ReplayResult,
  SignalReport,
  TestPeriods,
  TestStats,
} from "../../src/lib/api/types/bots.ts";
import type { DeskEvent, InstrumentSpec, TradingOrderBookResponse } from "../../src/lib/api/types/market.ts";
import type {
  ExnessAccountInfo,
  InstrumentConditions,
  TradingAccount,
  TradingCandlesWithStructures,
  TradingHistoryItem,
  TradingOrder,
  TradingPastOrder,
  TradingPosition,
  TradingQuote,
  TradingRiskLimits,
  TradingTimeframe,
} from "../../src/lib/api/types/trading.ts";

export const SYMBOLS = ["XAUUSD", "BTCUSD", "ETHUSD", "EURUSD", "XAGUSD", "GBPUSD", "USDJPY"] as const;
export type Sym = (typeof SYMBOLS)[number];
export const isSym = (s: unknown): s is Sym => (SYMBOLS as readonly unknown[]).includes(s);

export const MARKET: Record<Sym, { last: number; digits: number; half: number; k: number; flip: boolean; contract: number }> = {
  XAUUSD: { last: 4482.15, digits: 2, half: 0.09, k: 1, flip: false, contract: 100 },
  BTCUSD: { last: 96420.5, digits: 2, half: 6.2, k: 20, flip: true, contract: 1 },
  ETHUSD: { last: 3150.22, digits: 2, half: 0.52, k: 1.1, flip: false, contract: 1 },
  EURUSD: { last: 1.08425, digits: 5, half: 0.00004, k: 0.00006, flip: false, contract: 100000 },
  XAGUSD: { last: 42.615, digits: 3, half: 0.012, k: 0.04, flip: false, contract: 5000 },
  GBPUSD: { last: 1.27138, digits: 5, half: 0.00005, k: 0.00007, flip: true, contract: 100000 },
  USDJPY: { last: 157.032, digits: 3, half: 0.006, k: 0.009, flip: false, contract: 100000 },
};
const SECONDS: Record<TradingTimeframe, number> = { M1: 60, M5: 300, M15: 900, H1: 3600, H4: 14400 };
const NAMES = {
  ai_autopilot: "AI Autopilot",
  mm_hunter: "MM Hunter",
  trend_runner: "Trend Runner",
  manual: "Manual",
} as const;
type Bot = keyof typeof NAMES;

const iso = (ms: number) => new Date(ms).toISOString();
const ago = (min: number) => iso(Date.now() - min * 60_000);

/** Jalan acak dengan benih tetap, jadi bentuk grafiknya selalu sama. Hanya waktunya yang mengikuti jam sekarang. */
export function bars(sym: Sym, tf: TradingTimeframe, count: number) {
  const m = MARKET[sym];
  const scale = m.k * Math.sqrt(SECONDS[tf] / 300);
  let seed = 7;
  const r = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  let x = 0;
  const raw = Array.from({ length: count }, (_, i) => {
    const p = i / count;
    const drift = p < 0.3 ? -0.05 : p < 0.55 ? 0.14 : p < 0.7 ? -0.07 : 0.1;
    const o = x;
    const c = o + (r() - 0.5 + drift) * 3.4;
    const h = Math.max(o, c) + r() * 1.7;
    const l = Math.min(o, c) - r() * 1.7;
    x = c;
    return { o, c, h, l, v: Math.round(200 + r() * 800) };
  });
  const s = m.flip ? -scale : scale;
  const at = (v: number) => m.last + (v - x) * s;
  const now = Math.floor(Date.now() / 1000 / SECONDS[tf]) * SECONDS[tf];
  return raw.map((b, i) => ({
    time: now - (count - 1 - i) * SECONDS[tf],
    open: at(b.o),
    close: at(b.c),
    high: Math.max(at(b.h), at(b.l)),
    low: Math.min(at(b.h), at(b.l)),
    volume: b.v,
  }));
}

export function candles(sym: Sym, tf: TradingTimeframe, count: number): TradingCandlesWithStructures {
  const { last, digits, k } = MARKET[sym];
  const f = (d: number) => (last + d * k).toFixed(digits);
  const n = (d: number) => Number(f(d));
  const list = bars(sym, tf, count);
  const time = (back: number) => list[Math.max(0, list.length - back)]!.time;
  const level = (kind: string, side: "bsl" | "ssl", d: number, label: string, swept = false) =>
    ({
      kind,
      side,
      price: n(d),
      zoneLow: n(d - 0.4),
      zoneHigh: n(d + 0.4),
      status: swept ? "swept_rejected" : "untested",
      label,
    }) as const;
  return {
    instrument: sym,
    timeframe: tf,
    source: "simulated_fallback",
    items: list.map((b) => ({
      time: b.time,
      open: b.open.toFixed(digits),
      high: b.high.toFixed(digits),
      low: b.low.toFixed(digits),
      close: b.close.toFixed(digits),
      volume: String(b.volume),
    })),
    dailyPivot: {
      sourceDay: iso(Date.now() - 86_400_000).slice(0, 10),
      p: f(-23.95),
      r1: f(-9.55),
      r2: f(-1.15),
      r3: f(12.35),
      s1: f(-38.45),
      s2: f(-46.55),
      s3: f(-60.95),
    },
    economicCalendar: {
      status: "fresh",
      events: [
        { source: "BLS", name: "Consumer Price Index", time: Math.floor(Date.now() / 1000) + 5 * 3600 },
        { source: "Fed", name: "FOMC Minutes", time: Math.floor(Date.now() / 1000) + 29 * 3600 },
      ],
    },
    structures: {
      fvgs: [{ side: "bullish", low: n(-15.65), high: n(-13.15), midpoint: n(-14.4), formedAt: time(22), status: "fresh" }],
      liquidityZones: [
        level("eqh", "bsl", 5.25, "EQH"),
        level("eql", "ssl", -16.85, "EQL", true),
        level("pdh", "bsl", 8.45, "PDH"),
        level("pdl", "ssl", -45.95, "PDL"),
        level("asia_high", "bsl", -22.25, "Asia High", true),
        level("london_low", "ssl", -33.05, "London Low"),
      ],
      patternMarkers: [
        { time: time(24), price: n(-24), kind: "bullish_sweep", side: "buy", label: "Sweep Low" },
        { time: time(10), price: n(-7), kind: "tweezer_top", side: "sell", label: "Tweezer Top" },
      ],
      volumeProfile: {
        poc: n(-5.95),
        vah: n(-2.05),
        val: n(-18.35),
        prevDayPoc: n(-24.65),
        prevDayPocNaked: true,
        pricePosition: "above_vah",
        distanceFromPocUsd: 5.95 * k,
        valueAreaWidthUsd: 16.3 * k,
        pocVolumeSharePct: 8.4,
        sourceDay: iso(Date.now()).slice(0, 10),
      },
      marketContext: {
        h1Trend: "bullish",
        m15Trend: "bullish",
        ownTrend: "bullish",
        adx: 24.5,
        rvol: 1.35,
        volumeState: "high",
        session: "LONDON_NY_OVERLAP",
        regime: "trending_bull",
      },
    },
  };
}

export function quote(sym: Sym, price: number, observedAt: number, maxAgeMs: number): TradingQuote {
  const { digits, half, contract } = MARKET[sym];
  const age = Date.now() - observedAt;
  const spread = (half * 2).toFixed(digits);
  return {
    instrument: sym,
    bid: (price - half).toFixed(digits),
    ask: (price + half).toFixed(digits),
    spreadUsd: spread,
    spreadPrice: spread,
    spreadCostUsd: ((half * 2 * contract * 0.01) / (sym === "USDJPY" ? price : 1)).toFixed(4),
    spreadCostLot: "0.01",
    spreadPoints: (half * 2 * 10 ** digits).toFixed(0),
    sourceTimestamp: iso(observedAt),
    observedAt: iso(observedAt),
    ageMs: age,
    isStale: age > maxAgeMs,
  };
}

export const account = (): TradingAccount => ({
  mode: "real",
  accountType: "raw_spread",
  currency: "USD",
  accountUnitsPerUsd: "1",
  contractSize: "100",
  leverage: 500,
  balance: "10173.72",
  equity: "10184.20",
  usedMargin: "19.85",
  freeMargin: "10164.35",
  marginLevelPct: "51305.79",
  floatingPnl: "10.48",
  realizedPnlToday: "173.72",
  dailyDrawdownPct: "0.13",
  dailyProfitPct: "1.84",
  marginCallLevelPct: "30",
  stopOutLevelPct: "0",
  openPositionsCount: 2,
  revision: 1,
  updatedAt: iso(Date.now()),
});

export const positions = (): TradingPosition[] => [
  {
    id: "5001",
    mode: "real",
    instrument: "XAUUSD",
    side: "buy",
    volume: "0.02",
    openPrice: "4478.95",
    currentPrice: "4482.06",
    stopLoss: "4471.20",
    takeProfit: "4498.00",
    floatingPnl: "6.40",
    commission: "-0.14",
    swap: "0.00",
    usedMargin: "17.92",
    sltpOrderId: "sltp-5001",
    openedAt: ago(12),
    origin: null,
    botId: "mm_hunter",
    botName: NAMES.mm_hunter,
  },
  {
    id: "5002",
    mode: "real",
    instrument: "BTCUSD",
    side: "sell",
    volume: "0.01",
    openPrice: "96828.50",
    currentPrice: "96420.50",
    stopLoss: "96828.50",
    takeProfit: "95200.00",
    floatingPnl: "4.08",
    commission: "-0.04",
    swap: "0.00",
    usedMargin: "1.93",
    sltpOrderId: "sltp-5002",
    openedAt: ago(60),
    origin: null,
    botId: "trend_runner",
    botName: NAMES.trend_runner,
  },
];
export const orders = (): TradingOrder[] => [
  {
    id: "7001",
    mode: "real",
    instrument: "BTCUSD",
    orderType: "limit",
    state: "placed",
    side: "sell",
    volume: "0.01",
    price: "97400.00",
    stopLoss: "97900.00",
    takeProfit: "95800.00",
    createdAt: ago(35),
  },
];

type Closed = [
  sym: Sym,
  bot: Bot,
  side: "buy" | "sell",
  lot: string,
  entry: string,
  exit: string,
  reason: TradingHistoryItem["exitReason"],
  pnl: string,
  min: number,
];
const CLOSED: Closed[] = [
  ["XAUUSD", "ai_autopilot", "buy", "0.02", "4461.30", "4474.80", "TP_HIT", "27.00", 73],
  ["XAUUSD", "mm_hunter", "sell", "0.01", "4470.10", "4474.20", "SL_HIT", "-4.10", 90],
  ["BTCUSD", "trend_runner", "sell", "0.01", "97240.00", "96905.00", "SL_PLUS_HIT", "3.35", 235],
  ["XAUUSD", "mm_hunter", "buy", "0.02", "4442.60", "4442.70", "BE_HIT", "0.20", 307],
];
export const history = (): TradingHistoryItem[] =>
  CLOSED.map(([instrument, bot, side, volume, entryPrice, exitPrice, exitReason, netPnl, min], i) => ({
    id: `h${i + 1}`,
    mode: "real",
    kind: exitReason === "TP_HIT" ? "tp" : "sl",
    positionId: `49${i}0`,
    instrument,
    side: side === "buy" ? "sell" : "buy",
    direction: side,
    volume,
    entryPrice,
    exitPrice,
    commission: "0.00",
    swap: "0.00",
    netPnl,
    exitReason: exitReason ?? null,
    timestamp: ago(min),
    positionOrigin: bot === "ai_autopilot" ? "AI_AUTOPILOT" : null,
    botId: bot,
    botName: NAMES[bot],
  }));

export const botTrades = (): BotTrade[] =>
  CLOSED.flatMap(([instrument, bot, side, lot, entry, exit, reason, pnl, min], i) => {
    if (bot === "ai_autopilot" || bot === "manual") return [];
    const e = Number(entry);
    const sl = { XAUUSD: side === "buy" ? e - 7.8 : e + 4.1, BTCUSD: e + 510, ETHUSD: e, EURUSD: e, XAGUSD: e, GBPUSD: e, USDJPY: e }[instrument];
    return [
      {
        id: `bt${i}`,
        positionId: `49${i}0`,
        botId: bot,
        botName: NAMES[bot],
        instrument,
        mode: "live" as const,
        side,
        volume: Number(lot),
        entryPrice: e,
        exitPrice: Number(exit),
        initialSl: sl,
        finalSl: Number(exit),
        initialTp: null,
        finalTp: null,
        slState: null,
        durationSeconds: 1260 + i * 600,
        netPnlUsd: Number(pnl),
        contractSize: MARKET[instrument].contract,
        exitReason: reason ?? "UNKNOWN",
        openedAt: ago(min + 21 + i * 10),
        closedAt: ago(min),
      },
    ];
  });

const nameOf = (id: string) => (NAMES as Record<string, string>)[id] ?? id;
export const bot = (id: PythonBotId, over: Partial<BotSummary>): BotSummary => ({
  botId: id,
  botName: nameOf(id),
  enabled: true,
  executionMode: "live",
  status: "SCANNING",
  paused: false,
  activeInstruments: ["XAUUSD"],
  openPositionsCount: 0,
  todayRealizedPnlUsd: 0,
  todayFloatingPnlUsd: 0,
  todayTrades: 0,
  monthRealizedPnlUsd: 0,
  monthTrades: 0,
  monthStartAtWib: `${iso(Date.now()).slice(0, 7)}-01 00:00:00 WIB`,
  winRateToday: null,
  consecutiveLosses: 0,
  cooldownUntil: null,
  dailyHalted: false,
  configRevision: 3,
  lastCycleAt: ago(0),
  lastSignalSummary: null,
  lastError: null,
  aiAutopilot: { enabled: false, blockedBy: null, lastError: null, watching: 0 },
  ...over,
});
export const bots = (): BotSummary[] => [
  bot("mm_hunter", {
    status: "IN_POSITION",
    openPositionsCount: 1,
    todayRealizedPnlUsd: 54.8,
    todayFloatingPnlUsd: 6.4,
    todayTrades: 6,
    winRateToday: 0.67,
    monthRealizedPnlUsd: 412.35,
    monthTrades: 58,
  }),
  bot("trend_runner", {
    status: "IN_POSITION",
    activeInstruments: ["BTCUSD", "ETHUSD"],
    openPositionsCount: 1,
    todayRealizedPnlUsd: 35.32,
    todayFloatingPnlUsd: 4.08,
    todayTrades: 2,
    winRateToday: 1,
    monthRealizedPnlUsd: 205.7,
    monthTrades: 19,
    aiAutopilot: { enabled: true, blockedBy: null, lastError: null, watching: 1 },
  }),
];

export function chartActivity(sym: Sym, open: TradingPosition[]): BotChartActivity {
  const plan = {
    XAUUSD: [
      { kind: "be" as const, price: 4486.7, newStopLoss: 4479, closeVolume: null, done: false, estimated: false },
      { kind: "trail" as const, price: 4490.6, newStopLoss: 4484.8, closeVolume: null, done: false, estimated: true },
    ],
    BTCUSD: [
      { kind: "be" as const, price: 96420.6, newStopLoss: 96828.5, closeVolume: null, done: true, estimated: false },
      { kind: "partial" as const, price: 96010, newStopLoss: null, closeVolume: 0.005, done: false, estimated: false },
    ],
    ETHUSD: [],
    EURUSD: [],
    XAGUSD: [],
    GBPUSD: [],
    USDJPY: [],
  }[sym];
  const mine = open.filter((p) => p.instrument === sym && p.botId && p.botId !== "manual" && p.botId !== "ai_autopilot");
  return {
    instrument: sym,
    exitPlans: {},
    markers: mine.map((p) => ({
      id: `m${p.id}`,
      botId: p.botId!,
      botName: p.botName!,
      kind: "entry",
      side: p.side,
      price: p.openPrice,
      time: p.openedAt,
      positionId: p.id,
    })),
    positions: mine.map((p) => ({
      positionId: p.id,
      botId: p.botId!,
      botName: p.botName!,
      side: p.side,
      volume: p.volume,
      openPrice: p.openPrice,
      stopLoss: p.stopLoss ?? null,
      takeProfit: p.takeProfit ?? null,
      slState: p.stopLoss === p.openPrice ? "be_plus" : "initial",
      pyramidLayer: null,
      floatingPnlUsd: Number(p.floatingPnl),
      rMultiple: sym === "XAUUSD" ? 0.41 : 0.8,
      openedAt: p.openedAt,
      exitPlan: plan,
    })),
  };
}

export const autopilot = (): TradingAutopilotState => ({
  config: {
    enabled: true,
    intervalSeconds: 60,
    activePositionIntervalSeconds: 15,
    alignToCandleClose: false,
    allowOpenPosition: true,
    allowModifySltp: true,
    allowClosePosition: true,
    allowPendingOrders: false,
    strategyPrompt: "",
  },
  phase: "active",
  dailyLossUsd: "12.80",
  dailyLossLimitReached: false,
  running: false,
  haltActive: false,
  activeGuardMode: false,
  effectiveIntervalSeconds: 60,
  currentActivity: null,
  cyclesCount: 248,
  actionsExecutedCount: 5,
  lastCycleAt: ago(0.5),
  nextCycleAt: iso(Date.now() + 30_000),
  lastStatus: "ok",
  lastSummary: "Tunggu uji ulang 4.478 sebelum entry.",
  lastError: null,
  aiHealth: { status: "ok", engineType: "hermes", modelName: "Hermes", checkedAt: ago(0.5) },
  recentLogs: [
    {
      id: "c248",
      cycleNumber: 248,
      mode: "real",
      providerLabel: "Hermes",
      status: "ok",
      priceBid: "4482.06",
      priceAsk: "4482.24",
      analysis:
        "Kondisi pasar: M5 bullish, harga di atas EMA 20 dan POC 4.476,20.\nStatus posisi: Tidak ada posisi AI di XAUUSD. MM Hunter memegang Buy 0,02 lot.\nKeputusan: Tunggu uji ulang 4.478 sebelum entry. R:R di harga sekarang hanya 1,1.",
      actions: [],
      receipts: [],
      planVisuals: [
        { side: "buy", priority: "primary", kind: "pullback_bounce", zoneLow: 4477.2, zoneHigh: 4478.6, sl: 4471.2, tp: 4494.2 },
        { side: "sell", priority: "alternative", kind: "sweep_reversal", trigger: 4487.4, sl: 4492, tp: 4476.2 },
      ],
      createdAt: ago(0.5),
    },
  ],
});

export const specs = (): InstrumentSpec[] =>
  SYMBOLS.map((instrument) => {
    const { digits, contract } = MARKET[instrument];
    const crypto = instrument === "BTCUSD" || instrument === "ETHUSD";
    return {
      instrument,
      displayName: { XAUUSD: "Gold", BTCUSD: "Bitcoin", ETHUSD: "Ethereum", EURUSD: "Euro", XAGUSD: "Silver", GBPUSD: "Pound", USDJPY: "Yen" }[instrument],
      digits,
      tickSize: Number((10 ** -digits).toFixed(digits)),
      contractSize: contract,
      centContractSize: contract / 100,
      quoteCurrency: instrument === "USDJPY" ? "JPY" : "USD",
      volumeMin: instrument === "ETHUSD" ? 0.1 : 0.01,
      volumeMax: instrument === "ETHUSD" ? 2000 : 200,
      volumeStep: 0.01,
      maxLotDefault: instrument === "ETHUSD" ? 0.1 : 0.01,
      marketHours: { isOpen: true, is24x7: crypto, reason: null },
    };
  });

export const riskLimits = (): TradingRiskLimits => ({
  requireStopLoss: true,
  maxLotPerTrade: "0.10",
  maxOpenPositions: 3,
  maxTotalPositions: 3,
  maxDailyLossUsd: "50.00",
  maxQuoteAgeMs: 5000,
  allowPendingOrders: true,
  activeInstrument: "XAUUSD",
  maxRiskPerTradeUsd: null,
  riskMode: "FIXED_BUCKET",
  riskValue: "1.50",
  instruments: Object.fromEntries(
    SYMBOLS.map((s) => [s, { instrument: s, maxLotPerTrade: "0.10", maxTotalLots: "0.10", allowPendingOrders: true }]),
  ),
});
export const botRisk = (): BotRisk => ({
  fixedLot: null,
  adaptiveLot: false,
  riskPerTradeUsd: 0.5,
  maxDailyLossUsd: 1.5,
  maxPositionsPerInstrument: 1,
  maxOpenPositions: 2,
  maxConsecutiveLosses: 3,
  cooldownSecondsAfterStreak: 1800,
  maxTradesPerHour: 6,
  capitalUsd: null,
  enableRiskCap: true,
  enableDailyLossHalt: true,
  enablePositionLimit: true,
  enableLossStreakCooldown: true,
  enableTradesPerHour: true,
});
export const EXAMPLE = {
  versi: 1,
  nama: "EMA Pullback",
  keterangan: "Ikut tren M15, masuk saat RSI M5 pulih dari koreksi.",
  instrumen: ["XAUUSD"],
  timeframe: "M5",
  buy: [
    { kiri: "ema(20)@M15", op: ">", kanan: "ema(50)@M15" },
    { kiri: "rsi(14)", op: "memotong_naik", kanan: 40 },
  ],
  sell: [
    { kiri: "ema(20)@M15", op: "<", kanan: "ema(50)@M15" },
    { kiri: "rsi(14)", op: "memotong_turun", kanan: 60 },
  ],
  stopLoss: { atr: 1.5 },
  takeProfit: { rr: 2 },
  jaga: { breakEvenDiR: 1 },
  jam: { mulai: "14:00", selesai: "23:00", hari: "Mon-Fri" },
};
/** Disalin dari jawaban engine untuk contoh di atas. */
export const botFilters = (activeHoursWib: string[] = []): BotConfig["filters"] => ({
  activeHoursWib,
  pauseOnNews: true,
  newsMinutesBefore: 15,
  newsMinutesAfter: 10,
});
export const LIMITATIONS = [
  "Sinyal dan aturan keluar bot diperiksa sekali per menit saat candle M1 ditutup.",
  "Exness tidak memberi spread masa lalu, jadi spread saat uji dimulai dipakai terus.",
];
/** Ringkasan dalam R, dihitung dari daftar hasil seperti di engine. */
export function stats(rs: number[], minSample = 20): TestStats {
  const wins = rs.filter((r) => r > 0);
  const losses = rs.filter((r) => r < 0);
  const sum = (v: number[]) => v.reduce((a, b) => a + b, 0);
  const n = rs.length;
  return {
    trades: n, wins: wins.length, losses: losses.length, winRate: n ? wins.length / n : null,
    winRateCI95: n ? [Math.max(0, wins.length / n - 0.1), Math.min(1, wins.length / n + 0.1)] : null,
    expectancyR: n ? sum(rs) / n : null, netR: sum(rs),
    profitFactor: wins.length && losses.length ? sum(wins) / Math.abs(sum(losses)) : null,
    sufficientSample: n >= minSample, minSample,
  };
}
const times = (n: number, ...rs: number[]) => Array.from({ length: n }, () => rs).flat();
const COSTS = { commissionPerLotUsd: 7, commissionSource: "live" as const, stopSlippage: null, slippageSample: 2, slippageMinSample: 5 };
const periods = (first: number[], second: number[], verdict: TestPeriods["verdict"]): TestPeriods => ({
  splitAt: ago(3 * 1440), first: stats(first), second: stats(second), verdict,
});

export const record = (r: ReplayResult, id: number): ReplayRecord => ({
  id, testedAt: r.testedAt!, instrument: r.instrument, days: r.days, configRevision: id, trades: r.trades, winRate: r.summary!.winRate,
  expectancyR: r.summary!.expectancyR, netPnlUsd: r.summary!.netPnlUsd, profitFactor: r.summary!.profitFactor,
  maxDrawdownUsd: r.summary!.maxDrawdownUsd, sufficientSample: r.summary!.sufficientSample, periods: r.periods!.verdict,
});

export function signalReport(instrument: string, days: number): SignalReport {
  const group = (key: string, rs: number[]) => ({ key, ...stats(rs) });
  return {
    instrument, days, testedAt: ago(0), from: ago(days * 1440), to: ago(0), assumedSpread: 0.18, costs: COSTS,
    entry: {
      total: stats([1.5, -1.1, 1.5, -1.1]),
      periods: periods([1.5, -1.1, 1.5], [-1.1], "few_trades"),
      groups: { session: [group("LONDON", [1.5, -1.1, 1.5]), group("ASIA", [-1.1])] },
    },
    patterns: {
      total: stats(times(20, 1.9, -1.1, -1.1)),
      periods: periods(times(14, 1.9, 1.9, -1.1), times(8, 1.9, -1.1, -1.1, -1.1), "only_first"),
      groups: {
        grade: [group("low", times(30, 1.9, -1.1, -1.1)), group("A", times(18, 1.9, -1.1, -1.1)), group("A+", [1.9, -1.1, -1.1, 1.9, -1.1, -1.1])],
        timeframe: [group("M5", times(12, 1.9, -1.1, -1.1)), group("M15", times(8, 1.9, -1.1, -1.1))],
        session: [group("LONDON", times(20, 1.9, -1.1, -1.1))],
        kind: [group("sweep", times(20, 1.9, -1.1, -1.1))],
      },
    },
  };
}

export function replay(botId: string, instrument: string, days: number): ReplayResult {
  const base = MARKET[instrument as Sym].last;
  const pnl = [1, -0.5, 1, -0.5, -0.5, 1, 1, -0.5];
  return {
    botId,
    instrument,
    days,
    testedAt: ago(0),
    costs: { ...COSTS, grossPnlUsd: 2.6, commissionUsd: 0.6, slippageUsd: 0, overnightTrades: 1 },
    periods: periods([1, -1, 1, -1, -1], [1, 1, -1], "few_trades"),
    live: { verdict: "below", results: stats(times(10, 0.5, -1.2, -1.2)), otherSettings: 4 },
    trades: pnl.length,
    summary: { n: pnl.length, winRate: 0.5, netPnlUsd: 2, profitFactor: 2, maxDrawdownUsd: 1, expectancyR: 0.5, sufficientSample: false },
    daily: [3, 2, 1].map((d, i) => ({ day: ago(d * 1440).slice(0, 10), trades: [3, 3, 2][i]!, pnlUsd: [1.5, 0, 0.5][i]! })),
    analytics: {
      byMarketCondition: [
        { key: "trending_strong", label: "Trending kuat (ADX >= 25)", trades: 5, wins: 3, losses: 2, winRate: 0.6, netPnlUsd: 2.0, avgPnlUsd: 0.4, expectancyR: 0.8, profitFactor: 3.0, sufficientSample: true },
        { key: "ranging", label: "Sideways / Ranging (ADX < 18)", trades: 3, wins: 1, losses: 2, winRate: 0.3333, netPnlUsd: 0.0, avgPnlUsd: 0.0, expectancyR: 0.0, profitFactor: 1.0, sufficientSample: false },
      ],
      byVolatility: [
        { key: "normal", label: "Volatilitas normal", trades: 8, wins: 4, losses: 4, winRate: 0.5, netPnlUsd: 2.0, avgPnlUsd: 0.25, expectancyR: 0.5, profitFactor: 2.0, sufficientSample: true },
      ],
      bySession: [
        { key: "LONDON_NY_OVERLAP", label: "Overlap London-NY", trades: 4, wins: 3, losses: 1, winRate: 0.75, netPnlUsd: 2.5, avgPnlUsd: 0.63, expectancyR: 1.25, profitFactor: 6.0, sufficientSample: false },
        { key: "ASIA", label: "Asia", trades: 4, wins: 1, losses: 3, winRate: 0.25, netPnlUsd: -0.5, avgPnlUsd: -0.13, expectancyR: -0.25, profitFactor: 0.67, sufficientSample: false },
      ],
      byDayOfWeek: [
        { key: "2", label: "Rabu", trades: 5, wins: 3, losses: 2, winRate: 0.6, netPnlUsd: 2.0, avgPnlUsd: 0.4, expectancyR: 0.8, profitFactor: 3.0, sufficientSample: true },
        { key: "3", label: "Kamis", trades: 3, wins: 1, losses: 2, winRate: 0.3333, netPnlUsd: 0.0, avgPnlUsd: 0.0, expectancyR: 0.0, profitFactor: 1.0, sufficientSample: false },
      ],
      byHourWib: [
        { key: "19", label: "19:00", trades: 4, wins: 3, losses: 1, winRate: 0.75, netPnlUsd: 2.5, avgPnlUsd: 0.63, expectancyR: 1.25, profitFactor: 6.0, sufficientSample: false },
        { key: "9", label: "09:00", trades: 4, wins: 1, losses: 3, winRate: 0.25, netPnlUsd: -0.5, avgPnlUsd: -0.13, expectancyR: -0.25, profitFactor: 0.67, sufficientSample: false },
      ],
      bySide: [
        { key: "buy", label: "Buy", trades: 4, wins: 3, losses: 1, winRate: 0.75, netPnlUsd: 2.5, avgPnlUsd: 0.63, expectancyR: 1.25, profitFactor: 6.0, sufficientSample: false },
        { key: "sell", label: "Sell", trades: 4, wins: 1, losses: 3, winRate: 0.25, netPnlUsd: -0.5, avgPnlUsd: -0.13, expectancyR: -0.25, profitFactor: 0.67, sufficientSample: false },
      ],
      byOutcome: [
        { key: "tp", label: "Kena TP", trades: 4, wins: 4, losses: 0, winRate: 1, netPnlUsd: 4.0, avgPnlUsd: 1.0, expectancyR: 2.0, profitFactor: null, sufficientSample: false },
        { key: "sl", label: "Kena SL", trades: 3, wins: 0, losses: 3, winRate: 0, netPnlUsd: -1.5, avgPnlUsd: -0.5, expectancyR: -1.0, profitFactor: null, sufficientSample: false },
        { key: "bot", label: "Ditutup bot", trades: 1, wins: 0, losses: 1, winRate: 0, netPnlUsd: -0.5, avgPnlUsd: -0.5, expectancyR: -1.0, profitFactor: null, sufficientSample: false },
      ],
      holding: { avgMinutes: 25, avgWinMinutes: 25, avgLossMinutes: 25, avgMfeR: 1.4, avgMaeR: -0.7, maxWinStreak: 2, maxLossStreak: 2 },
      highlights: {
        bestMarketCondition: { key: "trending_strong", label: "Trending kuat (ADX >= 25)", trades: 5, winRate: 0.6, netPnlUsd: 2.0, expectancyR: 0.8, lowSample: false },
        worstMarketCondition: { key: "ranging", label: "Sideways / Ranging (ADX < 18)", trades: 3, winRate: 0.3333, netPnlUsd: 0.0, expectancyR: 0.0, lowSample: true },
        bestVolatility: { key: "normal", label: "Volatilitas normal", trades: 8, winRate: 0.5, netPnlUsd: 2.0, expectancyR: 0.5, lowSample: false },
        bestSession: { key: "LONDON_NY_OVERLAP", label: "Overlap London-NY", trades: 4, winRate: 0.75, netPnlUsd: 2.5, expectancyR: 1.25, lowSample: true },
        bestDayOfWeek: { key: "2", label: "Rabu", trades: 5, winRate: 0.6, netPnlUsd: 2.0, expectancyR: 0.8, lowSample: false },
        worstDayOfWeek: { key: "3", label: "Kamis", trades: 3, winRate: 0.3333, netPnlUsd: 0.0, expectancyR: 0.0, lowSample: true },
        bestHoursWib: [{ key: "19", label: "19:00", trades: 4, winRate: 0.75, netPnlUsd: 2.5, expectancyR: 1.25, lowSample: true }],
        bestSide: { key: "buy", label: "Buy", trades: 4, winRate: 0.75, netPnlUsd: 2.5, expectancyR: 1.25, lowSample: true },
        notes: [
          "Kondisi market terbaik: Trending kuat (ADX >= 25) dengan win rate 60% dari 5 trade.",
          "Sesi terkuat: Overlap London-NY (75%, 4 trade, PnL +2.50).",
          "Jam paling produktif (WIB): 19:00.",
        ],
      },
    },
    sample: pnl.map((p, i) => ({
      side: i % 2 ? "sell" : "buy",
      entry: base,
      stopLoss: base * (i % 2 ? 1.001 : 0.999),
      takeProfit: base * (i % 2 ? 0.998 : 1.002),
      exitPrice: p > 0 ? base * (i % 2 ? 0.998 : 1.002) : base * (i % 2 ? 1.001 : 0.999),
      outcome: p > 0 ? "tp" : i === 7 ? "bot" : "sl",
      heldMinutes: 25,
      openedAt: ago((8 - i) * 500),
      closedAt: ago((8 - i) * 500 - 25),
      volume: 0.01,
      rMultiple: p > 0 ? 2 : -1,
      pnlUsd: p,
    })),
    configRevision: 1,
    assumedSpread: 0.2,
    from: ago(days * 1440),
    to: ago(0),
  };
}
export const EXAMPLE_SUMMARY = [
  "Instrumen XAUUSD, dibaca di candle M5 yang sudah selesai.",
  "Buy bila EMA 20 di M15 di atas EMA 50 di M15; RSI 14 memotong naik 40.",
  "Sell bila EMA 20 di M15 di bawah EMA 50 di M15; RSI 14 memotong turun 60.",
  "Stop Loss: 1.5 x ATR 14 M5 dari entry.",
  "Take Profit: 2 x jarak Stop Loss.",
  "Stop Loss pindah ke break even saat untung 1R.",
  "Aktif Sen-Jum 14:00-23:00 WIB.",
];
export const customBot = (definition: BotDefinition, id = randomUUID().slice(0, 8)): CustomBot => ({
  botId: `custom_${id}`,
  botName: String(definition["nama"]),
  definition,
  summary: EXAMPLE_SUMMARY,
  usable: true,
  createdAt: ago(0),
  updatedAt: ago(0),
});


export const exness = (id: string, alias: string, over: Partial<ExnessAccount>): ExnessAccount => ({
  id,
  alias,
  platform: "exness_api",
  accountIdMasked: "****1234",
  serverLabel: "Exness-Real",
  mode: "real",
  accountType: "raw_spread",
  detectedAccountType: "raw_spread",
  currency: "USD",
  leverage: 500,
  discoveryBaseUrl: "",
  enabled: true,
  isActive: false,
  hasSecrets: true,
  lastTestAt: 1766540000,
  lastTestStatus: "ok",
  lastTestMessage: "",
  specSyncedAt: 1766540000,
  createdAt: 1766000000,
  updatedAt: 1766540000,
  ...over,
});
export const accounts = (): ExnessAccount[] => [
  exness("acc-raw", "Exness Raw", { isActive: true }),
  exness("acc-std", "Exness Standard", {
    accountType: "standard",
    leverage: 200,
    lastTestStatus: "failed",
    lastTestMessage: "Koneksi ditolak",
  }),
];

export const exposure = (): BotExposure => ({
  items: [
    { instrument: "XAUUSD", totalLots: 0.02, netLots: 0.02, riskToSlUsd: 15.5, unprotectedPositions: 0 },
    { instrument: "BTCUSD", totalLots: 0.01, netLots: -0.01, riskToSlUsd: 0, unprotectedPositions: 0 },
  ],
  limits: { maxCombinedInstrumentRiskUsd: 20, maxTotalOpenPositionsAllBots: 4 },
});

const AUDIT: [min: number, bot: PythonBotId, sym: Sym | null, event: string, reason: string | null, text: string][] = [
  [12, "mm_hunter", "XAUUSD", "SIGNAL_EXECUTED", null, "Sweep Low Asia ditolak, Buy 0,02 lot di 4478.95"],
  [28, "trend_runner", "BTCUSD", "SIGNAL_SKIPPED", "Spread di atas batas", "Breakout dilewati"],
  [61, "trend_runner", "BTCUSD", "SIGNAL_EXECUTED", null, "Breakout struktur, Sell 0,01 lot di 96828.50"],
  [95, "mm_hunter", null, "LIFECYCLE", null, "Bot dihentikan"],
  [140, "mm_hunter", "XAUUSD", "SIGNAL_SKIPPED", "R:R di bawah batas", "Mean reversion dilewati"],
];
export const audit = (): BotAuditItem[] =>
  AUDIT.map(([min, botId, instrument, eventType, skipReason, message], i) => ({
    id: `a${i}`,
    botId,
    botName: nameOf(botId),
    instrument,
    eventType,
    mode: "live",
    skipReason,
    message,
    payload: null,
    createdAt: ago(min),
  }));

const EVENTS: [min: number, sym: Sym, text: string][] = [
  [3, "BTCUSD", "SL BTCUSD milik Trend Runner dipindah ke titik impas."],
  [12, "XAUUSD", "🟢 **MM Hunter** Buy 0,02 lot XAUUSD di 4.478,95."],
  [73, "XAUUSD", "TP XAUUSD tersentuh, hasil +$27,00."],
];
export const events = (): DeskEvent[] =>
  EVENTS.map(([min, instrument, renderedMessage], i) => ({
    id: `e${i}`,
    ts: ago(min),
    tsWib: `${iso(Date.now() - min * 60_000 + 7 * 3_600_000)
      .slice(0, 19)
      .replace("T", " ")} WIB`,
    instrument,
    category: "trade",
    event: "position",
    severity: "info",
    renderedMessage,
    waDeliveryStatus: i === 0 ? "failed" : "sent",
    createdAt: Date.now() - min * 60_000,
  }));

export function orderBook(sym: Sym): TradingOrderBookResponse {
  const base = {
    instrument: sym,
    timestamp: iso(Date.now()),
    exnessBasis: null,
    topBidWall: null,
    topAskWall: null,
    imbalancePct: 0,
    error: null,
  };
  if (sym !== "BTCUSD" && sym !== "ETHUSD")
    return {
      ...base,
      supported: false,
      source: null,
      sourceSymbol: null,
      midPrice: null,
      spread: null,
      bidVolumeTotal: "0",
      askVolumeTotal: "0",
      bids: [],
      asks: [],
    };
  const { last, k } = MARKET[sym];
  const side = (d: 1 | -1) => {
    let total = 0;
    return Array.from({ length: 20 }, (_, i) => {
      const size = i === 3 ? 8.4 : 0.6 + ((i * 7) % 5) * 0.4;
      total += size;
      return {
        price: (last + d * (0.5 + i) * k * 0.2).toFixed(2),
        size: size.toFixed(4),
        total: total.toFixed(4),
        notionalUsd: (size * last).toFixed(2),
        depthPct: (total / 58) * 100,
        isWall: i === 3,
      };
    });
  };
  const wall = (s: "bid" | "ask", d: number, notional: string) => ({
    side: s,
    price: (last + d * k).toFixed(2),
    exchangePrice: (last + d * k).toFixed(2),
    zoneLow: (last + (d - 0.2) * k).toFixed(2),
    zoneHigh: (last + (d + 0.2) * k).toFixed(2),
    size: "30",
    notionalUsd: notional,
    strengthRatio: 6,
  });
  return {
    ...base,
    supported: true,
    source: "binance",
    sourceSymbol: `${sym}T`,
    midPrice: last.toFixed(2),
    spread: (k * 0.2).toFixed(2),
    bidVolumeTotal: "58.0000",
    askVolumeTotal: "42.0000",
    whaleWalls: [wall("ask", 5.5, "4200000"), wall("bid", -9, "2600000")],
    bids: side(-1),
    asks: side(1),
  };
}

/* Data tamu, sesuai docs/prompt-backend-tamu.md. */
const R: Record<string, number> = { "5001": 0.41, "5002": 0.8 };
const SAYS: [
  min: number,
  bot: Bot,
  sym: Sym,
  outcome: GuestDecision["outcome"],
  market: string,
  positions: string,
  decision: string,
  act: string[],
][] = [
  [
    12,
    "mm_hunter",
    "XAUUSD",
    "executed",
    "Sweep EQL lalu candle M5 tutup kembali di atas zona.",
    "Belum ada posisi.",
    "Buy dengan SL 4.471,20 dan TP 4.498,00.",
    ["Buy di 4.478,95"],
  ],
  [
    3,
    "trend_runner",
    "BTCUSD",
    "executed",
    "H1 masih turun.",
    "Sell berjalan +0,80R.",
    "Pindahkan SL ke titik impas dan biarkan posisi berjalan.",
    ["SL ke titik impas"],
  ],
  [
    2,
    "mm_hunter",
    "ETHUSD",
    "hold",
    "Rentang sempit di bawah 3.156.",
    "Belum ada posisi.",
    "Tunggu breakout di atas 3.156 dengan volume di atas rata-rata.",
    [],
  ],
  [
    1,
    "mm_hunter",
    "EURUSD",
    "skipped",
    "Volatilitas rendah.",
    "Belum ada posisi.",
    "Lewati. Jarak ke target tidak sebanding dengan risikonya.",
    [],
  ],
  [
    0.5,
    "ai_autopilot",
    "XAUUSD",
    "hold",
    "M5 bullish, harga di atas EMA 20 dan POC 4.476,20.",
    "Tidak ada posisi AI di XAUUSD. MM Hunter memegang Buy.",
    "Tunggu uji ulang 4.478 sebelum entry. R:R di harga sekarang hanya 1,1.",
    [],
  ],
];
export function publicBoard(active: Sym, open: TradingPosition[]): GuestBoard {
  const ai = autopilot();
  return {
    updatedAt: iso(Date.now()),
    activeInstrument: active,
    chat: true,
    autopilot: {
      phase: ai.phase,
      running: ai.running,
      guarding: ai.activeGuardMode ?? false,
      lastCycleAt: ai.lastCycleAt ?? null,
      nextCycleAt: ai.nextCycleAt ?? null,
    },
    instruments: SYMBOLS.map((symbol) => {
      const h1 = bars(symbol, "H1", 48);
      const { last, digits } = MARKET[symbol];
      return {
        symbol,
        digits,
        price: last.toFixed(digits),
        changePct: { XAUUSD: 0.84, BTCUSD: -1.12, ETHUSD: 1.8, EURUSD: 0.03, XAGUSD: 1.36, GBPUSD: -0.09, USDJPY: 0.21 }[symbol],
        spark: h1.map((b) => b.close),
        watched: true,
        marketOpen: true,
        isStale: false,
      };
    }),
    positions: open.map((p) => ({
      id: `p${p.id}`,
      symbol: p.instrument,
      botId: p.botId ?? null,
      side: p.side,
      volume: p.volume,
      entryPrice: p.openPrice,
      currentPrice: p.currentPrice,
      stopLoss: p.stopLoss ?? null,
      takeProfit: p.takeProfit ?? null,
      stopKind: p.stopLoss === p.openPrice ? "break_even" : "sl",
      pnlUsd: p.floatingPnl,
      rMultiple: R[p.id] ?? null,
      openedAt: p.openedAt,
    })),
    trades: history().map((h) => ({
      id: h.id,
      symbol: h.instrument,
      botId: h.botId ?? null,
      side: h.direction ?? "buy",
      volume: h.volume,
      entryPrice: h.entryPrice ?? null,
      exitPrice: h.exitPrice ?? null,
      exitReason: h.exitReason ?? null,
      pnlUsd: h.netPnl,
      closedAt: h.timestamp,
    })),
    decisions: SAYS.map(([min, botId, symbol, outcome, market, positions, decision, actions], i) => ({
      id: `d${i}`,
      symbol,
      botId,
      cycle: botId === "ai_autopilot" ? 248 : null,
      at: ago(min),
      price: null,
      outcome,
      market,
      positions,
      decision,
      actions,
    })),
  };
}
/** Bagian `activity` dari chart publik yang sudah ada di server. */
export function publicActivity(sym: Sym, open: TradingPosition[], active: boolean): PublicActivity {
  const log = autopilot().recentLogs![0]!;
  const says = SAYS.at(-1)!;
  return {
    autopilotActive: true,
    autopilotPhase: "active",
    positions: open
      .filter((p) => p.instrument === sym)
      .map((p) => ({
        side: p.side,
        entryPrice: Number(p.openPrice),
        stopLoss: p.stopLoss ? Number(p.stopLoss) : null,
        takeProfit: p.takeProfit ? Number(p.takeProfit) : null,
        stopKind: "sl",
      })),
    markers: [],
    decisions: active
      ? [
          {
            time: Math.floor(Date.parse(log.createdAt) / 1000),
            cycle: 248,
            bid: 4482.06,
            outcome: "watching",
            commentary: { market: says[4], positions: says[5], decision: says[6] },
          },
        ]
      : [],
    chatActions: {},
    planVisuals: active ? log.planVisuals! : [],
    latestPlanCycle: active ? 248 : null,
  };
}

/** Satu sinyal yang sudah kena TP dan satu yang masih berjalan. SL dan TP di luar jangkauan candle sesudahnya. */
export function backtest(botId: string, sym: Sym): BacktestResult {
  const { items } = candles(sym, "M5", 60);
  const from = items.at(-13)!;
  const after = items.slice(-13);
  const entry = Number(from.close);
  const [lo, hi] = [Math.min(...after.map((c) => Number(c.low))), Math.max(...after.map((c) => Number(c.high)))];
  const wide = Math.max(hi - lo, entry * 0.0004);
  const side = sym === "EURUSD" ? "sell" : "buy";
  const [below, above] = [lo - wide * 0.4, hi + wide * 0.8];
  const old = items.at(-40)!;
  return {
    botId,
    instrument: sym,
    trades: 2,
    sample: [
      {
        side: "sell",
        entry: Number(old.close),
        stopLoss: Number(old.close) + wide,
        takeProfit: Number(old.close) - wide,
        exitPrice: Number(old.close) - wide,
        outcome: "tp",
        heldMinutes: 22,
        openedAt: iso(old.time * 1000),
      },
      {
        side,
        entry,
        stopLoss: side === "buy" ? below : above,
        takeProfit: side === "buy" ? above : below,
        exitPrice: entry,
        outcome: "timeout",
        heldMinutes: 60,
        openedAt: iso(from.time * 1000),
      },
    ],
  };
}
export function publicSignal(sym: Sym): PublicSignal {
  const t = backtest("mm_hunter", sym).sample.at(-1)!;
  return {
    side: t.side,
    entryPrice: String(t.entry),
    stopLoss: String(t.stopLoss),
    takeProfit: String(t.takeProfit),
    openedAt: t.openedAt,
    outcome: "open",
  };
}

export const pastOrders = (): TradingPastOrder[] => [
  { id: "7101", positionId: "4901", orderType: "market", state: "filled", side: "buy", instrument: "XAUUSD", volume: "0.01", price: "4471.20", createdAt: ago(90), finishedAt: ago(90) },
  { id: "7102", orderType: "limit", state: "cancelled", side: "sell", instrument: "BTCUSD", volume: "0.02", price: "97200.00", stopLoss: "97400.00", takeProfit: "96800.00", createdAt: ago(200), finishedAt: ago(120) },
  { id: "7103", orderType: "stop", state: "rejected", side: "buy", instrument: "XAUUSD", volume: "0.50", price: "4490.00", reason: "margin_check_failed", createdAt: ago(1500), finishedAt: ago(1500) },
];
export const conditions = (s: Sym): InstrumentConditions => ({
  instrument: s,
  symbol: `${s}m`,
  description: s,
  marginCurrency: "USD",
  execMode: "market",
  tradeMode: "full",
  marginPercent: "0.5",
  contractSize: s === "XAUUSD" ? "100" : "1",
  volumeMin: "0.01",
  volumeMax: "200",
  volumeStep: "0.01",
  swapLong: "-0.52",
  swapShort: "0",
  commission: { commission_type: "per_lot_per_side", commission_value: { amount: "3.50", currency: "USD" } },
  higherMarginNow: false,
  higherMarginPeriods: [],
});
export const exnessAccount = (): ExnessAccountInfo => ({
  isDemo: false,
  accountType: "raw_spread",
  accountName: "Exness Raw",
  createdAt: ago(90_000),
  currency: "USD",
  leverage: "500",
  marginCallLevel: "60",
  stopOutLevel: "0",
  tradeMode: "enabled",
  accountStatus: "active",
  executionMode: "market",
  requestLimits: [{ operation: "open-position", limit: 10, windowSeconds: 1 }],
});
