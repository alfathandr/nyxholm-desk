/** Akun Exness yang tersimpan di gateway. Nomor akun selalu tersamar. */

export type ExnessPlatform = "exness_api" | "mt5" | "mt4" | "exness_terminal";

export type ExnessMode = "real" | "demo";

export type ExnessAccountType = "auto" | "standard_cent" | "standard" | "pro" | "raw_spread" | "zero";

export interface ExnessAccount {
  id: string;
  alias: string;
  platform: ExnessPlatform;
  accountIdMasked: string;
  serverLabel: string;
  mode: ExnessMode;
  accountType: ExnessAccountType;
  detectedAccountType: string;
  currency: string;
  leverage: number;
  discoveryBaseUrl: string;
  enabled: boolean;
  isActive: boolean;
  hasSecrets: boolean;
  lastTestAt: number;
  lastTestStatus: string;
  lastTestMessage: string;
  specSyncedAt: number;
  createdAt: number;
  updatedAt: number;
}

export interface ExnessTestResult {
  ok: boolean;
  message: string;
  account: ExnessAccount;
}

/** Akun yang dijalankan engine dari secret environment server, bukan dari registry. Hanya baca. */
export interface ExnessEnvAccount {
  source: "env";
  alias: string;
  accountIdMasked: string;
  accountType?: string;
  currency?: string;
  leverage?: number;
  mode?: string;
  connectionStatus?: string;
  readOnly: true;
}
