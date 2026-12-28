"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui";
import { AdminOnly } from "@/components/akun/users-screen";
import { Screen } from "@/components/akun/frame";
import {
  hermesChatApi,
  streamHermesChat,
  type HermesActionResult,
  type HermesChatTurn,
} from "@/lib/api/hermes-chat";
import { useOffline } from "@/lib/desk/views";

interface Msg extends HermesChatTurn {
  id: string;
  actions?: HermesActionResult[];
  error?: string;
}

const ACTION_BLOCK_RE = /```(?:hermes-action|nyxholm-action|nyxholm-trade-action)[\s\S]*?(?:```|$)/g;
const cleanProse = (text: string) => text.replace(ACTION_BLOCK_RE, "").trim();

const STARTERS = [
  "Ringkas semua akun Exness, saldo, dan bot yang sedang berjalan.",
  "Tampilkan setelan risiko dan bot di semua akun Exness saya.",
  "Jalankan uji data lampau 14 hari untuk MM Hunter di XAUUSD.",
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
  const [focusAccount, setFocusAccount] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState("");
  const abortRef = useRef<AbortController | null>(null);
  const endRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, streaming]);

  useEffect(() => {
    return () => abortRef.current?.abort();
  }, []);

  const ctx = ctxQ.data;
  const accounts = ctx?.accounts ?? [];
  const activeId = focusAccount && accounts.some((a) => a.id === focusAccount)
    ? focusAccount
    : accounts.find((a) => a.isActive)?.id ?? accounts[0]?.id ?? "";

  const resetChat = () => {
    abortRef.current?.abort();
    setStreaming(false);
    setMessages([]);
    setError("");
  };

  const stopStream = () => {
    abortRef.current?.abort();
    setStreaming(false);
  };

  const submit = async (textOverride?: string) => {
    const text = (textOverride ?? input).trim();
    if (!text || streaming || offline) return;
    setError("");
    if (!textOverride) setInput("");

    const userMsg: Msg = { id: crypto.randomUUID(), role: "user", content: text };
    const assistantId = crypto.randomUUID();
    const history: HermesChatTurn[] = messages.map((m) => ({ role: m.role, content: m.content }));
    setMessages((prev) => [...prev, userMsg, { id: assistantId, role: "assistant", content: "" }]);
    setStreaming(true);

    const ctrl = new AbortController();
    abortRef.current = ctrl;
    let ranActions = false;

    try {
      await streamHermesChat(
        { message: text, history, ...(activeId ? { accountId: activeId } : {}) },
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
      abortRef.current = null;
      setStreaming(false);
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
              Berikan perintah untuk mengatur bot, batas risiko, uji data lampau, notifikasi WhatsApp per akun Exness, alarm harga, atau akun aktif.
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
                  {visible ? (
                    <div className="body" style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}>
                      {visible}
                    </div>
                  ) : m.role === "assistant" && streaming ? (
                    <span className="caption nx-muted">Menunggu jawaban Hermes...</span>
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
        {offline ? <p className="caption nx-muted">{offline}</p> : null}

        <form
          onSubmit={(e) => {
            e.preventDefault();
            void submit();
          }}
          style={{ display: "grid", gap: 8 }}
        >
          <textarea
            className="nx-input"
            rows={3}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void submit();
              }
            }}
            placeholder="Perintahkan Hermes untuk mengatur bot, risiko, WhatsApp, atau akun Exness..."
            disabled={streaming || !!offline}
            style={{ width: "100%", padding: 12, resize: "vertical", minHeight: 80 }}
          />
          <div className="nx-row" style={{ gap: 8 }}>
            {streaming ? (
              <Button type="button" variant="danger" block onClick={stopStream}>
                Hentikan
              </Button>
            ) : (
              <Button type="submit" block disabled={!input.trim() || !!offline || !ctx?.configured}>
                Kirim ke Hermes
              </Button>
            )}
          </div>
        </form>
      </section>
    </div>
  );
}
