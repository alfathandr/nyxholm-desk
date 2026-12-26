import { request } from "./http";
import type { TradingCandle, TradingQuote } from "./types/trading";

export type Role = "admin" | "user";
/** Bot yang izinnya diatur admin. AI Autopilot tidak pernah dibagikan. */
export type GrantedBot = "mm_hunter" | "trend_runner";

export interface Me {
  id: string;
  email: string;
  name: string;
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

const post = <T>(path: string, body?: unknown) =>
  request<T>(`/auth/${path}`, { method: "POST", noRefresh: true, ...(body === undefined ? {} : { body }) });

export const authApi = {
  refresh: () => post<SessionTokens>("refresh"),
  login: (email: string, password: string, remember: boolean) => post<SessionTokens>("login", { email, password, remember }),
  /** Memakai refresh biasa saat 401, supaya logout tetap berlaku walau access token sudah kedaluwarsa. */
  logout: () => request<undefined>("/auth/logout", { method: "POST" }),
  sessions: (signal?: AbortSignal) =>
    request<{ items: DeviceSession[] }>("/auth/sessions", signal ? { signal } : {}).then((r) => r.items),
  revoke: (id: string) => request<undefined>(`/auth/sessions/${id}`, { method: "DELETE" }),
  /** Semua perangkat selain yang sedang dipakai. */
  revokeOthers: () => request<undefined>("/auth/sessions", { method: "DELETE" }),
  changePassword: (currentPassword: string, newPassword: string) =>
    request<undefined>("/auth/password", { method: "PUT", body: { currentPassword, newPassword } }),
};

/** Hanya diterima server dari admin. */
export const usersApi = {
  list: (signal?: AbortSignal) => request<{ items: ManagedUser[] }>("/users", signal ? { signal } : {}).then((r) => r.items),
  create: (body: { email: string; name: string; password: string; bots: GrantedBot[] }) =>
    request<ManagedUser>("/users", { method: "POST", body }),
  update: (id: string, body: { name?: string; active?: boolean; bots?: GrantedBot[] }) =>
    request<ManagedUser>(`/users/${id}`, { method: "PATCH", body }),
  resetPassword: (id: string, password: string) =>
    request<undefined>(`/users/${id}/password`, { method: "PUT", body: { password } }),
};

/** Bagian chart publik yang dipakai panel masuk. Hanya instrumen aktif, dan 404 bila dimatikan pemilik. */
export interface PublicChart {
  instrument: string;
  items: TradingCandle[];
  quote: TradingQuote | null;
}
export const publicChart = (signal?: AbortSignal) =>
  request<PublicChart>("/public/trading/chart", { noRefresh: true, ...(signal ? { signal } : {}) });
