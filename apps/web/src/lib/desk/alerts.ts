/**
 * Notifikasi pola candle. Pilihannya disimpan di perangkat ini saja, jadi hanya yang menyalakan yang menerimanya. Tidak ada
 * yang dikirim ke server.
 */
import { useSyncExternalStore } from "react";
import type { Candle, ChartLevel, ChartPattern, Symbol4 } from "@/components/ui/types";
import type { TradingTimeframe } from "@/lib/api/types/trading";
import { price } from "@/lib/format";
import { SYMBOLS } from "./base";
import type { Space } from "./drawings";
import { SECONDS, TIMEFRAMES } from "./market";
import { HINT_NAME, type Signal } from "./signal";
import { HOLD_BARS, outcomeOf, setupOf, type Setup, type SetupState } from "./setup";
import type { Tone } from "./sound";

export type Phase = "wait" | "fail" | SetupState;
export interface Pair {
  sym: Symbol4;
  tf: TradingTimeframe;
}
export interface Watch extends Pair {
  /** Waktu candle pola dalam detik. */
  time: number;
  name: string;
  phase: Phase;
  auto?: boolean;
}
export interface Alert {
  id: number;
  tone: Tone;
  title: string;
  text: string;
}
export interface AlertState {
  /** Semua pola di chart yang terakhir dibuka. */
  all: boolean;
  /** Saring notifikasi pola otomatis hanya untuk sinyal terkuat (A+). */
  strongOnly: boolean;
  sound: boolean;
  /** Rekomendasi Entry di chart menyala. Ditulis oleh chart. */
  feature: boolean;
  /** Notifikasinya. Null berarti belum dipilih: mengikuti chart untuk pemilik, mati untuk tamu. */
  hint: boolean | null;
  view: Pair | null;
  watch: Record<string, Watch>;
  /** Setup dibekukan saat pertama dihitung, supaya entry, SL, dan TP tidak bergeser mengikuti level yang berubah. */
  setups: Record<string, Setup>;
  /** Rekomendasi yang kotaknya ditutup, per instrumen: waktu sinyalnya. Sinyal berikutnya tampil lagi. */
  closed: Partial<Record<Symbol4, number>>;
}
export const patternId = (p: Pair, time: number, side: string) => `${p.sym}|${p.tf}|${time}|${side}`;

const EMPTY: AlertState = {
  all: false,
  strongOnly: false,
  sound: true,
  feature: false,
  hint: null,
  view: null,
  watch: {},
  setups: {},
  closed: {},
};
const KEEP = 60;
const isPair = (v: unknown): v is Pair => !!v && SYMBOLS.includes((v as Pair).sym) && TIMEFRAMES.includes((v as Pair).tf);
const PHASES: Phase[] = ["wait", "open", "be"];
const recent = (tf: TradingTimeframe, time: number, now: number) => now - time < (HOLD_BARS + 4) * SECONDS[tf];

/** Isi penyimpanan bisa rusak atau dari versi lama, jadi setiap nilai diperiksa. */
export function parseAlerts(raw: string | null, now = Date.now() / 1000): AlertState {
  try {
    const v = JSON.parse(raw ?? "{}") as Partial<AlertState>;
    const number = (x: unknown) => typeof x === "number" && Number.isFinite(x);
    return {
      all: v.all === true,
      strongOnly: v.strongOnly === true,
      sound: v.sound !== false,
      feature: v.feature === true,
      hint: typeof v.hint === "boolean" ? v.hint : null,
      view: isPair(v.view) ? { sym: v.view.sym, tf: v.view.tf } : null,
      watch: Object.fromEntries(
        Object.entries(v.watch ?? {}).filter(
          ([, w]) =>
            isPair(w) &&
            w.tf !== "M1" &&
            number(w.time) &&
            typeof w.name === "string" &&
            PHASES.includes(w.phase) &&
            recent(w.tf, w.time, now),
        ),
      ),
      setups: Object.fromEntries(
        Object.entries(v.setups ?? {})
          .filter(([, s]) => s && [s.entry, s.sl, s.be, s.tp, s.from, s.at, s.spread].every(number) && typeof s.name === "string")
          .slice(-KEEP),
      ),
      closed: Object.fromEntries(Object.entries(v.closed ?? {}).filter(([k, t]) => SYMBOLS.includes(k as Symbol4) && number(t))),
    };
  } catch {
    return EMPTY;
  }
}

function createStore(space: Space) {
  const key = `nyxtrade.${space}notif`;
  let state = EMPTY;
  let loaded = false;
  const listeners = new Set<() => void>();
  const tell = () => listeners.forEach((f) => f());
  /* Tab lain bisa mengubahnya juga. */
  const onStorage = (e: StorageEvent) => {
    if (e.key !== key) return;
    state = parseAlerts(e.newValue);
    tell();
  };
  const read = () => {
    if (!loaded) {
      loaded = true;
      try {
        state = parseAlerts(localStorage.getItem(key));
      } catch {
        /* Penyimpanan ditolak: berlaku sampai halaman ditutup. */
      }
    }
    return state;
  };
  return {
    read,
    set(o: Partial<AlertState>) {
      state = { ...read(), ...o };
      const extra = Object.keys(state.setups).slice(0, -KEEP);
      if (extra.length) state = { ...state, setups: Object.fromEntries(Object.entries(state.setups).slice(-KEEP)) };
      /* Membuka chart saja tidak meninggalkan apa pun di perangkat. */
      const used =
        state.all ||
        state.strongOnly ||
        !state.sound ||
        state.feature ||
        state.hint !== null ||
        [state.watch, state.setups, state.closed].some((v) => Object.keys(v).length);
      try {
        if (used || localStorage.getItem(key) !== null) localStorage.setItem(key, JSON.stringify(state));
      } catch {
        /* Sama. */
      }
      tell();
    },
    subscribe(f: () => void) {
      if (!listeners.size) window.addEventListener("storage", onStorage);
      listeners.add(f);
      return () => {
        listeners.delete(f);
        if (!listeners.size) window.removeEventListener("storage", onStorage);
      };
    },
  };
}
const stores = { "": createStore(""), "tamu.": createStore("tamu.") } as Record<Space, ReturnType<typeof createStore>>;
export const alertStore = (space: Space = "") => stores[space];
export const useAlerts = (space: Space = ""): AlertState =>
  useSyncExternalStore(stores[space].subscribe, stores[space].read, () => EMPTY);

/** Setup yang sudah pernah dihitung, supaya hasilnya tidak berubah mengikuti spread. Tidak disimpan di perangkat. */
const seen = new Map<string, Setup>();
export function setupAt(
  space: Space,
  id: string,
  c: Candle[],
  p: ChartPattern,
  levels: ChartLevel[],
  spread: number,
): Setup | null {
  const old = alertStore(space).read().setups[id] ?? seen.get(id);
  if (old) return old;
  const s = setupOf(c, p, levels, spread);
  /* Candle konfirmasi yang baru saja tutup masih bisa sedikit berubah saat dimuat ulang. */
  if (s && spread > 0 && p.at + 2 < c.length - 1) seen.set(id, s);
  return s;
}
/** Setup yang sudah dibekukan, atau yang baru dihitung dan langsung dibekukan. */
export function frozen(
  space: Space,
  id: string,
  c: Candle[],
  p: ChartPattern,
  levels: ChartLevel[],
  spread: number,
): Setup | null {
  const store = alertStore(space);
  const old = store.read().setups[id];
  if (old) return old;
  const s = setupAt(space, id, c, p, levels, spread);
  if (s) store.set({ setups: { ...store.read().setups, [id]: s } });
  return s;
}

export function phaseOf(p: ChartPattern | undefined, s: Setup | null | undefined, c: Candle[]): Phase | null {
  if (s) return outcomeOf(s, c).state;
  return p?.state === "wait" || p?.state === "fail" ? p.state : null;
}
/** Penutup setiap kabar bahwa setup sudah selesai, untuk yang mengikuti sinyalnya. */
const CLOSE = "Tutup posisi bila masih terbuka.";
export const isDone = (p: Phase) => p === "fail" || p === "tp" || p === "sl" || p === "even" || p === "expired";

/** Kalimat dan suara saat keadaannya berubah. Null bila tidak perlu diberitahukan. */
export function alertOf(w: Watch, to: Phase, s: Setup | null, digits: number): Omit<Alert, "id"> | null {
  if (to === w.phase) return null;
  const f = (v: number) => price(v, digits);
  const head = (what: string) => `${w.sym} ${w.tf}: ${what}`;
  if (to === "fail") return { tone: "loss", title: head("setup batal"), text: `${w.name} tidak terkonfirmasi.` };
  if (!s) return null;
  switch (to) {
    case "open":
      return {
        tone: "open",
        title: head(`${s.name} terkonfirmasi`),
        text: `Entry ${f(s.entry)} · SL ${f(s.sl)} · TP ${f(s.tp)}${s.grade ? ` · ${s.grade}${s.score != null ? ` (${s.score})` : ""}` : ""}`,
      };
    case "be":
      return { tone: "profit", title: head("sampai BE"), text: `${s.name}: SL bisa digeser ke entry ${f(s.entry)}.` };
    case "tp":
      return { tone: "profit", title: head("kena TP"), text: `${s.name}: TP ${f(s.tp)} tersentuh. ${CLOSE}` };
    case "even":
      return { tone: "profit", title: head("keluar di BE"), text: `${s.name}: harga kembali ke entry ${f(s.entry)}. ${CLOSE}` };
    case "sl":
      return { tone: "loss", title: head("kena SL"), text: `${s.name}: SL ${f(s.sl)} tersentuh. ${CLOSE}` };
    case "expired":
      return {
        tone: "loss",
        title: head("tidak berlaku lagi"),
        text: `${s.name}: ${HOLD_BARS} candle tanpa TP atau SL. ${CLOSE}`,
      };
    default:
      return null;
  }
}

export const hintOn = (s: AlertState, space: Space) => s.feature && (s.hint ?? space === "");
/** Rekomendasi yang lebih tua dari ini tidak lagi disebut baru, misalnya setelah aplikasi lama tertutup. */
const NEW_HINT = 900;
/**
 * Perubahan pada rekomendasi. `before` undefined berarti baru pertama kali dibaca, jadi tidak ada yang diberitahukan.
 */
export function hintAlert(
  before: Signal | null | undefined,
  s: Signal | null,
  sym: Symbol4,
  digits: number,
  now = Date.now() / 1000,
): Omit<Alert, "id"> | null {
  if (before === undefined) return null;
  const over = (b: Signal): Omit<Alert, "id"> => ({
    tone: "loss",
    title: `${sym}: rekomendasi tidak berlaku lagi`,
    text: `${b.side === "buy" ? "Buy" : "Sell"} ${price(b.entry, digits)} berakhir tanpa TP atau SL. ${CLOSE}`,
  });
  if (!s) return before?.state === "open" ? over(before) : null;
  const same = before?.at === s.at && before.side === s.side;
  const f = (v: number) => price(v, digits);
  const side = s.side === "buy" ? "Buy" : "Sell";
  if (!same)
    return s.state === "open" && now - s.at < NEW_HINT
      ? {
          tone: "open",
          title: `${sym}: ${HINT_NAME} ${side}`,
          text: `Entry ${f(s.entry)} · SL ${f(s.sl)}${s.tp === null ? "" : ` · TP ${f(s.tp)}`}${before?.state === "open" ? ". Rekomendasi sebelumnya tidak berlaku lagi." : ""}`,
        }
      : null;
  if (before.state !== "open") return null;
  if (s.state === "expired") return over(s);
  if (s.state === "tp")
    return {
      tone: "profit",
      title: `${sym}: rekomendasi kena TP`,
      text: `${side} ${f(s.entry)}: TP ${f(s.tp!)} tersentuh. ${CLOSE}`,
    };
  if (s.state === "sl")
    return {
      tone: "loss",
      title: `${sym}: rekomendasi kena SL`,
      text: `${side} ${f(s.entry)}: SL ${f(s.sl)} tersentuh. ${CLOSE}`,
    };
  return null;
}
