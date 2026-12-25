import type { Candle } from "@/components/ui/types";
import type { TradingCandlesWithStructures, TradingTimeframe } from "@/lib/api/types/trading";
import type { ChartPrefs } from "./chart-prefs";
import { bollinger, ema, macd, rsi, sma, vwap } from "./indicators";
import { analysisOf, type Analysis } from "./market";
import { patternsOf, shapesOf } from "./patterns";

type Full = Pick<TradingCandlesWithStructures, "dailyPivot" | "structures"> | undefined;
/** Pola candle dan level untuk SL dan TP-nya. Tidak bergantung pada lapisan yang sedang dinyalakan. */
export function patternsIn(full: Full, candles: Candle[], tf: TradingTimeframe, a: Analysis = analysisOf(full, candles)) {
  const levels = [...a.pivots, ...a.liquidity, ...a.profile];
  /* Di M1 pola candle terlalu banyak yang palsu, jadi tidak dihitung, sama dengan server. */
  const shapes = tf === "M1" ? [] : shapesOf(candles, { levels: levels.map((l) => l.price), zones: a.zones });
  return { levels, patterns: patternsOf(candles, [...a.patterns, ...shapes]) };
}

/** Indikator dan lapisan analisa yang menyala, siap dipasang ke PriceChart. */
export function layersOf(full: Full, candles: Candle[], on: ChartPrefs["on"], tf: TradingTimeframe) {
  const a = analysisOf(full, candles);
  const v = on.vwap ? vwap(candles) : null;
  return {
    emas: on.ema
      ? [
          { speed: "fast" as const, data: ema(candles, 20) },
          { speed: "mid" as const, data: ema(candles, 50) },
        ]
      : [],
    smas: on.sma ? [sma(candles, 50)] : [],
    ...(on.bb ? { bands: bollinger(candles) } : {}),
    ...(v ? { vwap: v } : {}),
    ...(on.rsi ? { rsi: rsi(candles) } : {}),
    ...(on.macd ? { macd: macd(candles) } : {}),
    levels: [...(on.pivot ? a.pivots : []), ...(on.liq ? a.liquidity : []), ...(on.vp ? a.profile : [])],
    patterns: on.pat ? patternsIn(full, candles, tf, a).patterns : [],
    zones: on.fvg ? a.zones.map((z) => ({ ...z, label: `FVG ${tf}` })) : [],
  };
}
