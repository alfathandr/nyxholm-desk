/** Pintasan keyboard desktop untuk layar Terminal. */
import type { TradingTimeframe } from "@/lib/api/types/trading";

export type TerminalShortcut =
  | { kind: "tf"; tf: TradingTimeframe }
  | { kind: "alarm" }
  | { kind: "fullscreen" }
  | { kind: "preview" }
  | { kind: "draw" }
  | { kind: "multi" }
  | { kind: "help" }
  | { kind: "escape" };

export const TERMINAL_SHORTCUTS: readonly { key: string; label: string }[] = [
  { key: "1 - 5", label: "Ganti timeframe (M1, M5, M15, H1, H4)" },
  { key: "A", label: "Buka atau tutup panel alarm harga" },
  { key: "F", label: "Layar penuh chart" },
  { key: "P", label: "Tampilkan atau sembunyikan pratinjau order di chart" },
  { key: "D", label: "Tampilkan atau sembunyikan alat gambar" },
  { key: "M", label: "Mode pantau banyak instrumen" },
  { key: "?", label: "Buka atau tutup daftar pintasan ini" },
  { key: "Esc", label: "Tutup panel samping atau keluar layar penuh" },
];

const TF_KEY: Record<string, TradingTimeframe> = {
  "1": "M1",
  "2": "M5",
  "3": "M15",
  "4": "H1",
  "5": "H4",
};

export function isEditableTarget(target: EventTarget | null | undefined): boolean {
  if (!target || typeof target !== "object") return false;
  const el = target as { tagName?: string; isContentEditable?: boolean; closest?: (sel: string) => unknown };
  const tag = el.tagName?.toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (el.isContentEditable) return true;
  if (typeof el.closest === "function" && el.closest('[contenteditable="true"]')) return true;
  return false;
}

export function matchTerminalShortcut(e: {
  key: string;
  metaKey?: boolean;
  ctrlKey?: boolean;
  altKey?: boolean;
  target?: EventTarget | null;
}): TerminalShortcut | null {
  if (e.key === "Escape") return { kind: "escape" };
  if (e.metaKey || e.ctrlKey || e.altKey) return null;
  if (isEditableTarget(e.target)) return null;
  if (e.key in TF_KEY) return { kind: "tf", tf: TF_KEY[e.key]! };
  if (e.key === "?") return { kind: "help" };
  switch (e.key.toLowerCase()) {
    case "a":
      return { kind: "alarm" };
    case "f":
      return { kind: "fullscreen" };
    case "p":
      return { kind: "preview" };
    case "d":
      return { kind: "draw" };
    case "m":
      return { kind: "multi" };
    default:
      return null;
  }
}
