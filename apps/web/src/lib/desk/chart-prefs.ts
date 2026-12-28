import type { BotId, PriceChartProps } from "@/components/ui/types";
import type { TradingTimeframe } from "@/lib/api/types/trading";
import type { Space } from "./drawings";
import { TIMEFRAMES } from "./market";

export type SeriesKind = NonNullable<PriceChartProps["series"]>;
export const SERIES: SeriesKind[] = ["candles", "hollow", "bars", "line", "area"];
export const SERIES_NAME: Record<SeriesKind, string> = {
  candles: "Candles",
  hollow: "Hollow",
  bars: "Bars",
  line: "Line",
  area: "Area",
};

const TOP = "Overlay";
const MID = "Struktur dan likuiditas";
const LOW = "Panel bawah";
export const INDICATORS = [
  { id: "ema", group: TOP, name: "EMA", detail: "20, 50", on: true },
  { id: "sma", group: TOP, name: "SMA", detail: "50", on: false },
  { id: "bb", group: TOP, name: "Bollinger Bands", detail: "20, 2", on: false },
  { id: "vwap", group: TOP, name: "VWAP", detail: "Anchor 07:00 WIB", on: false },
  { id: "pivot", group: TOP, name: "Pivot Fibonacci harian", detail: "P, R1 sampai R3, S1 sampai S3", on: true },
  { id: "fvg", group: MID, name: "Fair Value Gap", detail: "Zona aktif", on: true },
  { id: "liq", group: MID, name: "Zona likuiditas", detail: "EQH, EQL, PDH, PDL, sesi", on: true },
  { id: "pat", group: MID, name: "Pola candle", detail: "Sweep, Engulfing, Tweezer, Hammer", on: true },
  { id: "vp", group: MID, name: "Volume Profile", detail: "POC, VAH, VAL, pPOC", on: true },
  { id: "vpvr", group: MID, name: "VPVR", detail: "24 baris", on: true },
  { id: "wall", group: MID, name: "Whale Walls", detail: "BTCUSD dan ETHUSD", on: true },
  { id: "vol", group: LOW, name: "Volume", detail: "20", on: true },
  { id: "rsi", group: LOW, name: "RSI", detail: "14", on: false },
  { id: "macd", group: LOW, name: "MACD", detail: "12, 26, 9", on: false },
] as const;
export type IndicatorId = (typeof INDICATORS)[number]["id"];

export interface ChartPrefs {
  tf: TradingTimeframe;
  series: SeriesKind;
  on: Record<IndicatorId, boolean>;
  bots: BotId[];
  orders: boolean;
  history: boolean;
  plan: boolean;
  /** Rekomendasi entry. Mati sampai dinyalakan sendiri. */
  hint: boolean;
  magnet: boolean;
  /** Order cepat langsung membawa SL dan TP. */
  guard: boolean;
  /** Pintasan keyboard di Terminal desktop. */
  shortcuts: boolean;
  /** Legenda simbol. Kosong berarti belum dipilih: tampil di desktop, tertutup di ponsel dan tablet. */
  guide: boolean | null;
}
export const DEFAULTS: ChartPrefs = {
  tf: "M5",
  series: "candles",
  on: Object.fromEntries(INDICATORS.map((i) => [i.id, i.on])) as ChartPrefs["on"],
  bots: ["ai_autopilot", "mm_hunter", "trend_runner", "custom", "manual"],
  orders: true,
  history: true,
  plan: true,
  hint: false,
  magnet: true,
  guard: false,
  shortcuts: true,
  guide: null,
};
const keyOf = (space: Space) => `nyxtrade.${space}chart`;
/** Isi yang tersimpan bisa berasal dari versi lama, jadi setiap nilai diperiksa. */
export function loadPrefs(space: Space = ""): ChartPrefs {
  try {
    const v = JSON.parse(localStorage.getItem(keyOf(space)) ?? "{}") as Partial<ChartPrefs> & { v?: number };
    const flag = (k: "orders" | "history" | "plan" | "hint" | "magnet" | "guard" | "shortcuts") =>
      typeof v[k] === "boolean" ? v[k] : DEFAULTS[k];
    return {
      tf: TIMEFRAMES.includes(v.tf!) ? v.tf! : DEFAULTS.tf,
      series: SERIES.includes(v.series!) ? v.series! : DEFAULTS.series,
      on: Object.fromEntries(
        INDICATORS.map((i) => [i.id, typeof v.on?.[i.id] === "boolean" ? v.on[i.id] : i.on]),
      ) as ChartPrefs["on"],
      /* Pilihan yang disimpan sebelum ada bot impor tidak menyebutnya, jadi bukan berarti disembunyikan. */
      bots: Array.isArray(v.bots) ? DEFAULTS.bots.filter((b) => v.bots!.includes(b) || (b === "custom" && !(v.v! >= 2))) : DEFAULTS.bots,
      orders: flag("orders"),
      history: flag("history"),
      plan: flag("plan"),
      /* Sebelum versi 3 nilainya menyala secara bawaan, jadi yang tersimpan bukan pilihan pengguna. */
      hint: (v.v ?? 0) >= 3 ? flag("hint") : DEFAULTS.hint,
      magnet: flag("magnet"),
      guard: flag("guard"),
      shortcuts: flag("shortcuts"),
      guide: typeof v.guide === "boolean" ? v.guide : null,
    };
  } catch {
    return DEFAULTS;
  }
}
/** Legenda diingat langsung, tanpa ikut menyimpan pilihan lain yang belum disimpan. */
export const saveGuide = (guide: boolean, space: Space = ""): boolean => savePrefs({ ...loadPrefs(space), guide }, space);
/** Tombol Rekomendasi Entry juga diingat langsung, karena notifikasinya mengikuti tombol ini. */
export const saveHint = (hint: boolean, space: Space = ""): boolean => savePrefs({ ...loadPrefs(space), hint }, space);
export function savePrefs(p: ChartPrefs, space: Space = ""): boolean {
  try {
    localStorage.setItem(keyOf(space), JSON.stringify({ ...p, v: 3 }));
    return true;
  } catch {
    return false;
  }
}
