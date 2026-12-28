/** Sambungan harga langsung. Semua pesannya masuk ke cache yang sama dengan jawaban REST. */
import { hashKey, type QueryClient } from "@tanstack/react-query";
import { useSyncExternalStore } from "react";
import type { Candle, Symbol4 } from "@/components/ui/types";
import type { TradingWsMessage } from "@/lib/api/types/market";
import type { TradingQuote, TradingStatus, TradingTimeframe } from "@/lib/api/types/trading";
import { openSocket, type SocketState } from "@/lib/api/ws";
import { symbolOf } from "./base";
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

/** Store tick langsung per instrumen (di luar cache React Query) agar chart bergerak mulus 60fps. */
const EMPTY_QUOTES: Partial<Record<Symbol4, TradingQuote>> = {};
let liveQuotes: Partial<Record<Symbol4, TradingQuote>> = EMPTY_QUOTES;
const quoteListeners = new Map<Symbol4, Set<() => void>>();
const allQuoteListeners = new Set<() => void>();

function emitQuotes(updates: Partial<Record<Symbol4, TradingQuote>>): void {
  const syms = Object.keys(updates) as Symbol4[];
  if (!syms.length) return;
  let changed = false;
  let next: Partial<Record<Symbol4, TradingQuote>> | null = null;
  for (const s of syms) {
    const q = updates[s];
    if (!q) continue;
    const prev = liveQuotes[s];
    if (prev && prev.bid === q.bid && prev.ask === q.ask && prev.sourceTimestamp === q.sourceTimestamp) continue;
    if (!next) next = liveQuotes === EMPTY_QUOTES ? {} : { ...liveQuotes };
    next[s] = q;
    changed = true;
  }
  if (!changed || !next) return;
  liveQuotes = next;
  for (const s of syms) {
    quoteListeners.get(s)?.forEach((l) => l());
  }
  allQuoteListeners.forEach((l) => l());
}

/** Candle dari engine, disimpan beberapa puluh supaya pergantian candle tidak menunggu REST. */
const LIVE_KEPT = 30;
const NO_BARS: Candle[] = [];
let liveBars: Partial<Record<string, Candle[]>> = {};
let barsEpoch = 0;

export function mergeLiveBars(m: Pick<TradingWsMessage, "bars" | "barsEpoch" | "quote">): void {
  const sym = m.quote && symbolOf(m.quote.instrument);
  if (!sym || !m.bars) return;
  if (m.barsEpoch !== undefined && m.barsEpoch !== barsEpoch) {
    barsEpoch = m.barsEpoch;
    liveBars = {};
  }
  for (const [tf, rows] of Object.entries(m.bars)) {
    const key = `${sym}:${tf}`;
    let list = liveBars[key] ?? NO_BARS;
    for (const [t, o, h, l, c] of rows) {
      const i = list.findIndex((b) => b.t === t);
      const old = list[i];
      if (old) {
        const next = { t, o: old.o, h: Math.max(old.h, h), l: Math.min(old.l, l), c };
        if (next.h !== old.h || next.l !== old.l || next.c !== old.c) list = [...list.slice(0, i), next, ...list.slice(i + 1)];
      } else if (!list.length || t > list[list.length - 1]!.t!) {
        list = [...list, { t, o, h, l, c }].slice(-LIVE_KEPT);
      }
    }
    liveBars[key] = list;
  }
}
export const liveBarsOf = (sym: Symbol4, tf: TradingTimeframe): Candle[] => liveBars[`${sym}:${tf}`] ?? NO_BARS;
/** Berubah bersama harga instrumen itu. */
export const useLiveBars = (sym: Symbol4, tf: TradingTimeframe): Candle[] =>
  useSyncExternalStore(
    (l) => subscribeQuote(sym, l),
    () => liveBarsOf(sym, tf),
    () => NO_BARS,
  );

function clearQuotes(): void {
  liveBars = {};
  barsEpoch = 0;
  if (liveQuotes === EMPTY_QUOTES) return;
  liveQuotes = EMPTY_QUOTES;
  quoteListeners.forEach((set) => set.forEach((l) => l()));
  allQuoteListeners.forEach((l) => l());
}

export const liveQuoteOf = (sym: Symbol4): TradingQuote | null => liveQuotes[sym] ?? null;
export const liveQuotesNow = (): Partial<Record<Symbol4, TradingQuote>> => liveQuotes;

function subscribeQuote(sym: Symbol4, l: () => void): () => void {
  let s = quoteListeners.get(sym);
  if (!s) {
    s = new Set();
    quoteListeners.set(sym, s);
  }
  s.add(l);
  return () => {
    s.delete(l);
    if (!s.size) quoteListeners.delete(sym);
  };
}

export const useLiveQuote = (sym: Symbol4): TradingQuote | null =>
  useSyncExternalStore(
    (l) => subscribeQuote(sym, l),
    () => liveQuotes[sym] ?? null,
    () => null,
  );

export const useLiveQuotes = (): Partial<Record<Symbol4, TradingQuote>> =>
  useSyncExternalStore(
    (l) => {
      allQuoteListeners.add(l);
      return () => void allQuoteListeners.delete(l);
    },
    liveQuotesNow,
    () => EMPTY_QUOTES,
  );

/** Pindah tab sebentar tidak perlu menyambung ulang. */
const AWAY = 5000;
const CRITICAL_KEYS = [keys.status, keys.account, keys.positions, keys.orders] as const;
const CRITICAL = new Set(CRITICAL_KEYS.map((k) => hashKey(k)));
/** Batas frekuensi pembaruan indikator latensi agar tick cepat tidak memicu render ulang beruntun. */
const TELEMETRY_MS = 1_000;
/** Batas frekuensi penulisan tick-only ke cache React Query agar tidak memicu render ulang global. */
const QUERY_TICK_MS = 1000;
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

/** Test helper untuk menyuntikkan pesan WS langsung ke store quote tanpa membuka socket. */
export function applyLiveQuoteMessage(m: TradingWsMessage): void {
  mergeLiveBars(m);
  const quote = m.quote ?? m.status?.quote;
  if (!quote) return;
  const sym = symbolOf(quote.instrument);
  if (sym) emitQuotes({ [sym]: quote });
}

export function startLink(qc: QueryClient): () => void {
  let waiting: TradingWsMessage = { type: "tick" };
  let waitingQuotes: Partial<Record<Symbol4, TradingQuote>> = {};
  let pendingQueryTick: TradingWsMessage | null = null;
  let frame = 0;
  let run = 0;
  let reportedAt = 0;
  let lastQueryTickAt = 0;

  /* Tick bisa datang lebih cepat daripada layar. Hanya nilai terakhir per frame yang ditulis. */
  const flush = () => {
    frame = 0;
    const m = waiting;
    const qs = waitingQuotes;
    waiting = { type: "tick" };
    waitingQuotes = {};

    emitQuotes(qs);

    const hasStructural = !!(m.status || m.positions || m.orders || m.autopilot);
    const now = Date.now();
    if (hasStructural || (m.quote && now - lastQueryTickAt >= QUERY_TICK_MS)) {
      const target = hasStructural ? m : (pendingQueryTick ?? m);
      pendingQueryTick = null;
      lastQueryTickAt = now;
      if (target.status || target.quote)
        qc.setQueryData<TradingStatus>(keys.status, (old) => {
          const base = target.status ?? old;
          const quote = target.quote ?? base?.quote;
          return base && { ...base, ...(quote ? { quote } : {}) };
        });
      if (target.account) qc.setQueryData(keys.account, target.account);
      const mode = target.account?.mode ?? qc.getQueryData<TradingStatus>(keys.status)?.mode;
      if (target.positions && mode) qc.setQueryData(keys.positions, { mode, items: named(target.positions) });
      if (target.orders && mode) qc.setQueryData(keys.orders, { mode, items: target.orders });
      if (target.autopilot) qc.setQueryData(keys.autopilot, target.autopilot);
    } else if (m.quote) {
      pendingQueryTick = m;
    }
  };
  const onMessage = (m: TradingWsMessage) => {
    mergeLiveBars(m);
    const quote = m.quote ?? m.status?.quote;
    if (quote) {
      const sym = symbolOf(quote.instrument);
      if (sym) waitingQuotes[sym] = quote;
      const now = Date.now();
      if (!quote.isStale) priceAt = now;
      if (m.type !== "extra_tick" && (now - reportedAt >= TELEMETRY_MS || state.feedAgeMs === null)) {
        reportedAt = now;
        set({ feedAgeMs: Math.max(0, Math.round(quote.ageMs)), lastTickAt: now });
      }
    }
    if (m.type !== "extra_tick") {
      waiting = { ...waiting, ...m };
    }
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
    clearQuotes();
  };
}
