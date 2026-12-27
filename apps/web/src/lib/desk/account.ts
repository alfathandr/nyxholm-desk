/** Saldo, performa, bot, risiko, profile, kalender, dan notifikasi. */
import { nameBot } from "@/components/ui/bot-id";
import type {
  BotCardProps,
  BotId,
  BotStatus,
  Mode,
  PerformanceCardProps,
  ProfileSwitcherProps,
  RiskGuardProps,
  Symbol4,
  Tone,
} from "@/components/ui/types";
import type { ExnessAccount, ExnessEnvAccount } from "@/lib/api/types/accounts";
import type { TradingAutopilotState } from "@/lib/api/types/autopilot";
import type { BotExposure, BotSummary } from "@/lib/api/types/bots";
import type { DeskEvent } from "@/lib/api/types/market";
import type {
  AccountLimit,
  TradingAccount,
  TradingHistoryItem,
  TradingMode,
  TradingPosition,
  TradingRiskLimits,
} from "@/lib/api/types/trading";
import { clock, duration, EMPTY, percent, price, tone, toNumber, tradingDayStart } from "@/lib/format";
import { aiEnabled } from "./ai";
import { cash, currencyOf, ownerOf, plain, symbolOf, usd, type Desk } from "./base";
import { closings } from "./orders";
import { hoursText, scheduleText } from "./schedule";

const DAY = 86_400_000;

export interface Hero {
  balance: string;
  cents: string;
  pnl: string;
  floating: string;
  running: number | null;
  curve: number[];
}
/** PnL hari ini adalah hasil yang sudah ditutup ditambah floating, sama dengan kartu bot. */
export function heroView(d: Desk, running: number | null, today: number[]): Hero {
  const a = d.account;
  const [whole = EMPTY, cents] = cash(d, a?.equity, false).split(",");
  const [real, open] = [toNumber(a?.realizedPnlToday), toNumber(a?.floatingPnl)];
  return {
    balance: whole,
    cents: cents === undefined ? "" : `,${cents}`,
    pnl: cash(d, real === null || open === null ? null : real + open),
    floating: cash(d, open),
    running,
    curve: today,
  };
}

/** Satu trade adalah satu posisi. Penutupan bertahap digabung. */
export function trades(items: TradingHistoryItem[]): { bot: BotId; pnl: number; at: number }[] {
  const by = new Map<string, { bot: BotId; pnl: number; at: number }>();
  for (const h of closings(items)) {
    const key = h.positionId ?? h.id;
    const t = by.get(key);
    const [pnl, at] = [Number(h.netPnl), Date.parse(h.timestamp)];
    by.set(key, t ? { bot: t.bot, pnl: t.pnl + pnl, at: Math.max(t.at, at) } : { bot: ownerOf(h), pnl, at });
  }
  return [...by.values()].sort((a, b) => a.at - b.at);
}
export function cumulative(list: { pnl: number }[]): number[] {
  let sum = 0;
  return [0, ...list.map((t) => (sum += t.pnl))];
}
const winRate = (list: { pnl: number }[]) =>
  list.length ? percent((list.filter((t) => t.pnl > 0).length / list.length) * 100, false, 0) : EMPTY;

export const PERIODS = ["Hari ini", "7 hari", "Bulan ini"] as const;
export type Period = (typeof PERIODS)[number];
export function periodStart(p: Period, now = Date.now()): number {
  const today = tradingDayStart(now);
  if (p === "Hari ini") return today;
  if (p === "7 hari") return today - 6 * DAY;
  const wib = new Date(now + 7 * 3_600_000);
  return Date.UTC(wib.getUTCFullYear(), wib.getUTCMonth(), 1) - 7 * 3_600_000;
}
/** Riwayat terjauh yang dibutuhkan semua periode. */
export const historyFrom = (now = Date.now()) => Math.min(periodStart("7 hari", now), periodStart("Bulan ini", now));

/** Saldo di awal periode. Setoran atau penarikan membuatnya tidak bisa dihitung mundur. */
export function periodBase(d: Desk, inside: TradingHistoryItem[], total: number): number | null {
  const now = toNumber(d.account?.balance);
  const base = now === null || inside.some((h) => h.kind === "balance") ? null : now - total;
  return base && base > 0 ? base : null;
}

export function performance(
  d: Desk,
  items: TradingHistoryItem[],
  period: Period,
  now = Date.now(),
): Pick<PerformanceCardProps, "curve" | "total" | "tone" | "stats"> {
  const from = periodStart(period, now);
  const inside = items.filter((h) => Date.parse(h.timestamp) >= from);
  const list = trades(inside);
  const total = list.reduce((s, t) => s + t.pnl, 0);
  const [win, loss] = [1, -1].map((s) => list.reduce((a, t) => a + Math.max(0, t.pnl * s), 0)) as [number, number];
  const base = periodBase(d, inside, total);
  return {
    curve: cumulative(list),
    total: cash(d, total),
    tone: tone(total),
    stats: [
      { label: "Dari saldo awal", value: base ? percent((total / base) * 100) : EMPTY, tone: tone(total) },
      { label: "Trade", value: String(list.length) },
      { label: "Win rate", value: winRate(list) },
      { label: "Profit factor", value: loss > 0 ? price(win / loss, 1) : EMPTY },
    ],
  };
}

export type BotKey = Exclude<BotId, "python_bot" | "manual" | "unknown" | "custom">;
export interface BotView extends Omit<BotCardProps, "onToggle" | "onSettings" | "onPause" | "onAudit"> {
  bot: BotKey;
  instruments: Symbol4[];
  note?: string;
  settings:
    | { enabled: boolean; scanInterval: number; guardInterval: number }
    | { enabled: boolean; instruments: Symbol4[]; aiGuard?: boolean };
  today: { label: string; value: string; tone?: Tone }[];
  month?: { label: string; value: string; tone?: Tone }[];
  monthSince?: string;
  schedule?: string;
}

function aiStatus(a: TradingAutopilotState, open: number): BotStatus {
  if (!aiEnabled(a)) return "OFF";
  if (a.dailyLossLimitReached) return "DAY_HALTED";
  if (a.aiHealth?.status === "error" || (a.lastStatus === "error" && !a.running)) return "ERROR";
  if (a.aiHealth?.status === "cooldown") return "COOLDOWN";
  return open ? "IN_POSITION" : "SCANNING";
}
/** PnL, trade, dan win rate AI tidak dikirim sebagai ringkasan, jadi dihitung dari riwayat dan posisinya. */
export function aiBot(
  d: Desk,
  a: TradingAutopilotState,
  items: TradingHistoryItem[],
  positions: TradingPosition[],
  active: Symbol4 | null,
  now = Date.now(),
): BotView {
  const mine = trades(items).filter((t) => t.bot === "ai_autopilot");
  const since = (p: Period) => mine.filter((t) => t.at >= periodStart(p, now));
  const [today, month] = [since("Hari ini"), since("Bulan ini")];
  const sum = (l: { pnl: number }[]) => l.reduce((s, t) => s + t.pnl, 0);
  const held = positions.filter((p) => ownerOf(p) === "ai_autopilot");
  const floating = held.reduce((s, p) => s + Number(p.floatingPnl ?? 0), 0);
  const pnl = sum(today) + floating;
  const status = aiStatus(a, held.length);
  const scan = a.effectiveIntervalSeconds ?? a.config.intervalSeconds;
  const { scheduleEnabled, scheduleDays: days, scheduleStartTime: start, scheduleEndTime: end } = a.config;
  const schedule = scheduleEnabled && days && start && end ? scheduleText({ days, start, end }) : null;
  return {
    bot: "ai_autopilot",
    status,
    enabled: aiEnabled(a),
    instruments: active ? [active] : [],
    pnl: cash(d, pnl),
    tone: tone(pnl),
    open: held.length,
    trades: today.length,
    winRate: winRate(today),
    note: `Scan ${scan} dtk`,
    ...(schedule ? { schedule } : {}),
    settings: {
      enabled: aiEnabled(a),
      scanInterval: a.config.intervalSeconds,
      guardInterval: a.config.activePositionIntervalSeconds,
    },
    today: [
      { label: "Realisasi", value: cash(d, sum(today)), tone: tone(sum(today)) },
      { label: "Floating", value: cash(d, floating), tone: tone(floating) },
      { label: "Trade", value: String(today.length) },
      { label: "Win rate", value: winRate(today) },
    ],
    month: [
      { label: "Realisasi", value: cash(d, sum(month)), tone: tone(sum(month)) },
      { label: "Trade", value: String(month.length) },
    ],
    ...(status === "ERROR" && a.lastError ? { warning: plain(a.lastError) } : {}),
  };
}

const dateFmt = new Intl.DateTimeFormat("id-ID", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
function botWarning(b: BotSummary): string | undefined {
  if (b.status === "ERROR" && b.lastError) return plain(b.lastError);
  const hold = b.orderHolds?.[0];
  if (hold)
    return `Order ${hold.instrument} belum pasti hasilnya selama ${duration(hold.ageSeconds)}. ${b.botName} menahan instrumen ini.`;
  const size = b.sizingWarnings?.find((w) => w.level === "blocked");
  if (!size) return undefined;
  const need = size.lastRequiredRiskUsd;
  return `Lot minimum ${size.instrument} butuh risiko ${need === null ? "lebih besar" : usd(need, false)} per trade. Batas Anda ${usd(size.riskPerTradeUsd, false)}. Naikkan di Lot dan risiko bila sesuai rencana Anda.`;
}
export function pythonBot(b: BotSummary, mode: Mode = "live"): BotView {
  const pnl = b.todayRealizedPnlUsd + b.todayFloatingPnlUsd;
  const instruments = b.activeInstruments.flatMap((s) => symbolOf(s) ?? []);
  const since = b.monthStartAtWib ? new Date(`${b.monthStartAtWib.slice(0, 10)}T00:00:00Z`) : null;
  const win = b.winRateToday === null ? EMPTY : percent(b.winRateToday * 100, false, 0);
  const warning = botWarning(b);
  const schedule = hoursText(b.activeHoursWib);
  nameBot(b.botId, b.botName);
  return {
    bot: b.botId,
    ...(schedule ? { schedule } : {}),
    status: b.paused && b.enabled ? "PAUSED" : b.status,
    enabled: b.enabled,
    instruments,
    aiGuard: !!b.aiAutopilot?.enabled,
    pnl: usd(pnl),
    tone: tone(pnl),
    open: b.openPositionsCount,
    trades: b.todayTrades,
    winRate: win,
    settings: {
      enabled: b.enabled,
      instruments,
      aiGuard: !!b.aiAutopilot?.enabled,
    },
    today: [
      { label: "Realisasi", value: usd(b.todayRealizedPnlUsd), tone: tone(b.todayRealizedPnlUsd) },
      { label: "Floating", value: usd(b.todayFloatingPnlUsd), tone: tone(b.todayFloatingPnlUsd) },
      { label: "Trade", value: String(b.todayTrades) },
      { label: "Win rate", value: win },
    ],
    ...(b.enabled && b.executionMode === "live" ? { mode } : {}),
    ...(b.status === "COOLDOWN" && b.cooldownUntil ? { statusDetail: `sampai ${clock(b.cooldownUntil)}` } : {}),
    ...(warning ? { warning } : {}),
    ...(b.monthRealizedPnlUsd === undefined
      ? {}
      : {
          month: [
            { label: "Realisasi", value: usd(b.monthRealizedPnlUsd), tone: tone(b.monthRealizedPnlUsd) },
            { label: "Trade", value: String(b.monthTrades ?? 0) },
          ],
        }),
    ...(since && !Number.isNaN(since.getTime()) ? { monthSince: dateFmt.format(since) } : {}),
  };
}

/** Rugi hari ini dalam USD, dihitung sama seperti risk guard di engine: hasil yang sudah ditutup ditambah floating. */
function dailyLoss(a: TradingAccount | undefined): number | null {
  const [real, open] = [toNumber(a?.realizedPnlToday), toNumber(a?.floatingPnl)];
  const rate = toNumber(a?.accountUnitsPerUsd) ?? (a?.currency === "USD" ? 1 : null);
  return real === null || open === null || !rate ? null : Math.max(0, -(real + open) / rate);
}

/** Order manual dan bot tunduk pada kedua batas, jadi yang berlaku adalah yang lebih kecil. */
export const slotCap = (l: Pick<TradingRiskLimits, "maxOpenPositions" | "maxTotalPositions">): number =>
  Math.min(l.maxOpenPositions, l.maxTotalPositions ?? l.maxOpenPositions);

const NO_LIMIT = "tanpa batas";
/** Batas yang dimatikan pemilik akun. */
export const isOff = (l: Pick<TradingRiskLimits, "disabledLimits"> | undefined, name: AccountLimit) => !!l?.disabledLimits?.includes(name);

export function riskItems(
  d: Pick<Desk, "account">,
  limits: TradingRiskLimits | undefined,
  open: number | undefined,
  exposure: BotExposure | undefined,
): RiskGuardProps["items"] {
  const row = (label: string, used: string, limit: string, part: number, whole: number) => ({
    label,
    used,
    limit,
    pct: whole > 0 ? Math.round((part / whole) * 100) : 0,
  });
  const out: RiskGuardProps["items"] = [];
  const [loss, maxLoss] = [dailyLoss(d.account), toNumber(limits?.maxDailyLossUsd)];
  if (maxLoss !== null) out.push(row("Rugi harian", usd(loss, false), maxLoss ? usd(maxLoss, false) : NO_LIMIT, loss ?? 0, maxLoss));
  const slots = limits && slotCap(limits);
  if (slots && open !== undefined) {
    const off = isOff(limits, "openPositions");
    out.push(row("Slot posisi", String(open), off ? NO_LIMIT : String(slots), open, off ? 0 : slots));
  }
  const most = [...(exposure?.items ?? [])].sort((x, y) => y.riskToSlUsd - x.riskToSlUsd)[0];
  const cap = exposure?.limits.maxCombinedInstrumentRiskUsd;
  if (most && cap)
    out.push(
      row(
        `Risiko gabungan ${symbolOf(most.instrument) ?? most.instrument}`,
        usd(most.riskToSlUsd, false),
        usd(cap, false),
        most.riskToSlUsd,
        cap,
      ),
    );
  return out;
}

const TYPE: Record<string, string> = {
  standard: "Standard",
  standard_cent: "Standard Cent",
  pro: "Pro",
  raw_spread: "Raw Spread",
  zero: "Zero",
};
export const ENV_ID = "env";
/** Belum ada akun Exness yang terhubung. */
export const NO_ID = "none";
type Profile = ProfileSwitcherProps["profiles"][number];
export function profiles(
  mode: TradingMode,
  accounts: ExnessAccount[],
  env: ExnessEnvAccount | null,
  account: TradingAccount | undefined,
): { list: Profile[]; value: string } {
  const list: Profile[] = accounts
    .filter((a) => a.enabled)
    .map((a) => ({
      id: a.id,
      name: a.alias,
      detail: a.currency ? `${a.currency} · 1:${a.leverage}` : a.accountIdMasked,
      mode: a.mode === "demo" ? "demo" : "live",
      connection: a.lastTestStatus === "ok" ? "ok" : a.lastTestStatus ? "failed" : "unknown",
    }));
  if (env)
    list.push({
      id: ENV_ID,
      name: env.alias || "Akun server",
      detail: [env.currency, env.leverage ? `1:${env.leverage}` : ""].filter(Boolean).join(" · ") || env.accountIdMasked,
      mode: env.mode === "demo" ? "demo" : "live",
      connection: env.connectionStatus === "ok" || env.connectionStatus === "connected" ? "ok" : "unknown",
    });
  const active = accounts.find((a) => a.isActive && a.enabled);
  if (mode === "none") {
    const none: Profile = { id: NO_ID, name: "Belum ada akun", detail: "Hubungkan akun Exness" };
    return { list: [none, ...list], value: NO_ID };
  }
  if (active || env) return { list, value: active?.id ?? ENV_ID };
  /* Akun real berjalan tetapi daftarnya tidak menyebut yang mana. */
  const real: Profile = {
    id: "real",
    name: `Exness ${TYPE[account?.accountType ?? ""] ?? ""}`.trim(),
    detail: account ? `${currencyOf({ account })} · 1:${account.leverage}` : "Akun Exness",
    mode: "live",
    connection: "unknown",
  };
  return { list: [real, ...list], value: real.id };
}

export interface NoticeView {
  id: string;
  time: string;
  text: string;
  symbol: Symbol4 | null;
  /** Pesan WhatsApp untuk event ini gagal dikirim. */
  unsent: boolean;
}
export const notices = (events: DeskEvent[]): NoticeView[] =>
  events.map((e) => ({
    id: e.id,
    time: `${/\d{2}:\d{2}/.exec(e.tsWib.slice(10))?.[0] ?? clock(e.ts)} WIB`,
    text: plain(e.renderedMessage),
    symbol: symbolOf(e.instrument),
    unsent: e.waDeliveryStatus === "failed",
  }));
