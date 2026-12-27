/** Sambungan harga langsung. Semua pesannya masuk ke cache yang sama dengan jawaban REST. */
import type { QueryClient } from "@tanstack/react-query";
import { useSyncExternalStore } from "react";
import type { TradingWsMessage } from "@/lib/api/types/market";
import type { TradingStatus } from "@/lib/api/types/trading";
import { openSocket, type SocketState } from "@/lib/api/ws";
import { keys } from "./keys";
import { named } from "./owners";

export interface Link {
  socket: SocketState;
  online: boolean;
  /** Data REST sudah dimuat ulang sejak sambungan terakhir terbuka. */
  synced: boolean;
}
const START: Link = { socket: "connecting", online: true, synced: false };
let state = START;
const listeners = new Set<() => void>();
function set(next: Partial<Link>): void {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}
/** Pindah tab sebentar tidak perlu menyambung ulang. */
const AWAY = 30_000;
const CRITICAL_KEYS = [keys.status, keys.account, keys.positions, keys.orders] as const;
/** Jam perangkat saat harga segar terakhir diterima. 0 bila belum ada. */
let priceAt = 0;
export const lastPriceAt = () => priceAt;
export const linkState = () => state;
export const useLink = (): Link =>
  useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => void listeners.delete(l);
    },
    linkState,
    () => START,
  );

export function startLink(qc: QueryClient): () => void {
  let waiting: TradingWsMessage = { type: "tick" };
  let frame = 0;
  let run = 0;

  /* Tick bisa datang lebih cepat daripada layar. Hanya nilai terakhir per frame yang ditulis. */
  const flush = () => {
    frame = 0;
    const m = waiting;
    waiting = { type: "tick" };
    if (m.status || m.quote)
      qc.setQueryData<TradingStatus>(keys.status, (old) => {
        const base = m.status ?? old;
        const quote = m.quote ?? base?.quote;
        return base && { ...base, ...(quote ? { quote } : {}) };
      });
    if (m.account) qc.setQueryData(keys.account, m.account);
    const mode = m.account?.mode ?? qc.getQueryData<TradingStatus>(keys.status)?.mode;
    if (m.positions && mode) qc.setQueryData(keys.positions, { mode, items: named(m.positions) });
    if (m.orders && mode) qc.setQueryData(keys.orders, { mode, items: m.orders });
    if (m.autopilot) qc.setQueryData(keys.autopilot, m.autopilot);
  };
  const onMessage = (m: TradingWsMessage) => {
    const quote = m.quote ?? m.status?.quote;
    if (quote && !quote.isStale) priceAt = Date.now();
    waiting = { ...waiting, ...m };
    if (!frame) frame = requestAnimationFrame(flush);
  };
  const onState = (socket: SocketState) => {
    set({ socket, synced: false });
    if (socket !== "open") return;
    const mine = ++run;
    /* Selama terputus, posisi dan order bisa berubah. Tombol dibuka segera setelah snapshot kritis selesai, sementara riwayat diperbarui di latar. */
    void Promise.all(CRITICAL_KEYS.map((queryKey) => qc.invalidateQueries({ queryKey })))
      .then(() => {
        if (mine === run && state.socket === "open") set({ synced: true });
        void qc.invalidateQueries({ queryKey: keys.live }).catch(() => undefined);
      });
  };

  let stop = openSocket({ onMessage, onState });
  const online = () => {
    set({ online: true, synced: false });
    stop();
    stop = openSocket({ onMessage, onState });
  };
  const offline = () => set({ online: false, synced: false });
  /*
   * Ponsel membekukan halaman di latar. Setelah kembali, harga dan posisi di layar sudah lama dan socket bisa mati
   * tanpa kabar, jadi tombol dikunci saat itu juga sampai sambungan dan snapshot baru datang.
   */
  let hiddenAt = 0;
  const visible = () => {
    if (document.visibilityState === "hidden") hiddenAt = Date.now();
    else if (hiddenAt && Date.now() - hiddenAt >= AWAY && state.online) online();
  };
  set({ ...START, online: navigator.onLine });
  window.addEventListener("online", online);
  window.addEventListener("offline", offline);
  document.addEventListener("visibilitychange", visible);
  return () => {
    window.removeEventListener("online", online);
    window.removeEventListener("offline", offline);
    document.removeEventListener("visibilitychange", visible);
    cancelAnimationFrame(frame);
    run++;
    stop();
    state = START;
    priceAt = 0;
  };
}
