import { ApiError, NoAnswerError, send } from "./http";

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
  if (!res.body) throw new NoAnswerError("Jawaban AI kosong", 0);
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) throw new NoAnswerError("Jawaban AI terputus sebelum selesai", 0);
      buf += value.replaceAll("\r", "");
      for (let end = buf.indexOf("\n\n"); end >= 0; end = buf.indexOf("\n\n")) {
        const data = buf
          .slice(0, end)
          .split("\n")
          .filter((l) => l.startsWith("data:"))
          .map((l) => l.slice(5).replace(/^ /, ""))
          .join("\n");
        buf = buf.slice(end + 2);
        if (!data) continue;
        if (data === "[DONE]") return;
        let frame: { delta?: string; error?: string };
        try {
          frame = JSON.parse(data) as typeof frame;
        } catch {
          onText(data);
          continue;
        }
        if (frame.error) throw new ApiError(frame.error, 0);
        if (frame.delta) onText(frame.delta);
      }
    }
  } catch (e) {
    if (e instanceof ApiError || signal?.aborted) throw e;
    throw new NoAnswerError("Jawaban AI terputus sebelum selesai", 0);
  } finally {
    void reader.cancel().catch(() => undefined);
  }
}
