/**
 * Gateway membuang `botId` dan `botName` dari posisi dan riwayat, dan hanya meneruskan asalnya (`PYTHON_BOT`). Bot mana yang
 * membukanya dibaca dari catatan bot lewat `positionId`. Nomor posisi tidak pernah dipakai ulang, jadi hasilnya diingat.
 */
import { nameBot } from "@/components/ui/bot-id";
import { botsApi } from "@/lib/api/bots";
import type { TradingHistoryItem, TradingPosition } from "@/lib/api/types/trading";
import { ownerOf, SYMBOLS, symbolOf } from "./base";

/** Admin membaca catatan bot milik pengguna lain lewat rute lihat saja. */
export type OwnerSource = Pick<typeof botsApi, "chartActivity" | "trades">;

const known = new Map<string, string>();
const PAGES = 4;
/** Daftar posisi tidak boleh tertahan oleh catatan bot. Bila lambat, namanya menyusul pada pemuatan berikutnya. */
const WAIT = 1500;
const brief = (work: Promise<unknown>) => Promise.race([work, new Promise((r) => setTimeout(r, WAIT))]);

const learn = (rows: { positionId?: string | null; botId: string; botName?: string | null }[]) => {
  for (const r of rows) {
    nameBot(r.botId, r.botName);
    if (r.positionId) known.set(r.positionId, r.botId);
  }
};
type Item = { positionId?: string | null; botId?: string | null };
const idOf = (x: Item | TradingPosition) => ("positionId" in x ? x.positionId : (x as TradingPosition).id) ?? "";
const unnamed = (x: TradingPosition | TradingHistoryItem) => ownerOf(x) === "python_bot" && !known.has(idOf(x));

export const named = <T extends TradingPosition | TradingHistoryItem>(items: T[]): T[] =>
  items.map((x) => {
    const bot = ownerOf(x) === "python_bot" ? known.get(idOf(x)) : undefined;
    return bot ? { ...x, botId: bot } : x;
  });

/** Bila catatan bot gagal dimuat, posisi tetap tampil sebagai "Bot Python" dan dicoba lagi pada pemuatan berikutnya. */
export async function nameOpen(items: TradingPosition[], signal?: AbortSignal, bots: OwnerSource = botsApi): Promise<TradingPosition[]> {
  const lost = items.filter(unnamed).map((p) => symbolOf(p.instrument));
  const work = Promise.allSettled(
    SYMBOLS.filter((s) => lost.includes(s)).map(async (s) => {
      const r = await bots.chartActivity(s, signal);
      learn([...r.markers, ...r.positions]);
    }),
  );
  if (lost.length) await brief(work);
  return named(items);
}

export async function nameClosed(
  items: TradingHistoryItem[],
  signal?: AbortSignal,
  bots: OwnerSource = botsApi,
): Promise<TradingHistoryItem[]> {
  const lost = items.filter(unnamed);
  const work = async () => {
    const since = new Date(Math.min(...lost.map((h) => Date.parse(h.timestamp))) - 60_000).toISOString();
    try {
      let cursor: string | null = null;
      for (let i = 0; i < PAGES; i++) {
        const r = await bots.trades({ since, limit: 500, ...(cursor ? { cursor } : {}) }, signal);
        learn(r.items);
        if (!r.nextCursor || r.nextCursor === cursor) break;
        cursor = r.nextCursor;
      }
    } catch {
      /* Dicoba lagi saat riwayat dimuat ulang. */
    }
  };
  if (lost.length) await brief(work());
  return named(items);
}
