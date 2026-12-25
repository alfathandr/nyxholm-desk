"use client";

import { useEffect, useMemo, useRef } from "react";
import { BOTS } from "@/components/ui/base";
import { tradingApi } from "@/lib/api/trading";
import { alertStore } from "@/lib/desk/alerts";
import type { TradingPosition } from "@/lib/api/types/trading";
import { cash, ownerOf, symbolOf } from "@/lib/desk/base";
import { useChart, useDesk, useInstruments, usePositions, useSignal } from "@/lib/desk/data";
import { EXIT } from "@/lib/desk/orders";
import { settle } from "@/lib/desk/signal";
import { play, type Tone } from "@/lib/desk/sound";
import { price } from "@/lib/format";
import { Alerts, type Push, type UseFeed, type UseHint } from "./alerts";

const useFeed: UseFeed = (sym, tf) => {
  const { candles, full } = useChart(sym, tf, undefined, true);
  const { quote, digits } = useInstruments().find((i) => i.symbol === sym)!;
  return { candles, full, digits, spread: quote ? Math.max(0, quote.ask - quote.bid) : 0 };
};

/** Kejadian yang lebih tua dari ini tidak diberitahukan, misalnya setelah ganti akun atau halaman dibuka lagi. */
const FRESH = 120_000;
const fresh = (at: string) => Math.abs(Date.now() - Date.parse(at)) < FRESH;
/** Riwayat menyusul beberapa saat setelah posisinya hilang. */
const TRIES = [1500, 5000, 12_000];
const TONE: Partial<Record<string, Tone>> = { TP: "profit", BE: "profit", SL_PLUS: "profit", SL: "loss" };
const WHY: Partial<Record<string, string>> = { TP: "kena TP", BE: "kena BE", SL_PLUS: "kena SL+", SL: "kena SL" };

/** Posisi yang terbuka dan yang ditutup oleh BE, SL+, TP, atau SL. */
function PositionAlerts({ push }: { push: Push }) {
  const items = usePositions(true).data?.items;
  const desk = useDesk();
  const money = useRef(desk);
  useEffect(() => {
    money.current = desk;
  }, [desk]);
  const before = useRef<Map<string, TradingPosition> | null>(null);
  const told = useRef(new Set<string>());
  const timers = useRef(new Set<ReturnType<typeof setTimeout>>());
  useEffect(() => {
    const all = timers.current;
    return () => all.forEach(clearTimeout);
  }, []);
  useEffect(() => {
    if (!items) return;
    const old = before.current;
    before.current = new Map(items.map((p) => [p.id, p]));
    if (!old) return;
    const of = (p: TradingPosition) => symbolOf(p.instrument) ?? p.instrument;
    for (const p of items) {
      if (old.has(p.id) || !fresh(p.openedAt)) continue;
      /* Order dari layar ini sudah punya pesannya sendiri, jadi cukup suaranya. */
      if (ownerOf(p) === "manual") {
        if (alertStore().read().sound) play("open");
      } else
        push({
          tone: "open",
          title: `${of(p)}: posisi ${p.side === "buy" ? "Buy" : "Sell"} terbuka`,
          text: `${BOTS[ownerOf(p)].name} · Entry ${price(p.openPrice, p.openPrice.split(".")[1]?.length ?? 2)}`,
        });
    }
    const left = [...old.values()].filter((p) => Number(items.find((q) => q.id === p.id)?.volume ?? 0) < Number(p.volume));
    if (!left.length) return;
    const look = (n: number, wait: TradingPosition[]) => {
      const t = setTimeout(async () => {
        timers.current.delete(t);
        const r = await tradingApi.history({ limit: 20 }).catch(() => null);
        const rest = wait.filter((p) => {
          const h = r?.items.find(
            (x) => x.positionId === p.id && x.exitReason && !told.current.has(x.id) && x.kind !== "open" && fresh(x.timestamp),
          );
          if (!h) return true;
          told.current.add(h.id);
          const exit = EXIT[h.exitReason!];
          const tone = TONE[exit];
          if (tone)
            push({
              tone,
              title: `${of(p)}: posisi ${p.side === "buy" ? "Buy" : "Sell"} ${WHY[exit]}`,
              text: `${BOTS[ownerOf(p)].name} · ${cash(money.current, h.netPnl)}`,
            });
          return false;
        });
        if (rest.length && n + 1 < TRIES.length) look(n + 1, rest);
      }, TRIES[n]);
      timers.current.add(t);
    };
    look(0, left);
  }, [items, push]);
  return null;
}

/** Dihitung server walaupun kotaknya sedang disembunyikan. SL dan TP dicek juga dari harga yang berjalan. */
const useHint: UseHint = (sym) => {
  const view = useInstruments().find((i) => i.symbol === sym)!;
  const { candles } = useChart(sym, "M5", undefined, true);
  const found = useSignal(view, true, true).data?.signal;
  const signal = useMemo(() => found && settle(found, candles, view.quote), [found, candles, view.quote]);
  return { signal, digits: view.digits };
};

export const DeskAlerts = () => <Alerts useFeed={useFeed} useHint={useHint} extra={(push) => <PositionAlerts push={push} />} />;
