/** Sambungan harga langsung. Semua pesannya masuk ke cache yang sama dengan jawaban REST. */
import { hashKey, type QueryClient } from "@tanstack/react-query";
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
  /** Usia tick terakhir (ms) dari server saat diterima WS. Null bila belum ada tick. */
  feedAgeMs: number | null;
  /** Timestamp lokal (ms) saat tick terakhir diterima WS. 0 bila belum ada. */
  lastTickAt: number;
}
const START: Link = { socket: "connecting", online: true, synced: false, feedAgeMs: null, lastTickAt: 0 };
let state = START;
const listeners = new Set<() => void>();
function set(next: Partial<Link>): void {
  state = { ...state, ...next };
  listeners.forEach((l) => l());
}
/** Pindah tab sebentar tidak perlu menyambung ulang. */
const AWAY = 5000;
const CRITICAL_KEYS = [keys.status, keys.account, keys.positions, keys.orders] as const;
const CRITICAL = new Set(CRITICAL_KEYS.map((k) => hashKey(k)));
/** Batas frekuensi pembaruan indikator latensi agar tick cepat tidak memicu render ulang beruntun. */
const TELEMETRY_MS = 1_000;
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

export interface FeedHealth {
  tone: "up" | "warn" | "down" | "muted";
  label: string;
  detail: string;
}

/** Ringkasan kondisi feed harga langsung dari status WS dan usia tick asli (tanpa angka rekaan). */
export function feedHealth(
  link: Pick<Link, "online" | "socket" | "feedAgeMs" | "lastTickAt">,
  quote: { ageMs?: number | null; isStale?: boolean } | null | undefined,
  now: number,
): FeedHealth {
  if (!link.online) return { tone: "down", label: "Offline", detail: "Perangkat sedang tidak terhubung ke internet." };
  if (link.socket === "stopped") return { tone: "down", label: "Terputus", detail: "Sambungan harga langsung terputus." };
  if (link.socket === "connecting" || link.socket === "retrying") {
    return { tone: "warn", label: "Menyambung", detail: "Menyambung ke feed harga langsung." };
  }
  const baseAge = link.feedAgeMs ?? (typeof quote?.ageMs === "number" ? quote.ageMs : null);
  if (baseAge === null) return { tone: "up", label: "Live", detail: "Sambungan harga langsung aktif." };
  const drift = link.lastTickAt > 0 ? Math.max(0, now - link.lastTickAt) : 0;
  const age = Math.max(0, Math.round(baseAge + drift));
  const label = age < 1000 ? `${age} ms` : `${(age / 1000).toFixed(1).replace(".", ",")} dtk`;
  if (quote?.isStale || age >= 5000) {
    return { tone: "down", label, detail: `Harga terakhir berumur ${label}. Tunggu pembaruan sebelum eksekusi.` };
  }
  if (age >= 1500) {
    return { tone: "warn", label, detail: `Feed harga langsung agak lambat (${label}).` };
  }
  return { tone: "up", label, detail: `Feed harga langsung segar (${label}).` };
}

export function startLink(qc: QueryClient): () => void {
  let waiting: TradingWsMessage = { type: "tick" };
  let frame = 0;
  let run = 0;
  let reportedAt = 0;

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
    if (quote) {
      const now = Date.now();
      if (!quote.isStale) priceAt = now;
      if (now - reportedAt >= TELEMETRY_MS || state.feedAgeMs === null) {
        reportedAt = now;
        set({ feedAgeMs: Math.max(0, Math.round(quote.ageMs)), lastTickAt: now });
      }
    }
    waiting = { ...waiting, ...m };
    if (!frame) frame = requestAnimationFrame(flush);
  };
  const onState = (socket: SocketState) => {
    set({ socket, synced: false, ...(socket === "open" ? {} : { feedAgeMs: null, lastTickAt: 0 }) });
    if (socket !== "open") return;
    reportedAt = 0;
    const mine = ++run;
    /* Selama terputus, posisi dan order bisa berubah. Tombol dibuka segera setelah snapshot kritis selesai, sementara riwayat diperbarui di latar. */
    void Promise.all(CRITICAL_KEYS.map((queryKey) => qc.invalidateQueries({ queryKey })))
      .then(() => {
        if (mine === run && state.socket === "open") set({ synced: true });
        /* Yang kritis baru saja diambil. Memintanya lagi akan menghapus pesan gagalnya sebelum sempat tampil. */
        void qc.invalidateQueries({ queryKey: keys.live, predicate: (q) => !CRITICAL.has(hashKey(q.queryKey)) }).catch(() => undefined);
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
