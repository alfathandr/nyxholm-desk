/** Sambungan harga langsung. Semua pesannya masuk ke cache yang sama dengan jawaban REST. */
import type { QueryClient } from "@tanstack/react-query";
import { useSyncExternalStore } from "react";
import type { TradingWsMessage } from "@/lib/api/types/market";
import type { TradingStatus } from "@/lib/api/types/trading";
import { openSocket, type SocketState } from "@/lib/api/ws";
import { keys } from "./keys";

export interface Link {
  socket: SocketState;
  online: boolean;
  /** Jam perangkat saat harga baru terakhir diterima. 0 bila belum ada. */
  priceAt: number;
  /** Data REST sudah dimuat ulang sejak sambungan terakhir terbuka. */
  synced: boolean;
  /** Cloudflare Access meminta login ulang. Hanya muat ulang halaman yang bisa memperbaikinya. */
  accessExpired: boolean;
}
const START: Link = { socket: "connecting", online: true, priceAt: 0, synced: false, accessExpired: false };
let state = START;
const listeners = new Set<() => void>();
function set(next: Partial<Link>): void {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}
export const linkState = () => state;
export const markAccessExpired = () => !state.accessExpired && set({ accessExpired: true });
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
  let observed = "";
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
    if (m.positions && mode) qc.setQueryData(keys.positions, { mode, items: m.positions });
    if (m.orders && mode) qc.setQueryData(keys.orders, { mode, items: m.orders });
    if (m.autopilot) qc.setQueryData(keys.autopilot, m.autopilot);
  };
  const onMessage = (m: TradingWsMessage) => {
    const quote = m.quote ?? m.status?.quote;
    if (quote && quote.observedAt !== observed) {
      observed = quote.observedAt;
      if (!quote.isStale) set({ priceAt: Date.now() });
    }
    waiting = { ...waiting, ...m };
    if (!frame) frame = requestAnimationFrame(flush);
  };
  const onState = (socket: SocketState) => {
    set({ socket, synced: false });
    if (socket !== "open") return;
    const mine = ++run;
    /* Selama terputus, posisi dan order bisa berubah. Tombol baru boleh terbuka setelah snapshot ini. */
    void qc
      .invalidateQueries({ queryKey: keys.live })
      .then(() => mine === run && state.socket === "open" && set({ synced: true }));
  };

  let stop = openSocket({ onMessage, onState });
  const online = () => {
    set({ online: true });
    stop();
    stop = openSocket({ onMessage, onState });
  };
  const offline = () => set({ online: false, synced: false });
  set({ ...START, online: navigator.onLine });
  window.addEventListener("online", online);
  window.addEventListener("offline", offline);
  return () => {
    window.removeEventListener("online", online);
    window.removeEventListener("offline", offline);
    cancelAnimationFrame(frame);
    run++;
    stop();
    state = START;
  };
}
