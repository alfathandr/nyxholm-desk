/** Endpoint tamu. Tanpa sesi: berkas ini tidak boleh mengimpor klien atau token milik pemilik. */
import type { TradingAiPlanVisual } from "@/lib/api/types/autopilot";
import type {
  TradingCandle,
  TradingCandlesWithStructures,
  TradingEconomicCalendar,
  TradingHistoryItem,
  TradingQuote,
  TradingTimeframe,
} from "@/lib/api/types/trading";
import { API } from "../config";
import { AccessExpiredError, NoAnswerError, problem } from "./errors";
import { readStream } from "./sse";

/*
 * `GET /public/trading/board`, KB-1. Lot dinyatakan dalam lot standar dan uang dalam USD untuk semua jenis akun,
 * supaya jenis akunnya tidak bisa ditebak dari perbandingan keduanya.
 */
export interface GuestInstrument {
  symbol: string;
  digits: number;
  price: string | null;
  changePct: number | null;
  /** Harga penutupan H1, terlama dulu. */
  spark: number[];
  /** Ada bot atau AI yang sedang memantau instrumen ini. */
  watched: boolean;
  marketOpen: boolean | null;
  isStale: boolean;
}
export interface GuestPosition {
  /** Acak dan tetap selama posisi terbuka. Bukan nomor posisi broker. */
  id: string;
  symbol: string;
  botId: string | null;
  side: "buy" | "sell";
  volume: string | null;
  entryPrice: string;
  currentPrice: string | null;
  stopLoss: string | null;
  takeProfit: string | null;
  stopKind: "sl" | "break_even" | "sl_plus";
  pnlUsd: string | null;
  rMultiple: number | null;
  openedAt: string | null;
}
export interface GuestTrade {
  id: string;
  symbol: string;
  botId: string | null;
  side: "buy" | "sell";
  volume: string | null;
  entryPrice: string | null;
  exitPrice: string | null;
  exitReason: TradingHistoryItem["exitReason"] | null;
  pnlUsd: string | null;
  closedAt: string;
}
export interface GuestDecision {
  id: string;
  symbol: string | null;
  botId: string;
  cycle: number | null;
  at: string;
  price: string | null;
  outcome: "executed" | "hold" | "skipped" | "error" | "guard";
  market: string | null;
  positions: string | null;
  decision: string | null;
  actions: string[];
}
export interface GuestBoard {
  updatedAt: string;
  activeInstrument: string;
  /** Chat tamu tersedia di server. */
  chat: boolean;
  autopilot: {
    phase: "off" | "active" | "winding_down";
    running: boolean;
    guarding: boolean;
    lastCycleAt: string | null;
    nextCycleAt: string | null;
  };
  instruments: GuestInstrument[];
  positions: GuestPosition[];
  trades: GuestTrade[];
  decisions: GuestDecision[];
}

/** `GET /public/trading/chart`, sudah ada di server. Parameter `instrument` baru berlaku setelah KB-1. */
export interface PublicActivity {
  autopilotActive: boolean;
  autopilotPhase: "off" | "active" | "winding_down";
  positions: {
    side: "buy" | "sell";
    entryPrice: number;
    stopLoss: number | null;
    takeProfit: number | null;
    stopKind: GuestPosition["stopKind"];
  }[];
  markers: { time: number; kind: string; side: "buy" | "sell" }[];
  decisions: {
    time: number;
    cycle: number;
    bid: number | null;
    outcome: "watching" | "reviewed" | "skipped" | "unavailable";
    commentary?: { market?: string; positions?: string; decision?: string } | null;
  }[];
  /** Aksi yang tercatat pada satu siklus, per nomor siklus. */
  chatActions?: Record<string, unknown[]> | null;
  planVisuals?: TradingAiPlanVisual[] | null;
  latestPlanCycle?: number | null;
}
/** Rekomendasi entry terakhir, tanpa nama bot, lot, dan alasan. Kontrak KB-16. */
export interface PublicSignal {
  side: "buy" | "sell";
  entryPrice: string;
  stopLoss: string;
  takeProfit: string | null;
  openedAt: string;
  outcome: "open" | "tp" | "sl" | "expired";
}
export interface PublicChartResponse extends Pick<TradingCandlesWithStructures, "dailyPivot" | "structures"> {
  instrument: string;
  timeframe: TradingTimeframe;
  items: TradingCandle[];
  quote?: TradingQuote | null;
  economicCalendar?: TradingEconomicCalendar;
  activity?: PublicActivity | null;
  /** Null berarti belum ada sinyal. Tidak ada berarti server belum menyediakannya. */
  recommendation?: PublicSignal | null;
  /** Whale Walls untuk BTCUSD dan ETHUSD (KB-16). */
  whaleWalls?: { side: "bid" | "ask"; price: string; notionalUsd: string }[];
}

async function get(path: string, init: RequestInit): Promise<Response> {
  let res: Response;
  try {
    res = await fetch(`${API}/public/trading/${path}`, {
      credentials: "same-origin",
      cache: "no-store",
      redirect: "manual",
      ...init,
    });
  } catch (e) {
    if (init.signal?.aborted) throw e;
    throw new NoAnswerError("Server tidak menjawab.", 0);
  }
  /* Path tamu belum dibuka di Cloudflare Access. */
  if (res.type === "opaqueredirect" || (res.status >= 300 && res.status < 400))
    throw new AccessExpiredError("Halaman tamu belum dibuka untuk umum.", res.status);
  if (!res.ok) throw problem(res.status, await res.json().catch(() => null), Number(res.headers.get("Retry-After")) || undefined);
  return res;
}
const json = async <T>(path: string, signal?: AbortSignal) =>
  (await (await get(path, signal ? { signal } : {})).json().catch(() => {
    throw new NoAnswerError("Jawaban server tidak bisa dibaca.", 0);
  })) as T;

export const publicApi = {
  board: (signal?: AbortSignal) => json<GuestBoard>("board", signal),
  chart: (o: { instrument?: string; timeframe: TradingTimeframe; count: number }, signal?: AbortSignal) =>
    json<PublicChartResponse>(
      `chart?${new URLSearchParams({ ...(o.instrument ? { instrument: o.instrument } : {}), timeframe: o.timeframe, count: String(o.count) })}`,
      signal,
    ),
  /** Agent tamu yang terpisah, tanpa alat dan tanpa akses akun (KB-11). Bukan chat milik pemilik. */
  async chat(
    body: { instrument: string; message: string; history: { role: "user" | "assistant"; content: string }[] },
    onText: (chunk: string) => void,
    signal: AbortSignal,
  ) {
    const res = await get("chat/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify(body),
      signal,
    });
    return readStream(res, onText, signal);
  },
};
