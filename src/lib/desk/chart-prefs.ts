import type { BotId, PriceChartProps } from "@/components/ui/types";
import type { TradingTimeframe } from "@/lib/api/types/trading";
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
  { id: "pat", group: MID, name: "Pola candle", detail: "Tweezer, Sweep", on: true },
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
  magnet: boolean;
}
export const DEFAULTS: ChartPrefs = {
  tf: "M5",
  series: "candles",
  on: Object.fromEntries(INDICATORS.map((i) => [i.id, i.on])) as ChartPrefs["on"],
  bots: ["ai_autopilot", "mm_hunter", "hyper_scalper", "trend_runner", "manual"],
  orders: true,
  history: true,
  plan: true,
  magnet: true,
};
const KEY = "nyxtrade.chart";
/** Isi yang tersimpan bisa berasal dari versi lama, jadi setiap nilai diperiksa. */
export function loadPrefs(): ChartPrefs {
  try {
    const v = JSON.parse(localStorage.getItem(KEY) ?? "{}") as Partial<ChartPrefs>;
    const flag = (k: "orders" | "history" | "plan" | "magnet") => (typeof v[k] === "boolean" ? v[k] : DEFAULTS[k]);
    return {
      tf: TIMEFRAMES.includes(v.tf!) ? v.tf! : DEFAULTS.tf,
      series: SERIES.includes(v.series!) ? v.series! : DEFAULTS.series,
      on: Object.fromEntries(
        INDICATORS.map((i) => [i.id, typeof v.on?.[i.id] === "boolean" ? v.on[i.id] : i.on]),
      ) as ChartPrefs["on"],
      bots: Array.isArray(v.bots) ? DEFAULTS.bots.filter((b) => v.bots!.includes(b)) : DEFAULTS.bots,
      orders: flag("orders"),
      history: flag("history"),
      plan: flag("plan"),
      magnet: flag("magnet"),
    };
  } catch {
    return DEFAULTS;
  }
}
export function savePrefs(p: ChartPrefs): boolean {
  try {
    localStorage.setItem(KEY, JSON.stringify(p));
    return true;
  } catch {
    return false;
  }
}
