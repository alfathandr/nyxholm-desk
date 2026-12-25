/** Susunan layar pantau: letak kotak, dan instrumen serta timeframe tiap kotak. Disimpan di perangkat ini. */
import type { Symbol4 } from "@/components/ui/types";
import type { TradingTimeframe } from "@/lib/api/types/trading";
import { SYMBOLS } from "./base";
import type { Space } from "./drawings";
import { TIMEFRAMES } from "./market";

export const LAYOUTS = [
  { id: "cols", label: "Kiri dan kanan", count: 2 },
  { id: "rows", label: "Atas dan bawah", count: 2 },
  { id: "main-side", label: "Satu besar, dua di samping", count: 3 },
  { id: "cols3", label: "Tiga kolom", count: 3 },
  { id: "grid", label: "Empat kotak", count: 4 },
] as const;
export type MonitorLayout = (typeof LAYOUTS)[number]["id"];
export interface MonitorState {
  layout: MonitorLayout;
  /** Selalu keempat instrumen, masing-masing sekali. Yang tampil adalah yang paling depan. */
  panes: { sym: Symbol4; tf: TradingTimeframe }[];
}
const keyOf = (space: Space) => `nyxtrade.${space}pantau`;
export function loadMonitor(space: Space = ""): MonitorState {
  let v: Partial<MonitorState> = {};
  try {
    v = (JSON.parse(localStorage.getItem(keyOf(space)) ?? "{}") ?? {}) as Partial<MonitorState>;
  } catch {
    /* Isi rusak: pakai bawaan. */
  }
  const seen = new Set<Symbol4>();
  const kept = (Array.isArray(v.panes) ? v.panes : []).filter(
    (p) => SYMBOLS.includes(p?.sym) && TIMEFRAMES.includes(p.tf) && !seen.has(p.sym) && seen.add(p.sym),
  );
  return {
    layout: LAYOUTS.find((l) => l.id === v.layout)?.id ?? "grid",
    panes: [...kept, ...SYMBOLS.filter((s) => !seen.has(s)).map((sym) => ({ sym, tf: "M5" as const }))],
  };
}
export function saveMonitor(s: MonitorState, space: Space = ""): void {
  try {
    localStorage.setItem(keyOf(space), JSON.stringify(s));
  } catch {
    /* Penyimpanan penuh atau dimatikan: susunan tetap ada sampai halaman ditutup. */
  }
}
/** Menukar letak dua kotak. */
export function swap<T>(list: T[], a: number, b: number): T[] {
  const out = [...list];
  [out[a], out[b]] = [out[b]!, out[a]!];
  return out;
}
