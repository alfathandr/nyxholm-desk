/** Analitik jurnal lanjutan: MAE/MFE, heatmap jam WIB × hari, dan papan perbandingan pembuat/bot. */
import type {
  JournalExcursion,
  JournalExcursionPoint,
  JournalGroup,
  JournalHeatCell,
  JournalSummary,
  JournalTrade,
} from "@/lib/api/types/journal";
import { toNumber } from "@/lib/format";

export const WIB_DAYS = [
  { key: "mon", short: "Sen", full: "Senin" },
  { key: "tue", short: "Sel", full: "Selasa" },
  { key: "wed", short: "Rab", full: "Rabu" },
  { key: "thu", short: "Kam", full: "Kamis" },
  { key: "fri", short: "Jum", full: "Jumat" },
  { key: "sat", short: "Sab", full: "Sabtu" },
  { key: "sun", short: "Min", full: "Minggu" },
] as const;

export const WIB_HOURS = ["00", "03", "06", "09", "12", "15", "18", "21"] as const;

const WIB_OFFSET_MS = 7 * 3_600_000;
const DAY_BY_UTC = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"] as const;

function mean(values: number[]): number | null {
  return values.length ? Math.round((values.reduce((a, b) => a + b, 0) / values.length) * 100) / 100 : null;
}

/** Hitung ringkasan MAE/MFE: memakai hitungan penuh server bila tersedia, fallback ke daftar trade. */
export function excursionOf(summary: JournalSummary, items: readonly JournalTrade[]): JournalExcursion {
  if (summary.excursion) return summary.excursion;
  const points: JournalExcursionPoint[] = [];
  const maeWinR: number[] = [];
  const mfeWinR: number[] = [];
  const maeLossR: number[] = [];
  const mfeLossR: number[] = [];
  const captures: number[] = [];
  let gaveBackCount = 0;
  let countR = 0;

  for (const t of [...items].reverse()) {
    const maeR = t.worst?.r ?? null;
    const mfeR = t.best?.r ?? null;
    const maeMoney = t.worst?.money ?? null;
    const mfeMoney = t.best?.money ?? null;
    if (maeR === null && mfeR === null && maeMoney === null && mfeMoney === null) continue;
    const net = toNumber(t.net) ?? 0;
    if (maeR !== null && mfeR !== null) {
      countR++;
      if (net > 0) {
        maeWinR.push(maeR);
        mfeWinR.push(mfeR);
      } else if (net < 0) {
        maeLossR.push(maeR);
        mfeLossR.push(mfeR);
      }
    }
    if (net < 0 && mfeR !== null && mfeR >= 1) gaveBackCount++;
    const mfeNum = toNumber(mfeMoney);
    if (net > 0 && mfeNum !== null && mfeNum > 0) {
      captures.push(Math.min(100, Math.max(0, (net / mfeNum) * 100)));
    }
    points.push({
      positionId: t.positionId,
      instrument: t.instrument,
      side: t.side,
      net: t.net,
      r: t.r,
      maeR,
      mfeR,
      maeMoney,
      mfeMoney,
    });
  }
  return {
    count: points.length,
    countR,
    avgMaeWinR: mean(maeWinR),
    avgMfeWinR: mean(mfeWinR),
    avgMaeLossR: mean(maeLossR),
    avgMfeLossR: mean(mfeLossR),
    avgCapturePct: captures.length ? Math.round((captures.reduce((a, b) => a + b, 0) / captures.length) * 10) / 10 : null,
    gaveBackCount,
    points: points.slice(-200),
  };
}

/** Catatan singkat dari data MAE/MFE (hanya ditulis bila sampel cukup). */
export function excursionNotes(ex: JournalExcursion): string[] {
  const out: string[] = [];
  if (ex.count < 3) return out;
  if (ex.avgCapturePct !== null && ex.avgCapturePct < 55) {
    out.push(
      `Rata-rata baru ${ex.avgCapturePct.toFixed(0)}% dari puncak profit yang berhasil diamankan. TP1 parsial atau Trailing Stop bisa membantu menjaga profit.`,
    );
  }
  if (ex.gaveBackCount >= 2) {
    out.push(
      `${ex.gaveBackCount} trade rugi sempat untung minimal +1R sebelum berbalik. Memindah SL ke entry setelah +1R dapat mengurangi kerugian.`,
    );
  }
  if (ex.countR >= 3 && ex.avgMaeWinR !== null) {
    const mae = ex.avgMaeWinR.toFixed(2).replace(".", ",");
    if (ex.avgMaeWinR >= 0.75) {
      out.push(`Trade menang sempat melawan rata-rata -${mae}R sebelum berbalik untung. Hindari memperketat SL terlalu dekat.`);
    } else if (ex.avgMaeWinR <= 0.45) {
      out.push(`Trade menang rata-rata hanya melawan -${mae}R sebelum berbalik untung. Jarak SL masih cukup longgar.`);
    }
  }
  return out;
}

export interface HeatmapView {
  cells: Map<string, JournalHeatCell>;
  maxAbs: number;
  hasWeekend: boolean;
  totalTrades: number;
}

/** Matriks heatmap WIB (hari × slot 3 jam WIB). */
export function heatmapOf(summary: JournalSummary, items: readonly JournalTrade[]): HeatmapView {
  let raw: JournalHeatCell[];
  if (summary.heatmap) {
    raw = summary.heatmap;
  } else {
    const by = new Map<string, { weekday: JournalHeatCell["weekday"]; hour: string; trades: number; wins: number; net: number }>();
    for (const t of items) {
      if (!t.openedAt) continue;
      const ms = Date.parse(t.openedAt);
      if (!Number.isFinite(ms)) continue;
      const w = new Date(ms + WIB_OFFSET_MS);
      const weekday = DAY_BY_UTC[w.getUTCDay()]!;
      const hour = String(Math.floor(w.getUTCHours() / 3) * 3).padStart(2, "0");
      const k = `${weekday}:${hour}`;
      const cur = by.get(k) ?? { weekday, hour, trades: 0, wins: 0, net: 0 };
      const n = toNumber(t.net) ?? 0;
      cur.trades++;
      if (n > 0) cur.wins++;
      cur.net += n;
      by.set(k, cur);
    }
    raw = [...by.values()].map((c) => ({ ...c, net: c.net.toFixed(2) }));
  }
  const cells = new Map<string, JournalHeatCell>();
  let maxAbs = 0;
  let hasWeekend = false;
  let totalTrades = 0;
  for (const c of raw) {
    cells.set(`${c.weekday}:${c.hour}`, c);
    maxAbs = Math.max(maxAbs, Math.abs(toNumber(c.net) ?? 0));
    if (c.weekday === "sat" || c.weekday === "sun") hasWeekend = true;
    totalTrades += c.trades;
  }
  return { cells, maxAbs, hasWeekend, totalTrades };
}

export interface BotComparisonRow {
  botId: string;
  trades: number;
  wins: number;
  winRate: number | null;
  profitFactor: number | null;
  expectancy: string | null;
  averageR: number | null;
  maxDrawdown: string;
  net: string;
}

/** Papan perbandingan performa per pembuat (Manual, AI Autopilot, dan tiap Bot Python). */
export function botBoardOf(summary: JournalSummary, items: readonly JournalTrade[]): BotComparisonRow[] {
  const byItems = new Map<string, JournalTrade[]>();
  for (const t of [...items].reverse()) {
    const list = byItems.get(t.botId);
    if (list) list.push(t);
    else byItems.set(t.botId, [t]);
  }
  return summary.groups.bot.map((g: JournalGroup): BotComparisonRow => {
    const own = byItems.get(g.key) ?? [];
    const fallback = () => {
      let won = 0;
      let lost = 0;
      let total = 0;
      let peak = 0;
      let drop = 0;
      for (const t of own) {
        const n = toNumber(t.net) ?? 0;
        if (n > 0) won += n;
        else if (n < 0) lost += -n;
        total += n;
        peak = Math.max(peak, total);
        drop = Math.max(drop, peak - total);
      }
      return {
        profitFactor: lost > 0 ? Math.round((won / lost) * 100) / 100 : null,
        maxDrawdown: drop.toFixed(2),
      };
    };
    const fb = g.profitFactor === undefined || g.maxDrawdown === undefined ? fallback() : null;
    const netNum = toNumber(g.net) ?? 0;
    return {
      botId: g.key,
      trades: g.trades,
      wins: g.wins,
      winRate: g.winRate !== undefined ? g.winRate : g.trades ? g.wins / g.trades : null,
      profitFactor: g.profitFactor !== undefined ? g.profitFactor : fb!.profitFactor,
      expectancy: g.expectancy !== undefined ? g.expectancy : g.trades ? (netNum / g.trades).toFixed(2) : null,
      averageR: g.averageR,
      maxDrawdown: g.maxDrawdown ?? fb!.maxDrawdown,
      net: g.net,
    };
  });
}
