"use client";

import { botOf } from "./bot-id";
import { useEffect, useRef, useState, type ClipboardEvent, type PointerEvent } from "react";
import { readImageFilesAsDataUrls, HERMES_MAX_IMAGES } from "@/lib/chat-images";
import { Icon, IconButton, Button, Segmented, Switch, BotBadge, cx } from "./base";
import { Markdown } from "./markdown";
import type {
  AiFeedDecision,
  AiLiveState,
  AiDrawerProps,
  AiFeedProps,
  AiHudProps,
  AiPlanCardProps,
  ChatComposerProps,
  ChatMessageProps,
  DecisionLogItemProps,
} from "./types";

const HUD = {
  analyzing: "Menganalisa",
  guard: "Mengawal posisi",
  monitoring: "Memantau",
  scheduled: "Terjadwal",
  standby: "Standby",
};
export function AiHud({
  state,
  countdown,
  bias,
  biasTone = "flat",
  confidence,
  summary,
  onScan,
  enabled,
  onToggle,
  cycle,
  locked,
}: AiHudProps) {
  const on = state !== "standby";
  return (
    <section className={cx("nx-card nx-hud", on && "is-on")} aria-label="AI Autopilot">
      <header className="nx-row">
        <span className="nx-hud-ic">
          <Icon name="ai" size={20} />
        </span>
        <div className="nx-grow">
          <div className="label" role="status">
            {HUD[state]}
            {countdown ? <span className="nx-num nx-muted"> · {countdown}</span> : null}
          </div>
          <span className="caption nx-muted">{cycle ? `Analisa #${cycle}` : "Belum ada analisa"}</span>
        </div>
        <Switch
          hideLabel
          label={enabled ? "Matikan AI Autopilot" : "Nyalakan AI Autopilot"}
          checked={enabled}
          onChange={onToggle}
          disabled={locked}
        />
      </header>
      {summary ? <p className="body">{summary}</p> : null}
      <footer className="nx-row">
        {bias ? (
          <span className={cx("nx-pill", `nx-pill-${biasTone === "flat" ? "idle" : biasTone}`)}>
            <Icon name={biasTone === "down" ? "trend-down" : biasTone === "up" ? "trend-up" : "minus"} size={14} />
            {bias}
            {confidence ? <span className="nx-num"> · {confidence}</span> : null}
          </span>
        ) : null}
        <span className="nx-grow" />
        <Button variant="neutral" icon="scan" loading={state === "analyzing"} onClick={onScan} disabled={locked}>
          Scan sekarang
        </Button>
      </footer>
    </section>
  );
}

export function AiPlanCard({ cycle, plans, validFor, madeAt }: AiPlanCardProps) {
  return (
    <section className="nx-card">
      <header className="nx-cardhead">
        <h3 className="heading nx-row">
          <span style={{ color: "var(--bot-ai)", display: "flex" }}>
            <Icon name="ai" />
          </span>
          Rencana AI #{cycle}
        </h3>
        <span className="caption nx-muted nx-num">{validFor ? `Berlaku ${validFor}` : madeAt ? `Dibuat ${madeAt}` : null}</span>
      </header>
      {plans.map((p, i) => (
        <article key={i} className="nx-plan">
          <div className="nx-row">
            <span className={cx("nx-side", p.side === "buy" ? "is-buy" : "is-sell")}>{p.side === "buy" ? "Buy" : "Sell"}</span>
            <span className="label">{p.kind}</span>
            <span className="caption nx-muted">{p.priority}</span>
            <span className="nx-grow" />
            {p.status ? <span className={cx("nx-pill nx-num", p.hot ? "nx-pill-ai" : "nx-pill-idle")}>{p.status}</span> : null}
          </div>
          <dl className="nx-plan-kv nx-num">
            {[
              ["Entry", p.entry],
              ["SL", p.sl],
              ["TP", p.tp],
              ["R:R", p.rr],
            ].map(([a, b]) => (
              <div key={a}>
                <dt className="caption nx-muted">{a}</dt>
                <dd className="num-sm">{b}</dd>
              </div>
            ))}
          </dl>
        </article>
      ))}
    </section>
  );
}

const DEC: Record<AiFeedDecision["decision"], [text: string, icon: string, tone: string]> = {
  executed: ["Eksekusi", "check", "up"],
  hold: ["Tahan", "pause", "idle"],
  skipped: ["Dilewati", "right", "idle"],
  error: ["Gagal", "warning", "down"],
  guard: ["Proteksi", "shield", "info"],
};
export function DecisionLogItem({
  bot = "ai_autopilot",
  time,
  cycle,
  decision,
  symbol,
  lines = [],
  actions = [],
  defaultOpen = true,
}: DecisionLogItemProps) {
  const [open, setOpen] = useState(defaultOpen),
    [t, ic, tone] = DEC[decision];
  return (
    <article className="nx-log" style={{ "--bot": `var(--bot-${botOf(bot).v})` }}>
      <span className="nx-log-rail" aria-hidden>
        <span className="nx-log-ic">
          <Icon name={botOf(bot).icon} size={16} />
        </span>
      </span>
      <div className="nx-log-body">
        <button type="button" className="nx-log-head" aria-expanded={open} onClick={() => setOpen(!open)}>
          <span className="nx-grow">
            <span className="label">
              {botOf(bot).name}
              {cycle ? <span className="nx-num"> #{cycle}</span> : null}
            </span>
            <span className="caption nx-muted nx-num">
              {symbol ? `${symbol} · ` : ""}
              {time}
            </span>
          </span>
          <span className={`nx-pill nx-pill-${tone}`}>
            <Icon name={ic} size={14} />
            {t}
          </span>
          <Icon name={open ? "down" : "right"} size={18} />
        </button>
        {open ? (
          <>
            <dl className="nx-log-lines">
              {lines.map((l) => (
                <div key={l.label}>
                  <dt className="caption nx-muted">{l.label}</dt>
                  <dd className="body">{l.text}</dd>
                </div>
              ))}
            </dl>
            {actions.length ? (
              <ul className="nx-log-act">
                {actions.map((a) => (
                  <li key={a} className="num-sm nx-num">
                    <Icon name="check" size={14} />
                    {a}
                  </li>
                ))}
              </ul>
            ) : null}
          </>
        ) : null}
      </div>
    </article>
  );
}

export function ChatMessage({ role, time, model, streaming, images, markdown = true, children }: ChatMessageProps) {
  const showMd = role === "assistant" && markdown && typeof children === "string";
  return (
    <div className={cx("nx-msg", `is-${role}`)}>
      <div className="nx-bubble body">
        {images && images.length ? (
          <div className="nx-bubble-imgs">
            {images.map((src, idx) => (
              <img key={idx} src={src} alt={`Lampiran ${idx + 1}`} />
            ))}
          </div>
        ) : null}
        {showMd ? <Markdown text={children} /> : children}
        {streaming ? <span className="nx-caret" role="img" aria-label="Sedang menulis" /> : null}
      </div>
      <span className="caption nx-muted nx-num">
        {role === "user" ? "Anda" : model || "AI"} · {time}
      </span>
    </div>
  );
}

export function ChatComposer({
  value = "",
  onChange = () => {},
  onSend,
  onStop,
  prompts = [],
  commands = [],
  streaming,
  disabled,
  allowImages = false,
  placeholder = "Tanya posisi, analisa, atau ketik /",
}: ChatComposerProps) {
  const [images, setImages] = useState<string[]>([]);
  const [imgErr, setImgErr] = useState("");
  const fileRef = useRef<HTMLInputElement>(null);
  const taRef = useRef<HTMLTextAreaElement>(null);

  const firstToken = value.startsWith("/") && !/\s/.test(value) ? value.toLowerCase() : "";
  const show = firstToken ? commands.filter((c) => c.cmd.toLowerCase().startsWith(firstToken)) : [];

  useEffect(() => {
    const el = taRef.current;
    if (!el) return;
    el.style.height = "auto";
    /* Kosong: satu baris. Petunjuknya bisa terukur dua baris sebelum font selesai dimuat. */
    if (value) el.style.height = `${Math.min(el.scrollHeight, 140)}px`;
  }, [value]);

  const addFiles = async (files: FileList | File[]) => {
    if (!allowImages) return;
    setImgErr("");
    try {
      const { added, error } = await readImageFilesAsDataUrls(files, images.length);
      if (added.length) setImages((prev) => [...prev, ...added].slice(0, HERMES_MAX_IMAGES));
      if (error) setImgErr(error);
    } catch {
      setImgErr("Gagal membaca berkas gambar.");
    }
  };

  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    if (!allowImages) return;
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

  const canSend = !disabled && (!!value.trim() || images.length > 0);
  const submit = () => {
    if (streaming && !commands.some((c) => c.cmd === value.trim().toLowerCase())) return;
    if (!canSend) return;
    const sentImages = images.length ? [...images] : undefined;
    onSend?.(value, sentImages);
    setImages([]);
    setImgErr("");
  };

  return (
    <div className="nx-composer">
      {show.length ? (
        <div className="nx-cmds" role="listbox" aria-label="Perintah">
          {show.map((c, i) => (
            <button
              key={c.cmd}
              type="button"
              role="option"
              aria-selected={i === 0}
              onClick={() => {
                onChange(c.takesArgs ? `${c.cmd} ` : c.cmd);
                taRef.current?.focus();
              }}
            >
              <b>{c.cmd}</b>
              <span className="nx-muted">{c.desc}</span>
            </button>
          ))}
        </div>
      ) : prompts.length ? (
        <div className="nx-prompts">
          {prompts.map((p) => (
            <button key={p} type="button" className="nx-chip" disabled={disabled} onClick={() => onChange(p)}>
              {p}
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
      {imgErr ? <p className="caption nx-down" role="alert">{imgErr}</p> : null}
      <form
        className="nx-inputrow"
        onSubmit={(e) => {
          e.preventDefault();
          submit();
        }}
      >
        {allowImages ? (
          <>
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
              disabled={disabled || images.length >= HERMES_MAX_IMAGES}
              onClick={() => fileRef.current?.click()}
            >
              <Icon name="camera" size={20} />
            </button>
          </>
        ) : null}
        <textarea
          ref={taRef}
          rows={1}
          aria-label="Pesan ke AI"
          placeholder={placeholder}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          onPaste={onPaste}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              submit();
            }
          }}
          disabled={disabled}
        />
        {streaming && onStop ? (
          <button
            type="button"
            className="nx-send nx-stop"
            aria-label="Hentikan respon AI"
            onClick={onStop}
          >
            <Icon name="rect" size={16} />
          </button>
        ) : (
          <button
            type="submit"
            className="nx-send"
            aria-label="Kirim pesan"
            disabled={!canSend || (!!streaming && !commands.some((c) => c.cmd === value.trim().toLowerCase()))}
          >
            <Icon name="send" />
          </button>
        )}
      </form>
    </div>
  );
}

/** Satu keputusan dalam aliran AI: alasan lengkap selalu terbuka. */
function FeedDecision({
  bot = "ai_autopilot",
  guard,
  cycle,
  symbol,
  price,
  time,
  decision,
  lines = [],
  actions = [],
  fresh,
}: AiFeedDecision) {
  const [t, ic, tone] = DEC[decision],
    b = botOf(bot);
  return (
    <article className={cx("nx-fdec", fresh && "is-fresh")} aria-label={[b.name, symbol, t].filter(Boolean).join(", ")}>
      <header>
        <BotBadge bot={bot} />
        <span className="caption nx-muted nx-num nx-grow">{guard ? "Kawal posisi" : cycle ? `#${cycle}` : ""}</span>
        <span className={`nx-pill nx-pill-${tone}`}>
          <Icon name={ic} size={14} />
          {t}
        </span>
      </header>
      <span className="caption nx-muted nx-num">
        {[symbol, price].filter(Boolean).join(" ")}
        {symbol || price ? " · " : ""}
        {time}
      </span>
      <dl>
        {lines.map((l) => (
          <div key={l.label} className={l.label === "Keputusan" ? "is-key" : undefined}>
            <dt className="caption nx-muted">{l.label}</dt>
            <dd className="nx-fbody">{l.text}</dd>
          </div>
        ))}
      </dl>
      {actions.length ? (
        <ul className="nx-log-act">
          {actions.map((a) => (
            <li key={a} className="num-sm nx-num">
              <Icon name="check" size={14} />
              {a}
            </li>
          ))}
        </ul>
      ) : null}
    </article>
  );
}

const FILTERS: { value: "all" | "decision" | "message"; label: string }[] = [
  { value: "all", label: "Semua" },
  { value: "decision", label: "Keputusan" },
  { value: "message", label: "Chat" },
];
/**
 * Aliran langsung: keputusan AI dan chat dalam satu garis waktu.
 * order "newest-last" untuk desktop (terbaru di bawah), "newest-first" untuk mobile (terbaru di atas).
 */
export function AiFeed({
  items,
  live,
  order = "newest-last",
  enabled,
  onToggle,
  onScan,
  onSend = () => {},
  onStop,
  busy,
  prompts = [],
  commands = [],
  header = true,
  defaultFilter = "all",
  filters = true,
  placeholder,
  locked,
  switching,
  allowImages = false,
  readOnly,
}: AiFeedProps) {
  const [filter, setFilter] = useState<"all" | "decision" | "message">(defaultFilter),
    [draft, setDraft] = useState(""),
    [away, setAway] = useState(false),
    box = useRef<HTMLDivElement>(null),
    stay = useRef(true),
    first = order === "newest-first";
  const running = live && live.state === "analyzing",
    shown = items.filter((i) => filter === "all" || i.type === filter),
    list = first ? [...shown].reverse() : shown,
    last = items[items.length - 1],
    lastText = last?.type === "message" ? last.text : undefined;
  const jump = (smooth: boolean) => {
    const e = box.current;
    if (e) e.scrollTo({ top: first ? 0 : e.scrollHeight, behavior: smooth ? "smooth" : "auto" });
    stay.current = true;
    setAway(false);
  };
  useEffect(() => {
    if (stay.current) jump(false);
    else setAway(true);
    /* Hanya berjalan saat isi bertambah, bukan setiap render. */
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [items.length, lastText, running, filter]);
  const onScroll = () => {
    const e = box.current;
    if (!e) return;
    const near = first ? e.scrollTop < 40 : e.scrollHeight - e.scrollTop - e.clientHeight < 40;
    stay.current = near;
    if (near) setAway(false);
  };
  const run =
    running && filter !== "message" ? (
      <div key="run" className="nx-frun" role="status">
        <span className="nx-spin" aria-hidden />
        <div>
          <span className="label">Sedang menganalisa {live.symbol}</span>
          <span className="caption nx-muted">{live.task}</span>
        </div>
      </div>
    ) : null;
  const newest = shown.length ? shown[shown.length - 1]!.id : null;
  return (
    <section className="nx-feed" aria-label="AI Autopilot dan chat">
      {header && live ? (
        <AiLive live={live} enabled={enabled} onToggle={onToggle} onScan={onScan} locked={locked || switching} />
      ) : null}
      {filters ? (
        <Segmented variant="quiet" size="s" label="Isi aliran AI" options={FILTERS} value={filter} onChange={setFilter} />
      ) : null}
      <div className="nx-feedwrap">
        <div
          ref={box}
          className="nx-feedlist"
          onScroll={onScroll}
          tabIndex={0}
          role="log"
          aria-label={first ? "Terbaru di atas" : "Terbaru di bawah"}
        >
          {first ? run : null}
          {list.map((i) =>
            i.type === "message" ? (
              <ChatMessage key={i.id} {...i}>
                {i.text}
              </ChatMessage>
            ) : (
              <FeedDecision key={i.id} {...i} fresh={i.fresh && i.id === newest} />
            ),
          )}
          {!list.length && !run ? (
            <p className="caption nx-muted nx-feedempty">
              {filter === "message"
                ? `Belum ada chat.${locked ? "" : " Tulis pertanyaan di bawah."}`
                : "Belum ada keputusan hari ini."}
            </p>
          ) : null}
          {first ? null : run}
        </div>
        {away ? (
          <button type="button" className="nx-feedjump" onClick={() => jump(true)}>
            <Icon name="down" size={16} />
            Terbaru
          </button>
        ) : null}
      </div>
      {readOnly ? null : (
        <ChatComposer
          value={draft}
          onChange={setDraft}
          onSend={(q, imgs) => {
            if (!q.trim() && !(imgs && imgs.length)) return;
            stay.current = true;
            if (filter === "decision") setFilter("all");
            onSend(q, imgs);
            setDraft("");
          }}
          {...(onStop ? { onStop } : {})}
          allowImages={allowImages}
          prompts={prompts}
          commands={commands}
          streaming={busy}
          disabled={locked}
          {...(placeholder ? { placeholder } : {})}
        />
      )}
    </section>
  );
}

/** Kepala panel AI: apa yang sedang dikerjakan dan kapan analisa berikutnya. */
function AiLive({
  live,
  enabled = false,
  onToggle,
  onScan,
  locked,
}: Pick<AiFeedProps, "enabled" | "onToggle" | "onScan" | "locked"> & { live: AiLiveState }) {
  const running = live.state === "analyzing";
  return (
    <header className={cx("nx-live", enabled && "is-on")}>
      <span className="nx-live-ic">
        <Icon name="ai" size={18} />
      </span>
      <div className="nx-grow">
        <span className="label">{HUD[live.state]}</span>
        <span className="caption nx-muted nx-num">{live.note}</span>
      </div>
      {onScan ? (
        <IconButton variant="ghost" icon="scan" label="Scan sekarang" onClick={onScan} disabled={running || !enabled || locked} />
      ) : null}
      {onToggle ? (
        <Switch
          hideLabel
          label={enabled ? "Matikan AI Autopilot" : "Nyalakan AI Autopilot"}
          checked={enabled}
          onChange={onToggle}
          disabled={locked}
        />
      ) : null}
      <span className="nx-livebar" aria-hidden>
        <span className={running ? "is-run" : undefined} style={running ? undefined : { width: `${live.progress || 0}%` }} />
      </span>
    </header>
  );
}

const SNAP = [0, 0.6, 0.94] as const;
type Snap = 0 | 1 | 2;
type Drag = { y: number; from: number; at: number; k: number; moved: boolean; h: number; d: number };
/**
 * Panel AI mobile. Bilah ringkasnya ditarik ke atas atau ditekan.
 * Letakkan di dalam wadah position absolute dengan inset 0 dan pointer-events none.
 */
export function AiDrawer({ live, summary, children, defaultSnap = 0 }: AiDrawerProps) {
  const [snap, setSnap] = useState<Snap>(defaultSnap),
    [drag, setDrag] = useState<number | null>(null),
    sheet = useRef<HTMLDivElement>(null),
    g = useRef<Drag | null>(null);
  const full = () => sheet.current!.parentElement!.offsetHeight,
    zoom = () => sheet.current!.parentElement!.getBoundingClientRect().height / full() || 1;
  const down = (e: PointerEvent<HTMLElement>) => {
    if ((e.target as HTMLElement).closest("[data-nodrag]")) return;
    g.current = {
      y: e.clientY,
      from: SNAP[snap] * full(),
      at: Date.now(),
      k: zoom(),
      moved: false,
      h: SNAP[snap] * full(),
      d: 0,
    };
    e.currentTarget.setPointerCapture(e.pointerId);
  };
  const move = (e: PointerEvent<HTMLElement>) => {
    const s = g.current;
    if (!s) return;
    const d = (s.y - e.clientY) / s.k;
    if (Math.abs(d) > 5) s.moved = true;
    if (s.moved) {
      s.h = Math.max(0, Math.min(full() * SNAP[2], s.from + d));
      s.d = d;
      setDrag(s.h);
    }
  };
  const up = () => {
    const s = g.current;
    g.current = null;
    if (!s || !s.moved) return;
    const v = s.d / Math.max(1, Date.now() - s.at),
      r = s.h / full();
    let n = SNAP.reduce<number>((b, q, i) => (Math.abs(q - r) < Math.abs(SNAP[b]! - r) ? i : b), 0);
    if (n === snap && Math.abs(v) > 0.35) n = Math.max(0, Math.min(2, snap + Math.sign(v)));
    if (snap === 0 && s.d > 40 && n === 0) n = 1;
    setSnap(n as Snap);
    setDrag(null);
  };
  const tap = (n: Snap) => () => {
    if (g.current && g.current.moved) return;
    setSnap(n);
  };
  const h = drag != null ? drag : null,
    open = snap > 0 || drag != null,
    ev = { onPointerDown: down, onPointerMove: move, onPointerUp: up, onPointerCancel: up };
  const moved = useRef(0);
  useEffect(() => {
    if (drag != null) moved.current = Date.now();
  }, [drag]);
  const safe = (n: Snap) => () => {
    if (Date.now() - moved.current > 250) tap(n)();
  };
  return (
    <>
      <button type="button" className="nx-peek" aria-expanded={snap > 0} {...ev} onClick={safe(1)}>
        <span className="nx-sr">Buka chat dan keputusan AI. </span>
        <span className="nx-peek-grab" aria-hidden />
        <span className={cx("nx-live-ic", live.state !== "standby" && "is-on")}>
          {live.state === "analyzing" ? <span className="nx-spin" aria-hidden /> : <Icon name="ai" size={16} />}
        </span>
        <span className="nx-peek-text">
          <span className="label">
            {HUD[live.state]}
            {live.countdown ? <span className="nx-num nx-muted"> · {live.countdown}</span> : null}
          </span>
          <span className="caption nx-muted">{summary}</span>
        </span>
        <span className="nx-peek-up">
          <Icon name="down" size={18} />
        </span>
      </button>
      {snap === 2 && drag == null ? (
        <button type="button" className="nx-drawer-scrim" aria-label="Kecilkan panel AI" onClick={() => setSnap(1)} />
      ) : null}
      <div
        ref={sheet}
        className={cx("nx-drawer", drag != null && "is-drag")}
        role="dialog"
        aria-label="AI Autopilot dan chat"
        aria-hidden={!open}
        style={{
          height: h != null ? h : `${(SNAP[snap] || SNAP[1]) * 100}%`,
          transform: open ? "none" : "translateY(105%)",
          visibility: open ? "visible" : "hidden",
        }}
        onKeyDown={(e) => e.key === "Escape" && setSnap(0)}
      >
        <div className="nx-drawer-head" {...ev}>
          <button
            type="button"
            className="nx-drawer-grab"
            aria-label={snap === 2 ? "Kecilkan panel AI" : "Besarkan panel AI"}
            onClick={safe(snap === 2 ? 1 : 2)}
          >
            <span />
          </button>
          <span data-nodrag>
            <IconButton variant="ghost" icon="close" label="Tutup panel AI" onClick={() => setSnap(0)} />
          </span>
        </div>
        <div className="nx-drawer-body">{open ? children : null}</div>
      </div>
    </>
  );
}
