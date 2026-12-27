/** AI Autopilot dan keputusan bot: HUD, rencana, log, dan aliran. */
import { groupOf } from "@/components/ui/bot-id";
import type { AiFeedDecision, AiLiveState, AiPlanCardProps, BotId, Symbol4 } from "@/components/ui/types";
import type {
  TradingAiPlanKind,
  TradingAiPlanVisual,
  TradingAutopilotLogItem,
  TradingAutopilotState,
} from "@/lib/api/types/autopilot";
import type { BotAuditItem } from "@/lib/api/types/bots";
import { clock, price, toNumber } from "@/lib/format";
import { riskReward } from "@/lib/pnl";
import { ownerOf, plain, SYMBOLS, symbolOf } from "./base";

type Line = { label: string; text: string };
/** Agent menulis tiga baris "Label: isi". Bentuk lain ditampilkan utuh, tidak ditebak. */
export function analysisLines(analysis: string): Line[] {
  const text = plain(analysis);
  const rows = [
    ...text.matchAll(
      /^(?:\d\.\s*)?(Kondisi Pasar|Status Posisi|Keputusan)\s*:[ \t]*(.+(?:\n(?!(?:\d\.\s*)?(?:Kondisi Pasar|Status Posisi|Keputusan)\s*:).+)*)/gim,
    ),
  ].map(([, label = "", body = ""]) => ({ label: label[0]!.toUpperCase() + label.slice(1).toLowerCase(), text: body.trim() }));
  return rows.length ? rows : text ? [{ label: "Analisa", text }] : [];
}

/** Pesan galat siklus memuat nama penyedia dan model, jadi isinya tidak ditampilkan. */
const logLines = (log: TradingAutopilotLogItem): Line[] =>
  log.status === "error"
    ? [{ label: "Keputusan", text: "Siklus AI gagal. Rinciannya ada di log engine." }]
    : analysisLines(log.analysis);

/** Log AI tidak membawa instrumen. Dipakai hanya bila aksinya atau teksnya menyebut tepat satu. */
export function logSymbol(log: TradingAutopilotLogItem): Symbol4 | undefined {
  for (const a of log.actions ?? []) {
    const s = typeof a["instrument"] === "string" ? symbolOf(a["instrument"]) : null;
    if (s) return s;
  }
  const text = log.analysis.toUpperCase().replaceAll("/", "");
  const named = SYMBOLS.filter((s) => text.includes(s));
  return named.length === 1 ? named[0] : undefined;
}

const GUARD = "autopilot-guard";
const idle = (a: Record<string, unknown>) => ["", "hold", "wait", "none"].includes(String(a["action"] ?? "").toLowerCase());
const secondsClock = (iso: string) => clock(iso, true);

export type Decision = Omit<AiFeedDecision, "id"> & { id: string; at: number };
export function logDecision(log: TradingAutopilotLogItem): Decision {
  const guard = log.providerLabel === GUARD;
  /* Catatan router menyebut model yang dipakai dan bukan aksi, jadi tidak ditampilkan dan tidak dihitung. */
  const receipts = (log.receipts ?? []).map(plain).filter((r) => r && !/^Router AI:/i.test(r));
  const acted = receipts.length > 0 || (log.actions ?? []).some((a) => !idle(a));
  const symbol = logSymbol(log);
  const bid = toNumber(log.priceBid);
  return {
    id: log.id,
    type: "decision",
    bot: "ai_autopilot",
    at: Date.parse(log.createdAt),
    time: secondsClock(log.createdAt),
    guard,
    decision:
      log.status === "error" ? "error" : log.status === "skipped" ? "skipped" : guard ? "guard" : acted ? "executed" : "hold",
    lines: logLines(log),
    actions: receipts,
    ...(symbol ? { symbol } : {}),
    ...(guard ? {} : { cycle: log.cycleNumber }),
    ...(bid ? { price: price(bid, log.priceBid!.split(".")[1]?.length ?? 0) } : {}),
  };
}

const SIGNAL: Record<string, AiFeedDecision["decision"]> = {
  SIGNAL_EXECUTED: "executed",
  PYRAMID_ADDED: "executed",
  PARTIAL_CLOSE: "executed",
  SIGNAL_SKIPPED: "skipped",
  ERROR: "error",
};
/** Keputusan bot Python dari log auditnya. Perubahan pengaturan bukan keputusan dan tetap di log audit. */
export const auditDecisions = (items: BotAuditItem[]): Decision[] =>
  items.flatMap((a) => {
    const decision = SIGNAL[a.eventType];
    if (!decision) return [];
    const symbol = symbolOf(a.instrument);
    const text = plain(a.message) || a.skipReason || a.eventType;
    return [
      {
        id: `audit-${a.id}`,
        type: "decision",
        bot: ownerOf(a),
        at: Date.parse(a.createdAt),
        time: secondsClock(a.createdAt),
        decision,
        lines: [
          { label: "Keputusan", text },
          ...(a.skipReason && a.skipReason !== text ? [{ label: "Alasan", text: a.skipReason }] : []),
        ],
        actions: [],
        ...(symbol ? { symbol } : {}),
      },
    ];
  });

export const auditText = (a: BotAuditItem) => {
  const text = plain(a.message) || a.skipReason || a.eventType;
  const s = symbolOf(a.instrument);
  return s && !text.includes(s) ? `${s}: ${text}` : text;
};

const mmss = (ms: number) => {
  const s = Math.max(0, Math.ceil(ms / 1000));
  const p = (n: number) => String(n).padStart(2, "0");
  return s >= 3600
    ? `${Math.floor(s / 3600)}:${p(Math.floor(s / 60) % 60)}:${p(s % 60)}`
    : `${p(Math.floor(s / 60))}:${p(s % 60)}`;
};

export const aiEnabled = (a: TradingAutopilotState) => a.config.enabled && a.phase !== "off";
/** Keadaan AI sekarang. Hitung mundur dan bilahnya memakai waktu siklus dari engine. */
export function liveState(a: TradingAutopilotState, active: Symbol4, now: number): AiLiveState {
  const doing = plain(a.currentActivity);
  if (a.running) return { state: "analyzing", symbol: active, note: doing || active, task: doing };
  if (!aiEnabled(a))
    return {
      state: "standby",
      symbol: active,
      note: a.haltActive ? "Kill switch aktif" : "Tidak memindai dan tidak mengawal",
      progress: 0,
    };
  if (a.config.scheduleEnabled && a.scheduleActiveNow === false) {
    const next = a.nextScheduledStartAt ? `Mulai ${clock(a.nextScheduledStartAt)} WIB` : "Menunggu jadwal";
    return { state: "scheduled", symbol: active, note: next, progress: 0 };
  }
  const state = a.activeGuardMode ? "guard" : "monitoring";
  const [from, to] = [Date.parse(a.lastCycleAt ?? ""), Date.parse(a.nextCycleAt ?? "")];
  if (!Number.isFinite(to)) return { state, symbol: active, note: doing || "Menunggu siklus berikutnya", progress: 0 };
  const countdown = mmss(to - now);
  const progress = to > from ? Math.max(0, Math.min(100, ((now - from) / (to - from)) * 100)) : 0;
  return { state, symbol: active, note: `Analisa berikutnya ${countdown}`, countdown, progress };
}

/** Kalimat keputusan terakhir, untuk HUD dan bilah ringkas. */
export function aiSummary(a: TradingAutopilotState): string | undefined {
  const last = newest(a).find((l) => l.providerLabel !== GUARD);
  const lines = last ? logLines(last) : [];
  return (lines.find((l) => l.label === "Keputusan")?.text ?? plain(a.lastSummary)) || undefined;
}
/** Engine ikut mencatat setiap posisi yang ditutup, termasuk oleh Anda atau bot, di log ini. Itu bukan keputusan AI. */
const isClosing = (l: TradingAutopilotLogItem) => l.providerLabel === "system" && l.status === "ok";
export const newest = (a: TradingAutopilotState) =>
  (a.recentLogs ?? []).filter((l) => !isClosing(l)).sort((x, y) => Date.parse(y.createdAt) - Date.parse(x.createdAt));

const KIND: Record<TradingAiPlanKind, string> = {
  pullback_bounce: "Pantulan",
  retest_breakout: "Uji ulang",
  breakout: "Breakout",
  sweep_reversal: "Sapuan",
};
export interface PlanView extends AiPlanCardProps {
  /** Titik entry untuk garis di chart. */
  entries: { side: "buy" | "sell"; price: number }[];
}
/** Rencana dari analisa terakhir yang membawanya. Hanya untuk instrumen aktif. */
export function planView(a: TradingAutopilotState, digits: number): PlanView | null {
  const log = newest(a).find((l) => l.planVisuals?.length);
  if (!log) return null;
  return { cycle: log.cycleNumber, madeAt: `${clock(log.createdAt)} WIB`, ...planRows(log.planVisuals!, digits) };
}
export function planRows(visuals: TradingAiPlanVisual[], digits: number): Pick<PlanView, "plans" | "entries"> {
  const f = (v: number | null | undefined) => price(v, digits);
  const rows = visuals.map((p) => {
    const zone = p.zoneLow != null && p.zoneHigh != null;
    const mid = zone ? (p.zoneLow! + p.zoneHigh!) / 2 : (p.trigger ?? null);
    const rr = riskReward(p.side, mid, p.sl, p.tp);
    return {
      mid,
      view: {
        side: p.side,
        kind: p.kind ? KIND[p.kind] : (p.label ?? "Rencana"),
        priority: p.priority === "alternative" ? "Alternatif" : p.priority === "primary" ? "Utama" : "",
        entry: zone && p.zoneLow !== p.zoneHigh ? `${f(p.zoneLow)} sampai ${f(p.zoneHigh)}` : f(mid ?? undefined),
        sl: f(p.sl),
        tp: f(p.tp),
        rr: price(rr, 1),
      },
    };
  });
  return {
    plans: rows.map((r) => r.view),
    entries: rows.flatMap((r) => (r.mid === null ? [] : [{ side: r.view.side, price: r.mid }])),
  };
}

export const byBots = (list: Decision[], bots: BotId[]) => list.filter((d) => bots.includes(groupOf(d.bot)));
