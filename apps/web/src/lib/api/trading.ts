import { request, type SendOptions } from "./http";
import type {
  TradingAuditQueryParams,
  TradingAuditReport,
  TradingAutopilotState,
  TradingAutopilotUpdateRequest,
} from "./types/autopilot";
import type {
  DeskEvent,
  InstrumentSpecsResponse,
  PerformanceSummary,
  TradingKillSwitchResetResult,
  TradingOrderBookResponse,
} from "./types/market";
import type {
  TradingAccount,
  TradingCandlesWithStructures,
  TradingDemoProfile,
  TradingHistoryResponse,
  TradingKillSwitchResult,
  TradingMode,
  TradingModifyOrderRequest,
  TradingOpenPositionRequest,
  TradingOperationAck,
  TradingOrdersResponse,
  TradingPlaceOrderRequest,
  TradingPositionsResponse,
  TradingRiskLimits,
  TradingStatus,
  TradingTimeframe,
  TradingWsTicket,
} from "./types/trading";

type Signal = AbortSignal | undefined;
const T = "/trading";
const id = encodeURIComponent;
const get = <R>(path: string, signal: Signal, query?: SendOptions["query"]) =>
  request<R>(T + path, { ...(query ? { query } : {}), ...(signal ? { signal } : {}) });

export const tradingApi = {
  status: (s?: Signal) => get<TradingStatus>("/status", s),
  account: (s?: Signal) => get<TradingAccount>("/account", s),
  positions: (s?: Signal) => get<TradingPositionsResponse>("/positions", s),
  orders: (s?: Signal) => get<TradingOrdersResponse>("/orders", s),
  history: (q: { limit?: number; cursor?: string }, s?: Signal) => get<TradingHistoryResponse>("/history", s, q),
  candles: (q: { timeframe: TradingTimeframe; count?: number }, s?: Signal) =>
    get<TradingCandlesWithStructures>("/candles", s, q),
  orderBook: (depth: number, s?: Signal) => get<TradingOrderBookResponse>("/orderbook", s, { depth }),
  riskLimits: (s?: Signal) => get<TradingRiskLimits>("/risk-limits", s),
  demoProfile: (s?: Signal) => get<TradingDemoProfile>("/demo/profile", s),
  performance: (s?: Signal) => get<PerformanceSummary>("/performance/summary", s),
  events: (q: { limit?: number; cursor?: string }, s?: Signal) =>
    get<{ events: DeskEvent[]; nextCursor: string }>("/events", s, q),
  specs: (s?: Signal) => get<InstrumentSpecsResponse>("/python-bots/instruments/specs", s),
  wsTicket: () => request<TradingWsTicket>(`${T}/ws-ticket`, { method: "POST" }),

  /* Aksi. `key` adalah Idempotency-Key milik satu niat pengguna. */
  setMode: (mode: TradingMode, key: string) =>
    request<TradingStatus>(`${T}/mode`, { method: "PUT", body: { mode }, idempotencyKey: key }),
  setInstrument: (instrument: string, key: string) =>
    request<TradingStatus>(`${T}/instrument`, { method: "PUT", body: { instrument }, idempotencyKey: key }),
  openPosition: (body: TradingOpenPositionRequest, key: string) =>
    request<TradingOperationAck>(`${T}/positions`, { method: "POST", body, idempotencyKey: key }),
  closePosition: (position: string, key: string, volume?: string) =>
    request<TradingOperationAck>(`${T}/positions/${id(position)}`, { method: "DELETE", query: { volume }, idempotencyKey: key }),
  placeOrder: (body: TradingPlaceOrderRequest, key: string) =>
    request<TradingOperationAck>(`${T}/orders`, { method: "POST", body, idempotencyKey: key }),
  modifyOrder: (order: string, body: TradingModifyOrderRequest, key: string) =>
    request<TradingOperationAck>(`${T}/orders/${id(order)}`, { method: "PATCH", body, idempotencyKey: key }),
  cancelOrder: (order: string, key: string) =>
    request<TradingOperationAck>(`${T}/orders/${id(order)}`, { method: "DELETE", idempotencyKey: key }),
  /** Menutup semua posisi, membatalkan semua pending order, dan mematikan AI Autopilot. */
  killSwitch: (reason: string, key: string) =>
    request<TradingKillSwitchResult>(`${T}/kill-switch`, { method: "POST", body: { reason }, idempotencyKey: key }),
  resetKillSwitch: (reason: string, key: string) =>
    request<TradingKillSwitchResetResult>(`${T}/kill-switch/reset`, { method: "POST", body: { reason }, idempotencyKey: key }),
};

export const autopilotApi = {
  state: (logLimit = 50, s?: Signal) => get<TradingAutopilotState>("/autopilot/state", s, { logLimit }),
  audit: (q: TradingAuditQueryParams, s?: Signal) => get<TradingAuditReport>("/autopilot/audit", s, { ...q }),
  start: (key: string) =>
    request<TradingAutopilotState>(`${T}/autopilot/start`, { method: "POST", body: {}, idempotencyKey: key }),
  stop: (key: string) => request<TradingAutopilotState>(`${T}/autopilot/stop`, { method: "POST", body: {}, idempotencyKey: key }),
  /** Memulai satu siklus sekarang. Siklus ini boleh membuka order. */
  runNow: (key: string) =>
    request<TradingAutopilotState>(`${T}/autopilot/run-now`, { method: "POST", body: {}, idempotencyKey: key }),
  configure: (body: TradingAutopilotUpdateRequest, key: string) =>
    request<TradingAutopilotState>(`${T}/autopilot/config`, { method: "PUT", body, idempotencyKey: key }),
};
