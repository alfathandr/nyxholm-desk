import { request } from "./http";
import type { ExnessAccount, ExnessEnvAccount } from "./types/accounts";

export const accountsApi = {
  list: async (signal?: AbortSignal) => {
    const r = await request<{ accounts: ExnessAccount[] | null; envAccount?: ExnessEnvAccount | null }>(
      "/trading/accounts",
      signal ? { signal } : {},
    );
    return { accounts: r.accounts ?? [], envAccount: r.envAccount ?? null };
  },
  activate: (account: string, key: string) =>
    request<ExnessAccount>(`/trading/accounts/${encodeURIComponent(account)}/activate`, {
      method: "POST",
      body: {},
      idempotencyKey: key,
    }),
};
