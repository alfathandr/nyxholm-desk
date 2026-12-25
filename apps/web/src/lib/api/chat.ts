import { send } from "./http";
import { readStream } from "./sse";

export interface ChatTurn {
  role: "user" | "assistant";
  content: string;
}
export const CHAT_MAX_CHARS = 4000;
export const CHAT_MAX_HISTORY = 20;

/**
 * Kirim satu pesan ke agent trading dan terima jawabannya sedikit demi sedikit.
 * Agent bisa mengeksekusi order sesuai aturan backend, jadi pesan tidak pernah dikirim ulang otomatis.
 */
export async function streamChat(
  message: string,
  history: ChatTurn[],
  onText: (chunk: string) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await send("/trading/chat/stream", {
    method: "POST",
    accept: "text/event-stream",
    body: { message: message.slice(0, CHAT_MAX_CHARS), ...(history.length ? { history: history.slice(-CHAT_MAX_HISTORY) } : {}) },
    ...(signal ? { signal } : {}),
  });
  return readStream(res, onText, signal);
}
