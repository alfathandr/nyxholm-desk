"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState, type ClipboardEvent } from "react";
import { Button, Icon, Markdown } from "@/components/ui";
import { AdminOnly } from "@/components/akun/users-screen";
import { Screen } from "@/components/akun/frame";
import {
  expandHermesCommand,
  HERMES_COMMANDS,
  hermesChatApi,
  streamHermesChat,
  type HermesActionResult,
  type HermesChatTurn,
} from "@/lib/api/hermes-chat";
import { HERMES_MAX_IMAGES, readImageFilesAsDataUrls } from "@/lib/chat-images";
import { useOffline } from "@/lib/desk/views";

interface Msg extends HermesChatTurn {
  id: string;
  images?: string[];
  actions?: HermesActionResult[];
  error?: string;
}

const ACTION_BLOCK_RE = /```(?:hermes-action|nyxholm-action|nyxholm-trade-action)[\s\S]*?(?:```|$)/g;
const cleanProse = (text: string) => text.replace(ACTION_BLOCK_RE, "").trim();

const STARTERS = [
  "Ringkas semua akun Exness, saldo, dan bot yang sedang berjalan.",
  "Tampilkan setelan risiko dan bot di semua akun Exness saya.",
  "Tunning bot MM Hunter di XAUUSD dengan backtest berulang sampai hasil terbaik.",
  "Cek status notifikasi WhatsApp di tiap akun Exness saya.",
];

export const HermesScreen = () => (
  <AdminOnly>
    <Screen title="Hermes">
      <HermesWorkspace />
    </Screen>
  </AdminOnly>
);

function HermesWorkspace() {
  const qc = useQueryClient();
  const offline = useOffline();
  const ctxQ = useQuery({
    queryKey: ["hermes", "chat-context"],
    queryFn: ({ signal }) => hermesChatApi.context(signal),
    refetchInterval: 15000,
  });

  const [messages, setMessages] = useState<Msg[]>([]);
  const [input, setInput] = useState("");
  const [images, setImages] = useState<string[]>([]);
  const [imgErr, setImgErr] = useState("");
  const [focusAccount, setFocusAccount] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState("");
  const abortRef = useRef<AbortController | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const taRef = useRef<HTMLTextAreaElement>(null);
  const endRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, streaming]);

  useEffect(() => {
    return () => abortRef.current?.abort();
  }, []);

  useEffect(() => {
    const el = taRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 180)}px`;
  }, [input]);

  const ctx = ctxQ.data;
  const accounts = ctx?.accounts ?? [];
  const activeId =
    focusAccount && accounts.some((a) => a.id === focusAccount)
      ? focusAccount
      : (accounts.find((a) => a.isActive)?.id ?? accounts[0]?.id ?? "");

  const firstToken = input.startsWith("/") && !/\s/.test(input) ? input.toLowerCase() : "";
  const shownCmds = firstToken ? HERMES_COMMANDS.filter((c) => c.cmd.toLowerCase().startsWith(firstToken)) : [];

  const resetChat = () => {
    abortRef.current?.abort();
    setStreaming(false);
    setMessages([]);
    setImages([]);
    setImgErr("");
    setError("");
  };

  const stopStream = () => {
    if (!abortRef.current) return;
    abortRef.current.abort();
    abortRef.current = null;
    setStreaming(false);
    setMessages((prev) =>
      prev.map((m, i) =>
        i === prev.length - 1 && m.role === "assistant"
          ? { ...m, content: m.content ? `${m.content}\n\n*(Dihentikan)*` : "*(Dihentikan)*" }
          : m,
      ),
    );
  };

  const addFiles = async (files: FileList | File[]) => {
    setImgErr("");
    try {
      const { added, error: ferr } = await readImageFilesAsDataUrls(files, images.length);
      if (added.length) setImages((prev) => [...prev, ...added].slice(0, HERMES_MAX_IMAGES));
      if (ferr) setImgErr(ferr);
    } catch {
      setImgErr("Gagal membaca berkas gambar.");
    }
  };

  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const files: File[] = [];
    for (const item of Array.from(e.clipboardData.items)) {
      if (item.kind === "file" && item.type.startsWith("image/")) {
        const f = item.getAsFile();
        if (f) files.push(f);
      }
    }
    if (files.length) {
      e.preventDefault();
      void addFiles(files);
    }
  };

  const submit = async (textOverride?: string) => {
    const text = (textOverride ?? input).trim();
    const sentImages = textOverride ? [] : [...images];
    if ((!text && sentImages.length === 0) || offline) return;

    const cmd = text.split(/\s+/)[0]?.toLowerCase() ?? "";
    if (cmd === "/new") {
      setInput("");
      return resetChat();
    }
    if (cmd === "/stop") {
      setInput("");
      return stopStream();
    }
    if (cmd === "/help") {
      setInput("");
      const md = [
        "### Daftar Perintah Hermes",
        "| Perintah | Fungsi |",
        "|---|---|",
        ...HERMES_COMMANDS.map((c) => `| \`${c.cmd}\` | ${c.desc} |`),
      ].join("\n");
      setMessages((prev) => [
        ...prev,
        { id: crypto.randomUUID(), role: "user", content: text },
        { id: crypto.randomUUID(), role: "assistant", content: md },
      ]);
      return;
    }
    if (cmd === "/model") {
      setInput("");
      setMessages((prev) => [
        ...prev,
        { id: crypto.randomUUID(), role: "user", content: text },
        {
          id: crypto.randomUUID(),
          role: "assistant",
          content: `Profil aktif: **${ctx?.profileName || "Belum diatur"}**${ctx?.model ? ` (\`${ctx.model}\`)` : ""}. Pengaturan profil ada di halaman **Koneksi**.`,
        },
      ]);
      return;
    }

    if (streaming) return;
    setError("");
    setImgErr("");
    if (!textOverride) {
      setInput("");
      setImages([]);
    }

    const expanded = expandHermesCommand(text) ?? text;
    const userMsg: Msg = {
      id: crypto.randomUUID(),
      role: "user",
      content: text || "Analisa gambar terlampir.",
      ...(sentImages.length ? { images: sentImages } : {}),
    };
    const assistantId = crypto.randomUUID();
    const history: HermesChatTurn[] = messages.map((m) => ({ role: m.role, content: m.content }));
    setMessages((prev) => [...prev, userMsg, { id: assistantId, role: "assistant", content: "" }]);
    setStreaming(true);

    const ctrl = new AbortController();
    abortRef.current = ctrl;
    let ranActions = false;

    try {
      await streamHermesChat(
        {
          message: expanded || "Analisa gambar terlampir.",
          history,
          ...(activeId ? { accountId: activeId } : {}),
          ...(sentImages.length ? { images: sentImages } : {}),
        },
        {
          onDelta: (chunk) => {
            setMessages((prev) =>
              prev.map((m) => (m.id === assistantId ? { ...m, content: m.content + chunk } : m)),
            );
          },
          onActions: (actions) => {
            ranActions = true;
            setMessages((prev) =>
              prev.map((m) => (m.id === assistantId ? { ...m, actions } : m)),
            );
          },
          onError: (msg) => {
            setMessages((prev) =>
              prev.map((m) => (m.id === assistantId ? { ...m, error: msg } : m)),
            );
          },
        },
        ctrl.signal,
      );
      if (ranActions) {
        await qc.invalidateQueries();
      }
    } catch (e) {
      if (!(e instanceof DOMException && e.name === "AbortError")) {
        const msg = e instanceof Error ? e.message : "Gagal menghubungi Hermes.";
        setError(msg);
      }
    } finally {
      if (abortRef.current === ctrl) {
        abortRef.current = null;
        setStreaming(false);
      }
    }
  };

  return (
    <div style={{ display: "grid", gap: 16 }}>
      <section className="nx-card" aria-label="Status Hermes">
        <div className="nx-row" style={{ gap: 8, flexWrap: "wrap", justifyContent: "space-between" }}>
          <div style={{ display: "grid", gap: 4 }}>
            <span className="heading">Kontrol penuh Hermes</span>
            <span className="caption nx-muted">
              {ctx?.configured
                ? `Profil: ${ctx.profileName || "Hermes"}${ctx.model ? ` (${ctx.model})` : ""}`
                : "Profil Hermes belum dihubungkan."}
              {" | "}
              WhatsApp: {ctx?.waReady ? "Tersambung" : "Belum siap"}
            </span>
          </div>
          <div className="nx-row" style={{ gap: 8 }}>
            {!ctx?.configured && ctxQ.isSuccess ? (
              <Link href="/koneksi" className="label">
                Atur di Koneksi
              </Link>
            ) : null}
            <Button variant="neutral" disabled={messages.length === 0 && !streaming} onClick={resetChat}>
              Obrolan baru
            </Button>
          </div>
        </div>

        {accounts.length > 0 ? (
          <div style={{ display: "grid", gap: 8 }}>
            <label htmlFor="hermes-focus-account" className="caption nx-muted">
              Fokus akun Exness default (Hermes tetap bisa mengatur semua akun sekaligus)
            </label>
            <select
              id="hermes-focus-account"
              className="nx-input"
              value={activeId}
              onChange={(e) => setFocusAccount(e.target.value)}
              style={{ minHeight: 44 }}
            >
              {accounts.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.alias} ({a.accountType === "demo" ? "Demo" : "Real"}) - {a.runningBots} bot aktif - {a.waNumberCount} nomor WA
                </option>
              ))}
            </select>
            <div className="nx-row" style={{ gap: 8, flexWrap: "wrap" }}>
              {accounts.map((a) => (
                <span key={a.id} className={`nx-pill ${a.isActive || a.runningBots > 0 ? "nx-pill-up" : ""}`}>
                  {a.alias}: {a.runningBots} bot{a.waEnabled ? `, ${a.waNumberCount} WA` : ", WA mati"}
                </span>
              ))}
            </div>
          </div>
        ) : (
          <p className="caption nx-muted">Belum ada akun Exness yang terhubung.</p>
        )}
      </section>

      <section className="nx-card" aria-label="Percakapan Hermes" style={{ display: "grid", gap: 12 }}>
        {messages.length === 0 ? (
          <div style={{ display: "grid", gap: 12 }}>
            <p className="body nx-muted">
              Berikan perintah untuk mengatur bot, backtest berulang, batas risiko, notifikasi WhatsApp per akun Exness, alarm harga, atau akun aktif. Ketik <code>/</code> untuk daftar perintah.
            </p>
            <div style={{ display: "grid", gap: 8 }}>
              {STARTERS.map((prompt) => (
                <Button
                  key={prompt}
                  variant="neutral"
                  block
                  disabled={!!offline || !ctx?.configured}
                  onClick={() => void submit(prompt)}
                >
                  {prompt}
                </Button>
              ))}
            </div>
          </div>
        ) : (
          <div style={{ display: "grid", gap: 12 }}>
            {messages.map((m) => {
              const visible = m.role === "assistant" ? cleanProse(m.content) : m.content;
              return (
                <div
                  key={m.id}
                  style={{
                    display: "grid",
                    gap: 8,
                    padding: 12,
                    borderRadius: 12,
                    background:
                      m.role === "user"
                        ? "var(--surface-raised, rgba(255,255,255,0.08))"
                        : "var(--surface-sunken, rgba(255,255,255,0.03))",
                  }}
                >
                  <span className="caption nx-muted">{m.role === "user" ? "Anda" : "Hermes"}</span>
                  {m.images && m.images.length ? (
                    <div className="nx-bubble-imgs">
                      {m.images.map((src, idx) => (
                        <img key={idx} src={src} alt={`Lampiran ${idx + 1}`} />
                      ))}
                    </div>
                  ) : null}
                  {visible ? (
                    m.role === "assistant" ? (
                      <Markdown text={visible} />
                    ) : (
                      <div className="body" style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
                        {visible}
                      </div>
                    )
                  ) : m.role === "assistant" && streaming ? (
                    <span className="caption nx-muted">Hermes sedang bekerja...</span>
                  ) : null}
                  {m.actions && m.actions.length > 0 ? (
                    <div style={{ display: "grid", gap: 6 }} aria-label="Hasil eksekusi aksi">
                      {m.actions.map((a, idx) => (
                        <div
                          key={`${a.action}-${idx}`}
                          className="ly-row"
                          style={{ display: "grid", gap: 2, padding: "8px 10px", borderRadius: 8 }}
                        >
                          <div className="nx-row" style={{ gap: 8 }}>
                            <span className={`nx-pill ${a.ok ? "nx-pill-up" : "nx-pill-down"}`}>
                              {a.ok ? "Berhasil" : "Gagal"}
                            </span>
                            <span className="label">{a.action}</span>
                          </div>
                          <span className={`caption ${a.ok ? "nx-muted" : "nx-down"}`}>
                            {a.ok ? a.summary : a.error}
                          </span>
                        </div>
                      ))}
                    </div>
                  ) : null}
                  {m.error ? (
                    <p className="caption nx-down" role="alert">
                      {m.error}
                    </p>
                  ) : null}
                </div>
              );
            })}
            <div ref={endRef} />
          </div>
        )}

        {error ? (
          <p className="caption nx-down" role="alert">
            {error}
          </p>
        ) : null}
        {imgErr ? (
          <p className="caption nx-down" role="alert">
            {imgErr}
          </p>
        ) : null}
        {offline ? <p className="caption nx-muted">{offline}</p> : null}

        {shownCmds.length ? (
          <div className="nx-cmds" role="listbox" aria-label="Perintah Hermes">
            {shownCmds.map((c, i) => (
              <button
                key={c.cmd}
                type="button"
                role="option"
                aria-selected={i === 0}
                onClick={() => {
                  setInput(c.takesArgs ? `${c.cmd} ` : c.cmd);
                  taRef.current?.focus();
                }}
              >
                <b>{c.cmd}</b>
                <span className="nx-muted">{c.desc}</span>
              </button>
            ))}
          </div>
        ) : null}

        {images.length ? (
          <div className="nx-attach-preview" aria-label="Lampiran gambar">
            {images.map((src, idx) => (
              <div key={idx} className="nx-attach-thumb">
                <img src={src} alt={`Lampiran ${idx + 1}`} />
                <button
                  type="button"
                  aria-label={`Hapus lampiran ${idx + 1}`}
                  onClick={() => setImages((prev) => prev.filter((_, i) => i !== idx))}
                >
                  ×
                </button>
              </div>
            ))}
          </div>
        ) : null}

        <form
          className="nx-inputrow"
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
        >
          <input
            ref={fileRef}
            type="file"
            accept="image/*"
            multiple
            hidden
            onChange={(e) => {
              if (e.target.files?.length) void addFiles(e.target.files);
              e.target.value = "";
            }}
          />
          <button
            type="button"
            className="nx-attach"
            aria-label="Lampirkan gambar"
            disabled={!!offline || images.length >= HERMES_MAX_IMAGES}
            onClick={() => fileRef.current?.click()}
          >
            <Icon name="camera" size={20} />
          </button>
          <textarea
            ref={taRef}
            rows={1}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onPaste={onPaste}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void submit();
              }
            }}
            placeholder="Perintahkan Hermes, lampirkan gambar, Shift+Enter baris baru, atau ketik /"
            disabled={!!offline}
          />
          {streaming ? (
            <button
              type="button"
              className="nx-send nx-stop"
              aria-label="Hentikan respon AI"
              onClick={stopStream}
            >
              <Icon name="rect" size={16} />
            </button>
          ) : (
            <button
              type="submit"
              className="nx-send"
              aria-label="Kirim ke Hermes"
              disabled={(!input.trim() && images.length === 0) || !!offline || !ctx?.configured}
            >
              <Icon name="send" />
            </button>
          )}
        </form>
      </section>
    </div>
  );
}
