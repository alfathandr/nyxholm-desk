"use client";

/** Gabungan data dan adaptor yang dipakai lebih dari satu layar. */
import { useEffect, useMemo, useState } from "react";
import type { BotId, Symbol4 } from "@/components/ui/types";
import { ApiError } from "@/lib/api/http";
import { clock } from "@/lib/format";
import { aiBot, profiles, pythonBot, riskItems, type BotView } from "./account";
import { accountMode, symbolOf } from "./base";
import {
  useAccount,
  useAccounts,
  useActiveSymbol,
  useActivities,
  useAutopilot,
  useBots,
  useDemoProfile,
  useDesk,
  useExposure,
  useHistory,
  useInstruments,
  useLimits,
  useOrders,
  usePositions,
  useStatus,
} from "./data";
import { lastPriceAt, useLink } from "./link";
import { pendingViews, positionView, tradeViews, type PositionView } from "./orders";

export function useNow(ms = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}

/** Pesan engine apa adanya. Kegagalan jaringan tidak punya pesan, jadi diberi kalimat umum. */
export const reasonOf = (e: unknown): string =>
  e instanceof ApiError && e.message ? e.message : "Server Nyxholm tidak menjawab.";

/** Semua aksi yang mengubah akun, order, atau bot belum dipasang di versi ini. */
const READ_ONLY = "Aksi masih terkunci di versi ini.";
const QUIET = 10_000;
export interface Condition {
  /** Untuk pita peringatan. Null bila semua berjalan biasa. */
  alert: string | null;
  reload: boolean;
  /** Alasan semua aksi terkunci. */
  lock: string;
}
export function useCondition(): Condition {
  const link = useLink();
  const status = useStatus().data;
  const now = useNow();
  const at = lastPriceAt();
  const open = status?.marketHours?.isOpen !== false;
  const text = !link.online
    ? "Anda sedang offline. Angka di layar adalah data terakhir."
    : link.accessExpired
      ? "Sesi Cloudflare Access habis."
      : link.socket === "retrying" || link.socket === "stopped"
        ? "Harga langsung terputus. Menyambung ulang."
        : open && status && (status.quote?.isStale || (at > 0 && now - at > QUIET))
          ? `Harga basi.${at ? ` Terakhir ${clock(at, true)} WIB.` : ""}`
          : null;
  return { alert: text, reload: link.accessExpired, lock: text ?? READ_ONLY };
}
export const useLock = () => useCondition().lock;

export function usePositionViews(): PositionView[] {
  const desk = useDesk();
  const items = usePositions().data?.items;
  const bots = useBots().data?.items;
  const now = useNow(15_000);
  const activity = useActivities(
    useMemo(() => [...new Set((items ?? []).flatMap((p) => symbolOf(p.instrument) ?? []))], [items]),
  );
  return useMemo(() => {
    const guarded = new Set<string>((bots ?? []).filter((b) => b.aiAutopilot?.enabled).map((b) => b.botId));
    return (items ?? []).map((p) => {
      const s = symbolOf(p.instrument);
      return positionView(desk, p, s ? activity[s] : undefined, guarded, now);
    });
  }, [items, bots, activity, desk, now]);
}

export function usePending() {
  const desk = useDesk();
  const orders = useOrders().data?.items;
  return useMemo(() => pendingViews(desk, orders ?? []), [desk, orders]);
}
export function useTrades() {
  const desk = useDesk();
  const items = useHistory().data?.items;
  return useMemo(() => tradeViews(desk, items ?? []), [desk, items]);
}

const LIST: BotId[] = ["ai_autopilot", "mm_hunter", "hyper_scalper", "trend_runner"];
export function useBotViews(): BotView[] {
  const desk = useDesk();
  const bots = useBots().data?.items;
  const ai = useAutopilot().data;
  const history = useHistory().data?.items;
  const positions = usePositions().data?.items;
  const active = useActiveSymbol();
  const mode = useMode();
  return useMemo(
    () =>
      [
        ...(ai ? [{ ...aiBot(desk, ai, history ?? [], positions ?? [], active), ...(mode ? { mode } : {}) }] : []),
        ...(bots ?? []).map(pythonBot),
      ].sort((a, b) => LIST.indexOf(a.bot) - LIST.indexOf(b.bot)),
    [desk, bots, ai, history, positions, active, mode],
  );
}
export const activeText = (bots: BotView[], killed: boolean) =>
  killed ? "Kill switch aktif" : bots.length ? `${bots.filter((b) => b.enabled).length} dari ${bots.length} bot aktif` : "";

export function useRisk() {
  return riskItems(useAutopilot().data, useLimits().data, usePositions().data?.items.length, useExposure().data);
}

export function useProfiles() {
  const mode = useStatus().data?.mode;
  const accounts = useAccounts().data;
  const demo = useDemoProfile().data;
  const account = useAccount().data;
  return useMemo(
    () => (mode ? profiles(mode, accounts?.accounts ?? [], accounts?.envAccount ?? null, demo, account) : null),
    [mode, accounts, demo, account],
  );
}
export function useMode() {
  const m = useStatus().data?.mode;
  return m ? accountMode(m) : null;
}
export const useInstrument = (s: Symbol4 | null) => useInstruments().find((i) => i.symbol === s) ?? null;
