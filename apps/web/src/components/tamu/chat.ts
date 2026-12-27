import { useEffect, useRef, useState } from "react";
import type { AiFeedItem, Symbol4 } from "@/components/ui/types";
import { ApiError } from "@/lib/api/errors";
import { publicApi } from "@/lib/api/public";
import { plain } from "@/lib/desk/base";
import { clock } from "@/lib/format";

type Message = Extract<AiFeedItem, { type: "message" }> & { at: number; failed?: boolean };
/** Sama dengan batas di kontrak KB-11. */
const MAX_CHARS = 500;
const HISTORY = 6;

/** Chat tamu: agent terpisah di server, hanya menjawab analisa. Pesannya hilang saat instrumen diganti atau halaman ditutup. */
export function useGuestChat(instrument: Symbol4) {
  const [messages, setMessages] = useState<Message[]>([]);
  const [busy, setBusy] = useState(false);
  const running = useRef<AbortController | null>(null);
  const seq = useRef(0);
  useEffect(
    () => () => {
      running.current?.abort();
      running.current = null;
      setBusy(false);
      setMessages([]);
    },
    [instrument],
  );

  const send = async (raw: string) => {
    const message = raw.trim();
    if (!message || running.current) return;
    const at = Date.now();
    const make = (role: Message["role"], text: string, more: Partial<Message> = {}): Message => ({
      id: `tamu-${++seq.current}`,
      type: "message",
      role,
      text,
      at: at + (role === "assistant" ? 1 : 0),
      time: clock(at, true),
      ...more,
    });
    const question = make("user", message);
    if (message.length > MAX_CHARS || !navigator.onLine) {
      const why = navigator.onLine ? `Pertanyaan terlalu panjang. Maksimum ${MAX_CHARS} karakter.` : "Anda sedang offline.";
      return setMessages((m) => [...m, { ...question, failed: true }, make("assistant", why, { failed: true })]);
    }
    const history = messages
      .filter((m) => !m.failed && m.text)
      .slice(-HISTORY)
      .map((m) => ({ role: m.role, content: m.text }));
    const answer = make("assistant", "", { streaming: true });
    const edit = (o: Partial<Message>) => setMessages((l) => l.map((m) => (m.id === answer.id ? { ...m, ...o } : m)));
    setMessages((m) => [...m, question, answer]);
    const ctrl = new AbortController();
    running.current = ctrl;
    setBusy(true);
    let whole = "";
    let frame = 0;
    const flush = () => {
      frame = 0;
      if (!ctrl.signal.aborted) edit({ text: plain(whole) });
    };
    try {
      await publicApi.chat(
        { instrument, message, history },
        (part) => {
          whole += part;
          if (!ctrl.signal.aborted && !frame) frame = requestAnimationFrame(flush);
        },
        ctrl.signal,
      );
      if (frame) {
        cancelAnimationFrame(frame);
        frame = 0;
      }
      if (!ctrl.signal.aborted) edit({ streaming: false, text: plain(whole) || "Tidak ada jawaban.", failed: !whole.trim() });
    } catch (e) {
      if (frame) {
        cancelAnimationFrame(frame);
        frame = 0;
      }
      if (ctrl.signal.aborted) return;
      const why =
        e instanceof ApiError && e.status === 429
          ? "Terlalu banyak pertanyaan. Coba lagi sebentar."
          : "Jawaban tidak bisa diambil.";
      edit({ streaming: false, failed: true, text: whole ? `${plain(whole)}\n\n${why}` : why });
    }
    if (running.current === ctrl) {
      running.current = null;
      setBusy(false);
    }
  };
  return { messages, busy, send: (t: string) => void send(t) };
}
