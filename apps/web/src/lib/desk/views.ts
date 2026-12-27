"use client";

/** Gabungan data dan adaptor yang dipakai lebih dari satu layar. */
import { useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { groupOf } from "@/components/ui/bot-id";
import type { BotId } from "@/components/ui/types";
import { ApiError } from "@/lib/api/http";
import { clock } from "@/lib/format";
import { useAdmin } from "@/lib/session";
import { aiBot, profiles, pythonBot, riskItems, type BotView } from "./account";
import { modeOf, symbolOf } from "./base";
import {
  useAccount,
  useAccounts,
  useActiveSymbol,
  useActivities,
  useAutopilot,
  useBots,
  useDesk,
  useExposure,
  useHistory,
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

const QUIET = 10_000;
/* Satu detak untuk semua komponen. React hanya merender ulang saat basi berganti, bukan setiap detik. */
const watchers = new Set<() => void>();
let beat: ReturnType<typeof setInterval> | undefined;
function onBeat(f: () => void) {
  watchers.add(f);
  beat ??= setInterval(() => watchers.forEach((w) => w()), 1000);
  return () => {
    watchers.delete(f);
    if (watchers.size) return;
    clearInterval(beat);
    beat = undefined;
  };
}
const isQuiet = () => lastPriceAt() > 0 && Date.now() - lastPriceAt() > QUIET;
export interface Condition {
  /** Untuk pita peringatan. Null bila semua berjalan biasa. */
  alert: string | null;
  /** Tidak ada jalan ke server. Cukup untuk memilih akun dan instrumen, yang tidak butuh akun Exness. */
  offline: string | null;
  /** Alasan semua aksi dan chat terkunci: tidak ada jalan ke server, atau belum ada akun Exness. */
  lock: string | null;
  /**
   * Alasan order baru dan perubahan SL/TP terkunci. Lebih ketat: harga di layar harus harga sekarang.
   * Menutup posisi, membatalkan order, dan mematikan bot hanya memakai `lock`, karena mengurangi risiko.
   */
  orderLock: string | null;
}
export function useCondition(): Condition {
  const link = useLink();
  const status = useStatus().data;
  const quiet = useSyncExternalStore(onBeat, isQuiet, () => false);
  const at = lastPriceAt();
  const open = status?.marketHours?.isOpen !== false;
  const text = !link.online
    ? "Anda sedang offline. Angka di layar adalah data terakhir."
    : link.socket === "retrying" || link.socket === "stopped"
      ? "Harga langsung terputus. Menyambung ulang."
      : open && status && (status.quote?.isStale || quiet)
        ? `Harga basi.${at ? ` Terakhir ${clock(at, true)} WIB.` : ""}`
        : null;
  const offline = !link.online ? text : null;
  const account = status?.mode === "none" ? "Belum ada akun Exness yang terhubung." : null;
  return {
    alert: text,
    offline,
    lock: offline ?? account,
    orderLock: text ?? account ?? (!status || !link.synced ? "Menyambung ke harga langsung." : null),
  };
}
export const useLock = () => useCondition().lock;
export const useOffline = () => useCondition().offline;
export const useNoAccount = () => useStatus().data?.mode === "none";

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

const LIST: BotId[] = ["ai_autopilot", "mm_hunter", "trend_runner", "custom"];
const rank = (b: BotView) => LIST.indexOf(groupOf(b.bot));
/** Pengawasan posisi oleh AI memakai biaya AI, jadi hanya ada untuk admin. */
function withoutAi({ aiGuard: _, ...b }: BotView): BotView {
  if (!("aiGuard" in b.settings)) return b;
  const { aiGuard: _g, ...settings } = b.settings;
  return { ...b, settings };
}
export function useBotViews(): BotView[] {
  const desk = useDesk();
  const bots = useBots().data?.items;
  const ai = useAutopilot().data;
  const history = useHistory().data?.items;
  const positions = usePositions().data?.items;
  const active = useActiveSymbol();
  const mode = useMode();
  const admin = useAdmin();
  return useMemo(
    () =>
      [
        ...(ai ? [{ ...aiBot(desk, ai, history ?? [], positions ?? [], active), ...(mode ? { mode } : {}) }] : []),
        ...(bots ?? []).map((b) => (admin ? pythonBot(b, modeOf(desk)) : withoutAi(pythonBot(b, modeOf(desk))))),
      ].sort((a, b) => rank(a) - rank(b)),
    [desk, bots, ai, history, positions, active, mode, admin],
  );
}
export const activeText = (bots: BotView[], killed: boolean) =>
  killed ? "Kill switch aktif" : bots.length ? `${bots.filter((b) => b.enabled).length} dari ${bots.length} bot aktif` : "";

export function useRisk() {
  return riskItems(useDesk(), useLimits().data, usePositions().data?.items.length, useExposure().data);
}

export function useProfiles() {
  const mode = useStatus().data?.mode;
  const accounts = useAccounts().data;
  const account = useAccount().data;
  return useMemo(
    () => (mode ? profiles(mode, accounts?.accounts ?? [], accounts?.envAccount ?? null, account) : null),
    [mode, accounts, account],
  );
}
export function useMode() {
  const m = useStatus().data?.mode;
  const list = useAccounts();
  const desk = useDesk();
  return m === "real" && (list.data || list.isError) ? modeOf(desk) : null;
}
