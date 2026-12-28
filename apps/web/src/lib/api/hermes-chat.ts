import { request, send } from "./http";

export interface HermesChatAccount {
  id: string;
  alias: string;
  accountType: string;
  currency: string;
  enabled: boolean;
  isActive: boolean;
  engineState?: string;
  runningBots: number;
  waNumberCount: number;
  waEnabled: boolean;
}

export interface HermesChatContext {
  configured: boolean;
  profileId?: string;
  profileName?: string;
  model?: string;
  waReady: boolean;
  accounts: HermesChatAccount[];
}

export interface HermesActionResult {
  action: string;
  accountId?: string;
  ok: boolean;
  summary: string;
  error?: string;
}

export interface HermesChatTurn {
  role: "user" | "assistant";
  content: string;
}

export const hermesChatApi = {
  context: (signal?: AbortSignal) =>
    request<HermesChatContext>("/hermes/chat/context", signal ? { signal } : {}),
};

/**
 * Mengirim pesan ke Hermes Master Control dan membaca respons SSE:
 * `delta` (teks bertahap), `actions` (hasil eksekusi aksi aplikasi), `error`, atau `[DONE]`.
 */
export async function streamHermesChat(
  body: { message: string; history: HermesChatTurn[]; accountId?: string },
  handlers: {
    onDelta: (chunk: string) => void;
    onActions: (actions: HermesActionResult[]) => void;
    onError: (message: string) => void;
  },
  signal?: AbortSignal,
): Promise<void> {
  const res = await send("/hermes/chat/stream", {
    method: "POST",
    accept: "text/event-stream",
    body: {
      message: body.message.slice(0, 8000),
      history: body.history.slice(-20),
      ...(body.accountId ? { accountId: body.accountId } : {}),
    },
    ...(signal ? { signal } : {}),
  });
  if (!res.body) return;
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  while (true) {
    if (signal?.aborted) break;
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buf.indexOf("\n\n")) !== -1) {
      const frame = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      for (const line of frame.split("\n")) {
        if (!line.startsWith("data:")) continue;
        const raw = line.slice(5).trim();
        if (!raw || raw === "[DONE]") continue;
        try {
          const ev = JSON.parse(raw) as {
            delta?: string;
            actions?: HermesActionResult[];
            error?: string;
          };
          if (ev.delta) handlers.onDelta(ev.delta);
          if (ev.actions && ev.actions.length > 0) handlers.onActions(ev.actions);
          if (ev.error) handlers.onError(ev.error);
        } catch {
          // Abaikan frame yang tidak valid
        }
      }
    }
  }
}
