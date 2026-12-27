"use client";

import { useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { AiFeedItem } from "@/components/ui/types";
import { botsApi } from "@/lib/api/bots";
import { CHAT_MAX_CHARS, streamChat, type ChatTurn } from "@/lib/api/chat";
import { NoAnswerError } from "@/lib/api/http";
import type { TradingAutopilotState } from "@/lib/api/types/autopilot";
import type { BotsOverview } from "@/lib/api/types/bots";
import type { TradingStatus } from "@/lib/api/types/trading";
import { aiEnabled } from "@/lib/desk/ai";
import { isDemo, plain } from "@/lib/desk/base";
import { keys } from "@/lib/desk/keys";
import { explain } from "@/lib/desk/reasons";
import { clock } from "@/lib/format";
import { useUi } from "./ui-state";

export const COMMANDS = [
  { cmd: "/new", desc: "Mulai chat baru" },
  { cmd: "/status", desc: "Status engine dan bot" },
  { cmd: "/help", desc: "Daftar perintah" },
];
/** `local`: jawaban aplikasi ini sendiri, tidak ikut dikirim ke agent sebagai riwayat. */
type Message = Extract<AiFeedItem, { type: "message" }> & { at: number; local?: boolean };
interface Chat {
  messages: Message[];
  busy: boolean;
  send: (text: string) => void;
}
const Ctx = createContext<Chat | null>(null);
export const useChat = () => useContext(Ctx)!;

const history = (list: Message[]): ChatTurn[] =>
  list.filter((m) => !m.local && m.text.trim()).map((m) => ({ role: m.role, content: m.text }));

/** Chat hidup di atas semua layar, supaya jawaban yang sedang ditulis tidak terputus saat pindah layar. */
export function ChatProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient();
  const { say } = useUi();
  const [messages, setMessages] = useState<Message[]>([]);
  const [busy, setBusy] = useState(false);
  const list = useRef<Message[]>([]);
  const running = useRef<AbortController | null>(null);
  const seq = useRef(0);
  const put = useCallback((next: Message[]) => setMessages((list.current = next)), []);
  useEffect(() => () => running.current?.abort(), []);

  const add = useCallback(
    (role: Message["role"], text: string, more: Partial<Message> = {}) => {
      const at = Date.now();
      const id = `chat-${++seq.current}`;
      put([...list.current, { id, type: "message", role, text, at, time: clock(at, true), ...more }]);
      return id;
    },
    [put],
  );
  const edit = useCallback(
    (id: Message["id"], f: (m: Message) => Message) => put(list.current.map((m) => (m.id === id ? f(m) : m))),
    [put],
  );

  const local = useCallback(
    async (cmd: string): Promise<string> => {
      const status = qc.getQueryData<TradingStatus>(keys.status);
      const ai = qc.getQueryData<TradingAutopilotState>(keys.autopilot);
      if (cmd === "/help") return COMMANDS.map((c) => `${c.cmd}: ${c.desc}`).join("\n");
      if (cmd === "/model") return "Model AI diatur di halaman Koneksi.";
      /* Daftar bot tidak dimuat di semua layar. */
      const bots = await qc
        .ensureQueryData<BotsOverview>({ queryKey: keys.bots, queryFn: () => botsApi.overview() })
        .then((b) => b.items)
        .catch(() => undefined);
      if (!status) return "Status server belum dimuat.";
      return [
        `Akun: ${status.mode === "real" ? `Exness (${isDemo(qc.getQueryData(keys.accounts)) ? "Demo" : "Real"})` : "belum ada akun Exness"}`,
        `Instrumen aktif: ${status.instrument}`,
        `Kill switch: ${status.haltActive ? "aktif, trading terkunci" : "tidak aktif"}`,
        `AI Autopilot: ${ai ? (aiEnabled(ai) ? "menyala" : "mati") : "belum dimuat"}`,
        `Bot menyala: ${bots ? `${bots.filter((b) => b.enabled).length} dari ${bots.length}` : "belum dimuat"}`,
      ].join("\n");
    },
    [qc],
  );

  const send = useCallback(
    (raw: string) => {
      const text = raw.trim();
      if (!text) return;
      if (text === "/new") {
        running.current?.abort();
        running.current = null;
        setBusy(false);
        return put([]);
      }
      if (text === "/model" || COMMANDS.some((c) => c.cmd === text)) {
        add("user", text, { local: true });
        return void local(text).then((answer) => add("assistant", answer, { local: true }));
      }
      if (running.current) return;
      if (text.length > CHAT_MAX_CHARS) return say(`Pesan terlalu panjang. Maksimum ${CHAT_MAX_CHARS} karakter.`, true);
      const before = history(list.current);
      add("user", text);
      const id = add("assistant", "", { streaming: true });
      const ctrl = new AbortController();
      running.current = ctrl;
      setBusy(true);
      /* Teks mentah disimpan terpisah: penanda yang terpotong di tengah baru bisa dibersihkan setelah utuh. */
      let whole = "";
      let frame = 0;
      const flush = () => {
        frame = 0;
        if (!ctrl.signal.aborted) edit(id, (m) => ({ ...m, text: plain(whole) }));
      };
      void streamChat(
        text,
        before,
        (part) => {
          if (ctrl.signal.aborted) return;
          whole += part;
          if (!frame) frame = requestAnimationFrame(flush);
        },
        ctrl.signal,
      )
        .then(() => {
          if (frame) {
            cancelAnimationFrame(frame);
            frame = 0;
          }
          edit(id, (m) => ({ ...m, text: plain(whole) || m.text || "Agent tidak mengirim jawaban." }));
        })
        .catch((e: unknown) => {
          if (frame) {
            cancelAnimationFrame(frame);
            frame = 0;
          }
          if (ctrl.signal.aborted) return;
          const why =
            e instanceof NoAnswerError
              ? "Jawaban terputus. Bila Anda meminta order, periksa posisi sebelum mengirim ulang."
              : explain(e);
          const partial = plain(whole);
          edit(id, (m) => ({ ...m, text: [partial || m.text, why].filter(Boolean).join("\n\n") }));
        })
        .finally(() => {
          if (frame) cancelAnimationFrame(frame);
          /* Agent bisa membuka atau menutup order. */
          void qc.invalidateQueries({ queryKey: keys.live });
          if (running.current !== ctrl) return;
          running.current = null;
          edit(id, (m) => ({ ...m, streaming: false }));
          setBusy(false);
        });
    },
    [add, edit, local, put, qc, say],
  );
  const value = useMemo(() => ({ messages, busy, send }), [messages, busy, send]);
  return <Ctx value={value}>{children}</Ctx>;
}
