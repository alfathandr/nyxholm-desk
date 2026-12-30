"use client";

import { useMemo } from "react";
import { Alerts, type UseFeed, type UseHint } from "@/components/layar/alerts";
import type { Candle } from "@/components/ui/types";
import type { PublicChartResponse } from "@/lib/api/public";
import type { TradingTimeframe } from "@/lib/api/types/trading";
import { symbolOf } from "@/lib/desk/base";
import { candlesOf, wallsOf, withPrice } from "@/lib/desk/market";
import { settle } from "@/lib/desk/signal";
import { signalFrom } from "@/lib/tamu";
import { toNumber } from "@/lib/format";
import { useGuestChart } from "./data";

export const guestCandles = (d: PublicChartResponse | undefined, tf: TradingTimeframe): Candle[] =>
  withPrice(candlesOf(d), toNumber(d?.quote?.bid), Date.parse(d?.quote?.sourceTimestamp ?? "") / 1000 || 0, tf);
export const digitsFrom = (d: PublicChartResponse | undefined) => d?.items.at(-1)?.close.split(".")[1]?.length ?? 2;

const useFeed: UseFeed = (sym, tf) => {
  const query = useGuestChart(sym, tf, true);
  const full = symbolOf(query.data?.instrument) === sym ? query.data : undefined;
  const candles = useMemo(() => guestCandles(full, tf), [full, tf]);
  const q = full?.quote;
  const walls = useMemo(
    () => (full?.whaleWalls ? wallsOf({ supported: true, whaleWalls: full.whaleWalls }) : undefined),
    [full?.whaleWalls],
  );
  return { candles, full, digits: digitsFrom(full), spread: q ? Math.max(0, Number(q.ask) - Number(q.bid)) : 0, walls };
};
const useHint: UseHint = (sym) => {
  const data = useGuestChart(sym, "M5", true).data;
  const full = symbolOf(data?.instrument) === sym ? data : undefined;
  const candles = useMemo(() => guestCandles(full, "M5"), [full]);
  const sent = signalFrom(full);
  const q = full?.quote;
  return {
    signal: sent && settle(sent, candles, q ? { bid: Number(q.bid), ask: Number(q.ask) } : null),
    digits: digitsFrom(full),
  };
};
/** Pilihan notifikasi tamu disimpan di perangkat tamu itu sendiri, dan hanya memuat pola candle dan Rekomendasi Entry. */
export const GuestAlerts = () => <Alerts space="tamu." useFeed={useFeed} useHint={useHint} />;
