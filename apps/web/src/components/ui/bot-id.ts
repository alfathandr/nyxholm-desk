/** Identitas bot. Nama bot impor dipilih penggunanya, jadi dicatat dari jawaban server saat datanya dibaca. */
import type { BotId, CustomBotId } from "./types";

interface Look {
  name: string;
  icon: string;
  v: string;
  focus: string;
}
export const BOTS = {
  ai_autopilot: { name: "AI Autopilot", icon: "ai", v: "ai", focus: "Analisa AI, buka dan kawal posisi" },
  mm_hunter: { name: "MM Hunter", icon: "hunter", v: "mm", focus: "Liquidity sweep, mean reversion" },
  trend_runner: { name: "Trend Runner", icon: "runner", v: "runner", focus: "Breakout, partial TP, pyramiding" },
  manual: { name: "Manual", icon: "manual", v: "manual", focus: "Posisi Anda sendiri" },
  /* Semua bot impor sekaligus, untuk filter dan legenda. */
  custom: { name: "Bot impor", icon: "bot", v: "custom", focus: "Aturan dari JSON" },
  /* Bot yang belum tercatat di engine sebagai pemilik posisi. Namanya sama dengan yang dikirim engine. */
  python_bot: { name: "Bot Python", icon: "bot", v: "manual", focus: "" },
  unknown: { name: "Pembuat tidak diketahui", icon: "eye-off", v: "manual", focus: "" },
} satisfies Record<Exclude<BotId, CustomBotId>, Look>;

export const isCustom = (id: string): id is CustomBotId => /^custom_[0-9a-f]{8}$/.test(id);
/** Kelompok bot di filter dan legenda: semua bot impor berbagi satu tombol. */
export const groupOf = (id: BotId): Exclude<BotId, CustomBotId> => (isCustom(id) ? "custom" : id);

const names = new Map<string, string>();
export function nameBot(id: string | null | undefined, name: string | null | undefined): void {
  if (id && name && isCustom(id)) names.set(id, name);
}
export const botOf = (id: BotId): Look => (isCustom(id) ? { ...BOTS.custom, name: names.get(id) ?? BOTS.custom.name } : BOTS[id]);

const SHORT = {
  ai_autopilot: "AI",
  mm_hunter: "MM",
  trend_runner: "Runner",
  manual: "Manual",
  custom: "Impor",
  python_bot: "Bot",
  unknown: "Tanpa nama",
};
/** Nama pendek di label chart. */
export const shortOf = (id: BotId): string => (isCustom(id) ? (names.get(id)?.slice(0, 10).trim() ?? SHORT.custom) : SHORT[id]);
