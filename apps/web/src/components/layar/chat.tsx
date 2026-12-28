"use client";

import { useQueryClient } from "@tanstack/react-query";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { AiFeedItem } from "@/components/ui/types";
import {
  expandHermesCommand,
  HERMES_COMMANDS,
  streamHermesChat,
  type HermesChatTurn,
} from "@/lib/api/hermes-chat";
import { NoAnswerError } from "@/lib/api/http";
import { plain } from "@/lib/desk/base";
import { explain } from "@/lib/desk/reasons";
import { clock } from "@/lib/format";
import { useUi } from "./ui-state";

export const COMMANDS = HERMES_COMMANDS;

const ACTION_BLOCK_RE = /```(?:hermes-action|nyxholm-action|nyxholm-trade-action)[\s\S]*?(?:```|$)/g;
const cleanHermesText = (raw: string) => plain(raw).replace(ACTION_BLOCK_RE, "").trim();

/** `local`: jawaban aplikasi ini sendiri, tidak ikut dikirim ke agent sebagai riwayat. */
type Message = Extract<AiFeedItem, { type: "message" }> & { at: number; local?: boolean };
interface Chat {
  messages: Message[];
  busy: boolean;
  send: (text: string, images?: string[]) => void;
  stop: () => void;
}
const Ctx = createContext<Chat | null>(null);
export const useChat = () => useContext(Ctx)!;

const history = (list: Message[]): HermesChatTurn[] =>
  list.filter((m) => !m.local && m.text.trim()).map((m) => ({ role: m.role, content: m.text }));

/** Chat Hermes hidup di atas semua layar, supaya jawaban yang sedang ditulis tidak terputus saat pindah layar. */
export function ChatProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient();
  const { say } = useUi();
  const [messages, setMessages] = useState<Message[]>([]);
  const [busy, setBusy] = useState(false);
  const list = useRef<Message[]>([]);
  const running = useRef<AbortController | null>(null);
  const activeId = useRef<Message["id"] | null>(null);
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

  const stop = useCallback(() => {
    const ctrl = running.current;
    if (!ctrl) return;
    running.current = null;
    ctrl.abort();
    const id = activeId.current;
    activeId.current = null;
    if (id !== null) {
      edit(id, (m) => ({
        ...m,
        streaming: false,
        text: m.text ? `${m.text}\n\n*(Dihentikan)*` : "*(Dihentikan)*",
      }));
    }
    setBusy(false);
  }, [edit]);

  const send = useCallback(
    (raw: string, images?: string[]) => {
      const text = raw.trim();
      const hasImages = !!(images && images.length > 0);
      if (!text && !hasImages) return;

      const cmd = text.split(/\s+/)[0]?.toLowerCase() ?? "";
      if (cmd === "/new") {
        running.current?.abort();
        running.current = null;
        activeId.current = null;
        setBusy(false);
        return put([]);
      }
      if (cmd === "/stop") {
        return stop();
      }
      if (cmd === "/help") {
        add("user", text, { local: true });
        const md = [
          "### Daftar Perintah Hermes",
          "| Perintah | Fungsi |",
          "|---|---|",
          ...HERMES_COMMANDS.map((c) => `| \`${c.cmd}\` | ${c.desc} |`),
        ].join("\n");
        return void add("assistant", md, { local: true, markdown: true });
      }
      if (cmd === "/model") {
        add("user", text, { local: true });
        return void add(
          "assistant",
          "Profil dan model Hermes diatur di halaman **Koneksi**. Halaman ini sudah terhubung langsung ke kontrol penuh Hermes.",
          { local: true, markdown: true },
        );
      }

      if (running.current) return;
      if (text.length > 8000) return say("Pesan terlalu panjang. Maksimum 8000 karakter.", true);

      const expanded = expandHermesCommand(text) ?? text;
      const before = history(list.current);
      add("user", text || "Analisa gambar terlampir.", images?.length ? { images } : {});
      const id = add("assistant", "", { streaming: true, markdown: true, model: "Hermes" });
      const ctrl = new AbortController();
      running.current = ctrl;
      activeId.current = id;
      setBusy(true);

      let whole = "";
      let frame = 0;
      let ranActions = false;
      const flush = () => {
        frame = 0;
        if (!ctrl.signal.aborted) edit(id, (m) => ({ ...m, text: cleanHermesText(whole) }));
      };

      void streamHermesChat(
        {
          message: expanded || "Analisa gambar terlampir.",
          history: before,
          ...(images?.length ? { images } : {}),
        },
        {
          onDelta: (part) => {
            if (ctrl.signal.aborted) return;
            whole += part;
            if (!frame) frame = requestAnimationFrame(flush);
          },
          onActions: () => {
            ranActions = true;
          },
          onError: (msg) => {
            if (ctrl.signal.aborted) return;
            whole += `\n\n> **Gagal:** ${msg}`;
            if (!frame) frame = requestAnimationFrame(flush);
          },
        },
        ctrl.signal,
      )
        .then(() => {
          if (frame) {
            cancelAnimationFrame(frame);
            frame = 0;
          }
          if (ctrl.signal.aborted) return;
          edit(id, (m) => ({ ...m, text: cleanHermesText(whole) || m.text || "Hermes tidak mengirim jawaban." }));
        })
        .catch((e: unknown) => {
          if (frame) {
            cancelAnimationFrame(frame);
            frame = 0;
          }
          if (ctrl.signal.aborted) return;
          const why =
            e instanceof NoAnswerError
              ? "Jawaban terputus. Bila Anda meminta perubahan atau order, periksa status sebelum mengirim ulang."
              : explain(e);
          const partial = cleanHermesText(whole);
          edit(id, (m) => ({ ...m, text: [partial || m.text, why].filter(Boolean).join("\n\n") }));
        })
        .finally(() => {
          if (frame) cancelAnimationFrame(frame);
          if (ranActions) {
            void qc.invalidateQueries();
          }
          if (running.current !== ctrl) return;
          running.current = null;
          activeId.current = null;
          edit(id, (m) => ({ ...m, streaming: false }));
          setBusy(false);
        });
    },
    [add, edit, put, qc, say, stop],
  );
  const value = useMemo(() => ({ messages, busy, send, stop }), [messages, busy, send, stop]);
  return <Ctx value={value}>{children}</Ctx>;
}
