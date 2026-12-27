/** Alarm harga, margin yang dinaikkan Exness, dan lot dari risiko. Semuanya hitungan murni. */
import type { InstrumentConditions, PriceAlarm } from "@/lib/api/types/trading";
import { toNumber, type Numeric } from "@/lib/format";

export const waiting = (items: PriceAlarm[] | undefined): PriceAlarm[] => (items ?? []).filter((a) => !a.triggeredAt);
/** Terbaru dulu. */
export const rung = (items: PriceAlarm[] | undefined): PriceAlarm[] =>
  (items ?? []).filter((a) => a.triggeredAt).sort((a, b) => Date.parse(b.triggeredAt!) - Date.parse(a.triggeredAt!));

const SOON = 24 * 3600_000;
const TIME = new Intl.DateTimeFormat("id-ID", { weekday: "short", hour: "2-digit", minute: "2-digit", timeZone: "Asia/Jakarta" });
const at = (iso: string) => `${TIME.format(new Date(iso)).replace(",", "")} WIB`;
export interface HighMargin {
  now: boolean;
  text: string;
}
/** Margin tinggi yang sedang berjalan atau mulai dalam 24 jam. Null bila tidak ada, atau bila Exness tidak mengirimnya. */
export function highMargin(c: Pick<InstrumentConditions, "higherMarginNow" | "higherMarginPeriods"> | undefined, now: number): HighMargin | null {
  const p = c?.higherMarginPeriods.find((x) => Date.parse(x.endsAt) > now && Date.parse(x.startsAt) - now < SOON);
  const lever = p?.leverage ? `, leverage 1:${p.leverage}` : "";
  if (p && Date.parse(p.startsAt) > now) return { now: false, text: `Margin tinggi ${at(p.startsAt)} sampai ${at(p.endsAt)}${lever}` };
  if (p) return { now: true, text: `Margin tinggi sampai ${at(p.endsAt)}${lever}` };
  return c?.higherMarginNow ? { now: true, text: "Margin sedang dinaikkan Exness" } : null;
}

export interface LotOf {
  /** Kelipatan lot terbesar yang risikonya tidak melebihi pilihan pengguna. 0 bila lot minimum pun sudah melebihinya. */
  lot: number;
  /** Risiko lot minimum. */
  least: number;
}
/** `perLot` adalah rugi satu lot bila Stop Loss kena, dalam mata uang yang sama dengan `risk`. */
export function lotFor(risk: number, perLot: number | null, o: { min: Numeric; max: Numeric; step: Numeric }): LotOf | null {
  const [min, max, step] = [toNumber(o.min) ?? 0.01, toNumber(o.max) ?? 200, toNumber(o.step) || 0.01];
  if (perLot === null || !(perLot > 0) || !(risk > 0)) return null;
  /* Sisa biner tidak boleh menurunkan satu langkah. */
  const steps = Math.floor(risk / perLot / step + 1e-9);
  const lot = Math.min(max, Number((steps * step).toFixed(6)));
  return { lot: lot + 1e-9 < min ? 0 : lot, least: min * perLot };
}

/** Nominal risiko dari persentase ekuitas, dalam mata uang akun. */
export function riskFromPct(pct: number, equity: Numeric): number | null {
  const eq = toNumber(equity);
  if (eq === null || !(eq > 0) || !(pct > 0)) return null;
  return Number(((pct / 100) * eq).toFixed(2));
}

/** Lot parsial untuk persentase tutup cepat (misal 25/50/75/100%), dibulatkan ke kelipatan broker. */
export function partialLot(full: number, pct: number, o: { min: Numeric; step: Numeric }): number {
  const [min, step] = [toNumber(o.min) ?? 0.01, toNumber(o.step) || 0.01];
  if (!(full > 0)) return 0;
  const max = Number(full.toFixed(6));
  if (pct >= 100 || max < min * 2 - 1e-9) return max;
  const cap = Number((Math.floor((max - min + 1e-9) / step) * step).toFixed(6));
  const raw = (max * pct) / 100;
  const steps = Math.max(1, Math.round(raw / step));
  const snapped = Number((steps * step).toFixed(6));
  return Math.min(Math.max(min, cap), Math.max(min, snapped));
}

export interface SpreadSpike {
  ratio: number;
  text: string;
}

/** Peringatan spread melebar bila spread sekarang >= 2x median 30 menit terakhir dari engine. */
export function spreadWarning(
  q: { spreadPrice?: string | null; spreadUsd?: string | null; medianSpreadPrice?: string | null; spreadRatio?: number | null } | null | undefined,
  digits = 2,
): SpreadSpike | null {
  if (!q) return null;
  const cur = toNumber(q.spreadPrice ?? q.spreadUsd);
  const med = toNumber(q.medianSpreadPrice);
  const ratio =
    typeof q.spreadRatio === "number" && Number.isFinite(q.spreadRatio)
      ? q.spreadRatio
      : cur !== null && med !== null && med > 0
        ? cur / med
        : null;
  if (ratio === null || ratio < 2) return null;
  const x = ratio.toFixed(1).replace(".", ",");
  const detail =
    cur !== null && med !== null
      ? ` (${cur.toFixed(digits).replace(".", ",")} vs normal ${med.toFixed(digits).replace(".", ",")})`
      : "";
  return { ratio, text: `Spread melebar ${x}x normal${detail}` };
}
