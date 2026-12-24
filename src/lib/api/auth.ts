import { startAuthentication, type PublicKeyCredentialRequestOptionsJSON } from "@simplewebauthn/browser";
import { NYXHOLM } from "../config";
import { request } from "./http";
import type { TradingCandle, TradingQuote } from "./types/trading";

export interface SessionTokens {
  accessToken: string;
  /** ISO 8601. */
  expiresAt: string;
}

export interface AuthStatus {
  accessEmail: string;
  hasPasskey: boolean;
  authenticated: boolean;
  vaultInitialized: boolean;
}

export interface DeviceRequest {
  requestId: string;
  pollKey: string;
  approveKey: string;
  userCode: string;
  deviceSummary: string;
  expiresAt: string;
}

export type DevicePoll =
  { status: "pending"; expiresAt: string } | { status: "expired" | "rejected" } | ({ status: "approved" } & SessionTokens);

const post = <T>(path: string, body?: unknown) =>
  request<T>(`/auth/${path}`, { method: "POST", noRefresh: true, ...(body === undefined ? {} : { body }) });

/** go-webauthn membungkus opsi dalam `publicKey`. */
type Options = { publicKey: PublicKeyCredentialRequestOptionsJSON };

export const authApi = {
  refresh: () => post<SessionTokens>("refresh"),
  status: () => request<AuthStatus>("/auth/status", { noRefresh: true }),
  /** Memakai refresh biasa saat 401, supaya logout tetap berlaku walau access token sudah kedaluwarsa. */
  logout: () => request<undefined>("/auth/logout", { method: "POST" }),
  /** Minta passkey ke browser. Hasilnya diserahkan ke `finishLogin`. */
  async assertPasskey(): Promise<unknown> {
    const { publicKey } = await post<Options>("passkey/login/begin");
    return startAuthentication({ optionsJSON: publicKey });
  },
  finishLogin: (credential: unknown, rememberDevice: boolean) =>
    post<SessionTokens>("passkey/login/finish", { credential, rememberDevice }),
  deviceStart: (rememberDevice: boolean) => post<DeviceRequest>("device/start", { purpose: "login", rememberDevice }),
  devicePoll: ({ requestId, pollKey }: DeviceRequest) => post<DevicePoll>("device/poll", { requestId, pollKey }),
  deviceCancel: ({ requestId, pollKey }: DeviceRequest) => post<unknown>("device/reject", { requestId, pollKey }),
};

/** Halaman persetujuan milik Nyxholm. */
export const approveUrl = (key?: string) => `${NYXHOLM || location.origin}/login/approve${key ? `?t=${encodeURIComponent(key)}` : ""}`;

/** Bagian chart publik yang dipakai panel masuk. Hanya instrumen aktif, dan 404 bila dimatikan pemilik. */
export interface PublicChart {
  instrument: string;
  items: TradingCandle[];
  quote: TradingQuote | null;
}
export const publicChart = (signal?: AbortSignal) =>
  request<PublicChart>("/public/trading/chart", { noRefresh: true, ...(signal ? { signal } : {}) });
