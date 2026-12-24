/** Saldo, performa, bot, risiko, profile, kalender, dan notifikasi. */
import type {
  BotCardProps,
  BotId,
  BotStatus,
  EventRowProps,
  Mode,
  PerformanceCardProps,
  ProfileSwitcherProps,
  RiskGuardProps,
  Symbol4,
  Tone,
} from "@/components/ui/types";
import type { ExnessAccount, ExnessEnvAccount } from "@/lib/api/types/accounts";
import type { TradingAutopilotState } from "@/lib/api/types/autopilot";
import type { BotExposure, BotRunMode, BotSummary } from "@/lib/api/types/bots";
import type { DeskEvent } from "@/lib/api/types/market";
import type {
  TradingAccount,
  TradingCalendarEvent,
  TradingDemoProfile,
  TradingHistoryItem,
  TradingMode,
  TradingPosition,
  TradingRiskLimits,
} from "@/lib/api/types/trading";
import { clock, duration, EMPTY, money, percent, price, tone, toNumber, tradingDayStart } from "@/lib/format";
import { aiEnabled } from "./ai";
import { cash, currencyOf, ownerOf, plain, symbolOf, usd, type Desk } from "./base";
import { closings } from "./orders";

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

export type BotKey = Exclude<BotId, "manual" | "unknown">;
export interface BotView extends Omit<BotCardProps, "onToggle" | "onSettings" | "onPause" | "onAudit"> {
  bot: BotKey;
  instruments: Symbol4[];
  note?: string;
  settings:
    | { enabled: boolean; scanInterval: number; guardInterval: number }
    | { enabled: boolean; mode: Mode | "off"; instruments: Symbol4[]; aiGuard: boolean };
  today: { label: string; value: string; tone?: Tone }[];
  month?: { label: string; value: string; tone?: Tone }[];
  monthSince?: string;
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
  return `Lot minimum ${size.instrument} butuh risiko ${need === null ? "lebih besar" : usd(need, false)} per trade. Batas Anda ${usd(size.riskPerTradeUsd, false)}. Ubah batasnya di Nyxholm.`;
}
/** `draft`: mode yang sudah dipilih tetapi belum dikirim karena bot masih mati. */
export function pythonBot(b: BotSummary, draft?: BotRunMode): BotView {
  const mode = b.enabled ? b.executionMode : (draft ?? b.executionMode);
  const pnl = b.todayRealizedPnlUsd + b.todayFloatingPnlUsd;
  const instruments = b.activeInstruments.flatMap((s) => symbolOf(s) ?? []);
  const since = b.monthStartAtWib ? new Date(`${b.monthStartAtWib.slice(0, 10)}T00:00:00Z`) : null;
  const win = b.winRateToday === null ? EMPTY : percent(b.winRateToday * 100, false, 0);
  const warning = botWarning(b);
  return {
    bot: b.botId,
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
      mode: mode === "off" ? "shadow" : mode,
      instruments,
      aiGuard: !!b.aiAutopilot?.enabled,
    },
    today: [
      { label: "Realisasi", value: usd(b.todayRealizedPnlUsd), tone: tone(b.todayRealizedPnlUsd) },
      { label: "Floating", value: usd(b.todayFloatingPnlUsd), tone: tone(b.todayFloatingPnlUsd) },
      { label: "Trade", value: String(b.todayTrades) },
      { label: "Win rate", value: win },
    ],
    ...(mode === "off" ? {} : { mode }),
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

export function riskItems(
  a: TradingAutopilotState | undefined,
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
  const [loss, maxLoss] = [toNumber(a?.dailyLossUsd), toNumber(limits?.maxDailyLossUsd)];
  if (maxLoss !== null) out.push(row("Rugi harian", usd(loss, false), usd(maxLoss, false), loss ?? 0, maxLoss));
  const slots = limits?.maxTotalPositions ?? limits?.maxOpenPositions;
  if (slots && open !== undefined) out.push(row("Slot posisi", String(open), String(slots), open, slots));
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
export const DEMO_ID = "demo";
export const ENV_ID = "env";
type Profile = ProfileSwitcherProps["profiles"][number];
export function profiles(
  mode: TradingMode,
  accounts: ExnessAccount[],
  env: ExnessEnvAccount | null,
  demo: TradingDemoProfile | undefined,
  account: TradingAccount | undefined,
): { list: Profile[]; value: string } {
  const list: Profile[] = accounts
    .filter((a) => a.enabled)
    .map((a) => ({
      id: a.id,
      name: a.alias,
      detail: `${a.currency} · 1:${a.leverage}`,
      /* Akun Exness jenis demo bukan uang sungguhan, tetapi order tetap masuk ke broker. */
      mode: "live",
      connection: a.lastTestStatus === "ok" ? "ok" : a.lastTestStatus ? "failed" : "unknown",
    }));
  if (env)
    list.push({
      id: ENV_ID,
      name: env.alias || "Akun server",
      detail: [env.currency, env.leverage ? `1:${env.leverage}` : ""].filter(Boolean).join(" · ") || env.accountIdMasked,
      mode: "live",
      connection: env.connectionStatus === "ok" || env.connectionStatus === "connected" ? "ok" : "unknown",
    });
  const currency = demo?.currency ?? (mode === "demo_sim" ? account?.currency : undefined);
  list.push({
    id: DEMO_ID,
    name: "Demo Simulator",
    detail: demo
      ? `${currency ?? "USD"} · saldo awal ${money(demo.initialBalance, currency ?? "USD").replace(/,00(?=\D*$)/, "")}`
      : "Simulator",
    mode: "demo_sim",
    connection: "ok",
  });
  const active = accounts.find((a) => a.isActive && a.enabled);
  if (mode === "demo_sim") return { list, value: DEMO_ID };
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

const shortDate = new Intl.DateTimeFormat("id-ID", { timeZone: "Asia/Jakarta", day: "numeric", month: "short" });
export type CalendarView = EventRowProps & { id: string };
export function calendar(events: TradingCalendarEvent[], now: number, max = 6): CalendarView[] {
  const end = tradingDayStart(now) + DAY;
  return events
    .filter((e) => e.time * 1000 > now - 3_600_000)
    .sort((a, b) => a.time - b.time)
    .slice(0, max)
    .map((e) => {
      const at = e.time * 1000;
      const left = Math.floor((at - now) / 1000);
      return {
        id: `${e.source}-${e.time}-${e.name}`,
        time: clock(at),
        title: e.name,
        detail: at >= end ? `${e.source} · ${shortDate.format(at)}` : e.source,
        eta: left <= 0 ? "Sudah rilis" : `${duration(left).split(" ").slice(0, 2).join(" ")} lagi`,
      };
    });
}

export interface NoticeView {
  id: string;
  time: string;
  text: string;
  symbol: Symbol4 | null;
}
export const notices = (events: DeskEvent[]): NoticeView[] =>
  events.map((e) => ({
    id: e.id,
    time: `${/\d{2}:\d{2}/.exec(e.tsWib.slice(10))?.[0] ?? clock(e.ts)} WIB`,
    text: plain(e.renderedMessage),
    symbol: symbolOf(e.instrument),
  }));
