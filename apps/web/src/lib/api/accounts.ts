import { request } from "./http";
import type { ExnessAccount, ExnessEnvAccount, ExnessMode } from "./types/accounts";

export interface NewAccount {
  alias: string;
  accountId: string;
  mode: ExnessMode;
  apiKey: string;
  apiSecret: string;
}
const at = (account: string) => `/trading/accounts/${encodeURIComponent(account)}`;

export const accountsApi = {
  list: async (signal?: AbortSignal) => {
    const r = await request<{ accounts: ExnessAccount[] | null; envAccount?: ExnessEnvAccount | null }>(
      "/trading/accounts",
      signal ? { signal } : {},
    );
    return { accounts: r.accounts ?? [], envAccount: r.envAccount ?? null };
  },
  activate: (account: string, key: string) =>
    request<ExnessAccount>(`${at(account)}/activate`, {
      method: "POST",
      body: {},
      idempotencyKey: key,
    }),
  create: (body: NewAccount) =>
    request<ExnessAccount>("/trading/accounts", { method: "POST", body: { platform: "exness_api", accountType: "auto", ...body } }),
  /** Nomor akun tidak bisa diganti. Isi lainnya dikirim ulang karena server menyimpan semuanya sekaligus. */
  setKey: (a: ExnessAccount, apiKey: string, apiSecret: string) =>
    request<ExnessAccount>(at(a.id), {
      method: "PUT",
      body: {
        alias: a.alias,
        platform: a.platform,
        serverLabel: a.serverLabel,
        mode: a.mode,
        accountType: a.accountType,
        discoveryBaseUrl: a.discoveryBaseUrl,
        apiKey,
        apiSecret,
      },
    }),
  /** Mencoba masuk ke Exness dengan kunci yang tersimpan. Tidak mengirim order. */
  test: (account: string) => request<{ ok: boolean; message: string }>(`${at(account)}/test`, { method: "POST", body: {} }),
  remove: (account: string) => request<undefined>(at(account), { method: "DELETE" }),
};
