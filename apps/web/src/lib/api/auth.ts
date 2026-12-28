import { request, type SendOptions } from "./http";
import type { BotChartActivity, BotsOverview, BotTrade, CustomBots } from "./types/bots";
import type { ExnessMode } from "./types/accounts";
import type {
  TradingAccount,
  TradingCandle,
  TradingHistoryResponse,
  TradingOrdersResponse,
  TradingPositionsResponse,
  TradingQuote,
  TradingStatus,
} from "./types/trading";

export type Role = "admin" | "user";
/** Bot yang izinnya diatur admin. `custom`: boleh mengimpor bot sendiri. AI Autopilot tidak pernah dibagikan. */
export type GrantedBot = "mm_hunter" | "trend_runner" | "custom";

export interface Me {
  id: string;
  email: string;
  name: string;
  /** Nomor WhatsApp yang disamarkan. Kosong bila belum diisi. */
  phone: string;
  role: Role;
  bots: GrantedBot[];
  /** false: belum ada engine untuk akun ini, jadi semua endpoint trading menolak. */
  tradingReady: boolean;
}
export interface SessionTokens {
  accessToken: string;
  /** ISO 8601. */
  expiresAt: string;
  user: Me;
}
export interface DeviceSession {
  id: string;
  deviceLabel: string;
  ip?: string;
  country?: string;
  createdAt: string;
  lastSeenAt: string;
  current: boolean;
}
export interface ManagedUser {
  id: string;
  email: string;
  name: string;
  role: Role;
  active: boolean;
  bots: GrantedBot[];
  createdAt: string;
  lastSeenAt?: string;
}

/** Nilai yang tidak dikirim engine bernilai null, misalnya selama engine itu mati. */
export interface UserTrading {
  userId: string;
  engineState: "running" | "starting" | "no_memory" | "unknown";
  engineMemoryBytes: number;
  engineRestarts: number;
  /** Kosong bila tidak ada akun Exness yang terhubung. */
  accountAlias: string;
  accountMode: ExnessMode | "";
  currency: string | null;
  balance: string | null;
  equity: string | null;
  floatingPnl: string | null;
  realizedPnlToday: string | null;
  openPositionsCount: number | null;
}

const post = <T>(path: string, body?: unknown) =>
  request<T>(`/auth/${path}`, { method: "POST", noRefresh: true, ...(body === undefined ? {} : { body }) });

export const authApi = {
  refresh: () => post<SessionTokens>("refresh"),
  login: (email: string, password: string, remember: boolean) => post<SessionTokens>("login", { email, password, remember }),
  register: (body: { email: string; name: string; phone: string; password: string }) => post<SessionTokens>("register", body),
  /** Kode dikirim ke WhatsApp. Jawabannya sama walaupun emailnya tidak terdaftar. */
  sendCode: (email: string) => post<undefined>("password/code", { email }),
  resetPassword: (email: string, code: string, newPassword: string) =>
    post<undefined>("password/reset", { email, code, newPassword }),
  /** Memakai refresh biasa saat 401, supaya logout tetap berlaku walau access token sudah kedaluwarsa. */
  logout: () => request<undefined>("/auth/logout", { method: "POST" }),
  sessions: (signal?: AbortSignal) =>
    request<{ items: DeviceSession[] }>("/auth/sessions", signal ? { signal } : {}).then((r) => r.items),
  revoke: (id: string) => request<undefined>(`/auth/sessions/${id}`, { method: "DELETE" }),
  /** Semua perangkat selain yang sedang dipakai. */
  revokeOthers: () => request<undefined>("/auth/sessions", { method: "DELETE" }),
  changePassword: (proof: { code: string } | { currentPassword: string }, newPassword: string) =>
    request<undefined>("/auth/password", { method: "PUT", body: { ...proof, newPassword } }),
  changePhone: (phone: string, currentPassword: string) =>
    request<Me>("/auth/phone", { method: "PUT", body: { phone, currentPassword } }),
};

export interface BotConfigSyncResult {
  ok: boolean;
  targetUserId: string;
  targetUserName: string;
  bots: string[];
  syncedCount: number;
  failedCount: number;
  results: { botId: string; accountId?: string; ok: boolean; error?: string }[];
}

/** Hanya diterima server dari admin. */
export const usersApi = {
  list: (signal?: AbortSignal) => request<{ items: ManagedUser[] }>("/users", signal ? { signal } : {}).then((r) => r.items),
  create: (body: { email: string; name: string; password: string; bots: GrantedBot[] }) =>
    request<ManagedUser>("/users", { method: "POST", body }),
  update: (id: string, body: { name?: string; active?: boolean; bots?: GrantedBot[] }) =>
    request<ManagedUser>(`/users/${id}`, { method: "PATCH", body }),
  resetPassword: (id: string, password: string) =>
    request<undefined>(`/users/${id}/password`, { method: "PUT", body: { password } }),
  /** Ditolak 409 `user_has_positions` selama masih ada posisi terbuka, kecuali `keep`. */
  remove: (id: string, keep: boolean) =>
    request<undefined>(`/users/${id}`, { method: "DELETE", ...(keep ? { query: { openPositions: "keep" } } : {}) }),
  syncBotConfig: (id: string, body?: { botId?: "all" | "mm_hunter" | "trend_runner" }) =>
    request<BotConfigSyncResult>(`/users/${encodeURIComponent(id)}/bot-config/sync`, { method: "POST", body: body ?? { botId: "all" } }),
  trading: (signal?: AbortSignal) =>
    request<{ items: UserTrading[]; serverMemoryAvailableBytes: number }>("/users/trading", signal ? { signal } : {}),
};

/** Akun milik pengguna lain. Server hanya menyediakan pembacaan, jadi tidak ada aksi di sini. */
export function userDesk(user: string) {
  const get = <R>(path: string, s?: AbortSignal, query?: SendOptions["query"]) =>
    request<R>(`/users/${encodeURIComponent(user)}/trading/${path}`, { ...(query ? { query } : {}), ...(s ? { signal: s } : {}) });
  return {
    status: (s?: AbortSignal) => get<TradingStatus>("status", s),
    account: (s?: AbortSignal) => get<TradingAccount>("account", s),
    positions: (s?: AbortSignal) => get<TradingPositionsResponse>("positions", s),
    orders: (s?: AbortSignal) => get<TradingOrdersResponse>("orders", s),
    history: (q: { limit?: number; cursor?: string }, s?: AbortSignal) => get<TradingHistoryResponse>("history", s, q),
    overview: (s?: AbortSignal) => get<BotsOverview>("python-bots", s),
    /** Bot impor pengguna itu beserta aturannya. */
    custom: (s?: AbortSignal) => get<CustomBots>("python-bots/custom", s),
    chartActivity: (instrument: string, s?: AbortSignal) =>
      get<BotChartActivity>("python-bots/chart-activity", s, { instrument, limit: 200 }),
    trades: (q: { since?: string; limit?: number; cursor?: string }, s?: AbortSignal) =>
      get<{ items: BotTrade[]; nextCursor: string | null }>("python-bots/trades", s, q),
  };
}

/** Bagian chart publik yang dipakai panel masuk. Hanya instrumen aktif, dan 404 bila dimatikan pemilik. */
export interface PublicChart {
  instrument: string;
  items: TradingCandle[];
  quote: TradingQuote | null;
}
export const publicChart = (signal?: AbortSignal) =>
  request<PublicChart>("/public/trading/chart", { noRefresh: true, ...(signal ? { signal } : {}) });
