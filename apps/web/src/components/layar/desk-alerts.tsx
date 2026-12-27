"use client";

import { botOf } from "@/components/ui/bot-id";
import { useEffect, useMemo, useRef } from "react";
import { tradingApi } from "@/lib/api/trading";
import type { TradingPosition } from "@/lib/api/types/trading";
import { cash, ownerOf, symbolOf } from "@/lib/desk/base";
import { useAccount, useAlarms, useChart, useDesk, useInstruments, usePositions, useSignal } from "@/lib/desk/data";
import { EXIT } from "@/lib/desk/orders";
import { settle } from "@/lib/desk/signal";
import type { Tone } from "@/lib/desk/sound";
import { price, toNumber } from "@/lib/format";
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
      /* Posisi yang dibuka sendiri tidak diberitahukan. Yang diberitahukan hanya level yang kena. */
      if (old.has(p.id) || !fresh(p.openedAt) || ownerOf(p) === "manual") continue;
      push({
        tone: "open",
        title: `${of(p)}: posisi ${p.side === "buy" ? "Buy" : "Sell"} terbuka`,
        text: `${botOf(ownerOf(p)).name} · Entry ${price(p.openPrice, p.openPrice.split(".")[1]?.length ?? 2)}`,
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
              text: `${botOf(ownerOf(p)).name} · ${cash(money.current, h.netPnl)}`,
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

/** Alarm harga yang baru berbunyi, dan level margin yang baru turun melewati batas. WhatsApp-nya dikirim server. */
function LimitAlerts({ push }: { push: Push }) {
  const data = useAlarms(true).data;
  const account = useAccount().data;
  const told = useRef<Set<string> | null>(null);
  useEffect(() => {
    if (!data) return;
    const done = data.items.filter((a) => a.triggeredAt);
    const old = told.current;
    told.current = new Set(done.map((a) => a.id + a.triggeredAt));
    if (!old) return;
    for (const a of done)
      if (!old.has(a.id + a.triggeredAt) && fresh(a.triggeredAt!))
        push({
          tone: "open",
          title: `${a.instrument}: alarm ${price(a.price, a.price.split(".")[1]?.length ?? 0)} tercapai`,
          text: a.triggeredPrice ? `Harga sekarang ${price(a.triggeredPrice, a.triggeredPrice.split(".")[1]?.length ?? 0)}` : "",
        });
  }, [data, push]);
  const limit = data?.marginLevelPct ?? null;
  const level = toNumber(account?.marginLevelPct);
  const warned = useRef(false);
  useEffect(() => {
    if (limit === null || !account) return;
    /* Harus pulih sedikit di atas batas sebelum diperingatkan lagi, sama dengan server. */
    if (level === null || level > limit * 1.1) warned.current = false;
    else if (level <= limit && !warned.current) {
      warned.current = true;
      push({
        tone: "loss",
        title: "Margin menipis",
        text: `Level margin ${price(level, 0)}%. Stop out di ${price(account.stopOutLevelPct, 0)}%.`,
      });
    }
  }, [limit, level, account, push]);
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

export const DeskAlerts = () => <Alerts useFeed={useFeed} useHint={useHint} extra={(push) => 
      <>
        <PositionAlerts push={push} />
        <LimitAlerts push={push} />
      </>
    } />;
