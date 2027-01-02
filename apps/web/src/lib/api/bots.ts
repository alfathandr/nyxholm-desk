import { request, type SendOptions } from "./http";
import type {
  BacktestBody,
  BacktestResult,
  BotAuditItem,
  BotChartActivity,
  BotExposure,
  BotInstrumentToggleResult,
  BotConfig,
  BotConfigPatch,
  BotRunMode,
  BotSummary,
  BotsOverview,
  BotTrade,
  CustomBots,
  CustomCheck,
  CustomGuide,
  PythonBotId,
  ReplayDays,
  ReplayView,
  SignalReportView,
  WatchChartResponse,
} from "./types/bots";
import type { TradingTimeframe } from "./types/trading";

type Signal = AbortSignal | undefined;
const B = "/trading/python-bots";
const REPORT = "/trading/signal-report";
const get = <R>(path: string, signal: Signal, query?: SendOptions["query"]) =>
  request<R>(B + path, { ...(query ? { query } : {}), ...(signal ? { signal } : {}) });
const write = <R>(method: "POST" | "PUT", path: string, body: unknown, key: string) =>
  request<R>(B + path, { method, body, idempotencyKey: key });

/**
 * `confirmLive` hanya boleh bernilai true setelah pengguna menekan tombol konfirmasi di layar.
 * Bila perlu tetapi tidak dikirim, engine menolak.
 */
export const botsApi = {
  overview: (s?: Signal) => get<BotsOverview>("", s),
  chartActivity: (instrument: string, s?: Signal) => get<BotChartActivity>("/chart-activity", s, { instrument, limit: 200 }),
  /** Candle untuk dilihat saja. Tidak mengubah instrumen aktif. */
  watchChart: (q: { instrument: string; timeframe: TradingTimeframe; count?: number }, s?: Signal) =>
    get<WatchChartResponse>("/watch-chart", s, q),
  audit: (q: { botId?: string; instrument?: string; limit?: number; since?: string }, s?: Signal) =>
    get<{ items: BotAuditItem[] }>("/audit", s, q),
  /** Risiko ke SL per instrumen, gabungan semua bot, AI, dan manual. */
  exposure: (s?: Signal) => get<BotExposure>("/coordination/exposure", s),
  trades: (
    q: { botId?: string; mode?: BotRunMode; since?: string; until?: string; limit?: number; cursor?: string },
    s?: Signal,
  ) => get<{ items: BotTrade[]; nextCursor: string | null }>("/trades", s, q),

  /** Hitungan ulang atas candle lama. Tidak membuka posisi, tidak mengubah setelan, dan tidak terpengaruh status bot. */
  backtest: (bot: PythonBotId, body: BacktestBody, s?: Signal) =>
    request<BacktestResult>(`${B}/${bot}/backtest`, { method: "POST", body, ...(s ? { signal: s } : {}) }),

  /** Uji atas candle asli Exness. Berjalan di server dan tidak membuka posisi. */
  replay: (bot: PythonBotId, s?: Signal) => get<ReplayView>(`/${bot}/replay`, s),
  startReplay: (bot: PythonBotId, body: { instrument: string; days: ReplayDays }, key: string) =>
    write<ReplayView>("POST", `/${bot}/replay`, body, key),
  cancelReplay: (bot: PythonBotId, key: string) =>
    request<ReplayView>(`${B}/${bot}/replay`, { method: "DELETE", idempotencyKey: key }),

  /** Hasil sinyal chart di candle lama. Berjalan di server dan tidak membuka posisi. */
  signalReport: (s?: Signal) => request<SignalReportView>(REPORT, s ? { signal: s } : {}),
  startSignalReport: (body: { instrument: string; days: ReplayDays }, key: string) =>
    request<SignalReportView>(REPORT, { method: "POST", body, idempotencyKey: key }),
  cancelSignalReport: (key: string) => request<SignalReportView>(REPORT, { method: "DELETE", idempotencyKey: key }),

  config: (bot: PythonBotId, s?: Signal) =>
    get<{ activeConfig: BotConfig }>(`/${bot}`, s, { fields: "activeConfig", includeSchema: "false" }).then((r) => r.activeConfig),
  /** Hanya field yang dikirim yang berubah. */
  saveConfig: (bot: PythonBotId, config: BotConfigPatch, confirmLive: boolean, key: string) =>
    write<unknown>(
      "PUT",
      `/${bot}/config`,
      { updatedBy: "user", config, ...(confirmLive ? { confirmLive: true } : {}) },
      key,
    ),

  /** Bot impor milik pengguna ini. */
  custom: (s?: Signal) => get<CustomBots>("/custom", s),
  /** Panduan format yang bisa disalin ke AI. */
  guide: (s?: Signal) => get<CustomGuide>("/custom/guide", s),
  /** Hanya memeriksa. Tidak menyimpan apa pun. */
  checkCustom: (text: string, replaceBotId?: PythonBotId) =>
    request<CustomCheck>(`${B}/custom/check`, { method: "POST", body: { text, ...(replaceBotId ? { replaceBotId } : {}) } }),
  importCustom: (text: string, replaceBotId: PythonBotId | undefined, key: string) =>
    write<BotSummary>("POST", "/custom", { text, updatedBy: "user", ...(replaceBotId ? { replaceBotId } : {}) }, key),
  deleteCustom: (bot: PythonBotId, key: string) =>
    request<{ deleted: string }>(`${B}/custom/${bot}`, { method: "DELETE", idempotencyKey: key }),

  start: (bot: PythonBotId, executionMode: BotRunMode, confirmLive: boolean, key: string) =>
    write<BotSummary>("POST", `/${bot}/start`, { executionMode, confirmLive }, key),
  /** Posisi terbuka dibiarkan. Menutupnya adalah aksi tersendiri. */
  stop: (bot: PythonBotId, key: string) => write<BotSummary>("POST", `/${bot}/stop`, { closeOpenPositions: false }, key),
  pause: (bot: PythonBotId, key: string) => write<BotSummary>("POST", `/${bot}/pause`, {}, key),
  resume: (bot: PythonBotId, key: string) => write<BotSummary>("POST", `/${bot}/resume`, {}, key),
  pauseAll: (key: string) => write<unknown>("POST", "/pause-all", {}, key),
  setAiGuard: (bot: PythonBotId, enabled: boolean, key: string) =>
    write<Partial<BotSummary>>("PUT", `/${bot}/ai-autopilot`, { enabled }, key),
  setInstrument: (bot: PythonBotId, instrument: string, enabled: boolean, confirmLive: boolean, key: string) =>
    write<BotInstrumentToggleResult>(
      "PUT",
      `/${bot}/instruments/${encodeURIComponent(instrument)}`,
      { enabled, updatedBy: "user", ...(confirmLive ? { confirmLive: true } : {}) },
      key,
    ),
};
