"use client";

import { useState } from "react";
import { BotSettings, Button, ConfirmSheet, IconButton, InstrumentMark, Stepper, Switch } from "@/components/ui";
import { BOTS } from "@/components/ui/base";
import type { AiSettings, PythonBotSettings } from "@/components/ui/types";
import { fixed, sameDecimal } from "@/lib/decimal";
import { notices, type BotKey } from "@/lib/desk/account";
import { useBusy } from "@/lib/desk/act";
import { auditText, logDecision, newest } from "@/lib/desk/ai";
import { cash, digitsOf, STOP, SYMBOLS, valueAt } from "@/lib/desk/base";
import { useAudit, useAutopilot, useBots, useDesk, useEvents, usePositions } from "@/lib/desk/data";
import type { PositionView } from "@/lib/desk/orders";
import { useBotViews, useCondition, useLock, useOffline, usePending, usePositionViews } from "@/lib/desk/views";
import { clock } from "@/lib/format";
import { useAdmin } from "@/lib/session";
import { slots, useActions } from "./actions";
import { AccountLimits, BotLimits } from "./limits";
import { CardHead, Dialog, Load } from "./parts";
import { SharePortfolio, SharePosition, ShareTrade } from "./share";
import { useUi, type Confirm } from "./ui-state";

export function Settings({ bot, onClose }: { bot: BotKey; onClose?: () => void }) {
  const views = useBotViews();
  const lock = useLock();
  const { open, panel } = useUi();
  const act = useActions();
  const busy = useBusy().has(slots.bot(bot));
  const [draft, setDraft] = useState<Partial<AiSettings>>({});
  const [bots, ai] = [useBots(), useAutopilot()];
  const v = views.find((b) => b.bot === bot);
  /* Konfirmasi yang dibuka dari dialog ini kembali ke dialog ini. */
  const back = onClose ? panel : null;
  const value = v && "scanInterval" in v.settings ? { ...v.settings, ...draft } : v?.settings;
  const dirty = !!v && Object.entries(draft).some(([k, n]) => (v.settings as AiSettings)[k as keyof AiSettings] !== n);
  const change = (next: AiSettings | PythonBotSettings, key: string) => {
    if (!v) return;
    if (key === "enabled") return act.toggleBot(v, next.enabled, back);
    if ("scanInterval" in next) return setDraft((d) => ({ ...d, [key]: next[key as keyof AiSettings] }));
    if (key === "aiGuard") return act.setAiGuard(v, !!next.aiGuard);
    const sym = SYMBOLS.find((s) => next.instruments.includes(s) !== v.instruments.includes(s));
    if (sym) act.setBotInstrument(v, sym, next.instruments.includes(sym), back);
  };
  const save = async () => {
    if (!value || !("scanInterval" in value)) return;
    if (await act.saveIntervals(value.scanInterval, value.guardInterval)) setDraft({});
  };
  return (
    <Load name="Pengaturan bot" of={bot === "ai_autopilot" ? ai : bots}>
      {v && value ? (
        <BotSettings
          bot={v.bot}
          value={value}
          status={v.status}
          open={v.open}
          today={v.today}
          {...(v.month ? { month: v.month } : {})}
          {...(v.monthSince ? { monthSince: v.monthSince } : {})}
          {...(v.warning ? { warning: v.warning } : {})}
          {...(lock ? { locked: lock } : {})}
          busy={busy}
          dirty={dirty}
          saving={busy && dirty}
          onChange={change}
          onSave={() => void save()}
          {...(bot === "ai_autopilot" ? {} : { onPause: () => act.pauseBot(v) })}
          onRisk={() => open({ kind: "risk", bot })}
          {...(onClose ? { onClose, onAudit: () => open({ kind: "audit", bot }) } : {})}
        />
      ) : null}
    </Load>
  );
}

const MAX = 12;
/** Log audit bot Python berasal dari audit engine. AI Autopilot memakai siklus analisanya. */
export function AuditRows({ bot }: { bot: BotKey }) {
  const isAi = bot === "ai_autopilot";
  const audit = useAudit(bot, !isAi);
  const ai = useAutopilot();
  const rows = isAi
    ? ai.data
      ? newest(ai.data).map((l) => {
          const d = logDecision(l);
          return { id: l.id, at: l.createdAt, text: d.actions?.join(" ") || d.lines.at(-1)?.text || "Siklus tanpa catatan." };
        })
      : []
    : (audit.data?.items ?? []).map((a) => ({ id: a.id, at: a.createdAt, text: auditText(a) }));
  return (
    <Load name="Log audit" as="lines" of={isAi ? ai : audit}>
      {rows.slice(0, MAX).map((r) => (
        <div key={r.id} className="ly-row ly-audit">
          <span className="num-sm nx-num nx-muted">{clock(r.at)}</span>
          <span className="body">{r.text}</span>
        </div>
      ))}
      {rows.length ? null : <p className="caption nx-muted">Belum ada catatan.</p>}
    </Load>
  );
}

function Notices() {
  const events = useEvents(true);
  const { close } = useUi();
  const list = notices(events.data?.events ?? []);
  return (
    <section className="nx-card" style={{ gap: 4 }}>
      <header className="nx-row">
        <h2 className="heading nx-grow">Notifikasi</h2>
        <IconButton variant="ghost" icon="close" label="Tutup panel" onClick={close} />
      </header>
      <Load name="Notifikasi" as="lines" of={events}>
        {list.map((n) => (
          <div key={n.id} className="ly-row" style={{ display: "grid", gap: 2 }}>
            <div className="nx-row">
              <span className="nx-row nx-grow">
                {n.symbol ? (
                  <>
                    <InstrumentMark symbol={n.symbol} size={20} />
                    <span className="num-sm">{n.symbol}</span>
                  </>
                ) : null}
              </span>
              <span className="caption nx-muted nx-num">{n.time}</span>
            </div>
            <span className="body">{n.text}</span>
            {n.unsent ? <span className="caption nx-down">Tidak terkirim ke WhatsApp</span> : null}
          </div>
        ))}
        {list.length ? null : <p className="caption nx-muted">Belum ada notifikasi.</p>}
      </Load>
    </section>
  );
}

function Confirming({ panel }: { panel: Confirm }) {
  const { leave } = useUi();
  const lock = useOffline();
  const { kind: _k, run, back: _b, ...text } = panel;
  const [busy, setBusy] = useState(false);
  const go = async () => {
    setBusy(true);
    await run();
    leave(panel);
  };
  return (
    <ConfirmSheet
      {...text}
      {...(lock ? { blocked: lock } : {})}
      busy={busy}
      onConfirm={() => void go()}
      onCancel={() => leave(panel)}
    />
  );
}

function CloseSheet({ id }: { id: string }) {
  const { close } = useUi();
  const lock = useLock();
  const act = useActions();
  const [busy, setBusy] = useState(false);
  const live = usePositionViews().find((x) => x.id === id);
  /* Posisi hilang dari daftar sebelum jawaban datang. Isinya ditahan supaya dialog tidak berkedip. */
  const [last, setLast] = useState<PositionView | null>(null);
  const p = live ?? last;
  if (!p) return <Gone />;
  return (
    <ConfirmSheet
      title={`Tutup posisi ${p.symbol}?`}
      body={`Order ditutup di harga pasar. ${
        p.bot === "unknown"
          ? "Pembuat posisi ini tidak diketahui."
          : p.bot === "manual"
            ? "Posisi ini Anda buka sendiri."
            : `Posisi ini dibuka oleh ${BOTS[p.bot].name}.`
      }`}
      facts={[
        { label: "Posisi", value: `${p.side === "buy" ? "Buy" : "Sell"} ${p.lot} lot` },
        { label: "PnL sekarang", value: p.pnl },
      ]}
      confirmLabel="Tutup posisi"
      cancelLabel="Biarkan posisi"
      {...(lock ? { blocked: lock } : {})}
      busy={busy}
      onCancel={close}
      onConfirm={() => {
        setBusy(true);
        setLast(p);
        void act.closePosition(p).then(close);
      }}
    />
  );
}
function Gone() {
  const { close } = useUi();
  return (
    <section className="nx-card">
      <CardHead title="Posisi sudah ditutup" close={close} label="Tutup panel" />
      <p className="body nx-muted">Posisi ini sudah tidak ada di daftar posisi terbuka.</p>
    </section>
  );
}

function Levels({ id }: { id: string }) {
  const { close } = useUi();
  const desk = useDesk();
  const act = useActions();
  const lock = useCondition().orderLock;
  const busy = useBusy().has(slots.position(id));
  const p = usePositionViews().find((x) => x.id === id);
  const [own, setOwn] = useState<{ sl?: string; tp?: string | null }>({});
  if (!p) return <Gone />;
  const { raw } = p;
  const digits = digitsOf(desk, raw.instrument, raw.openPrice);
  const d = p.side === "buy" ? 1 : -1;
  const away = (k: number) => fixed(Number(raw.currentPrice) + k * d * STOP[p.symbol], digits);
  const sl = own.sl ?? raw.stopLoss ?? away(-1);
  const tp = own.tp === undefined ? (raw.takeProfit ?? null) : own.tp;
  const changed = !sameDecimal(sl, raw.stopLoss, digits) || (tp ?? "") !== (raw.takeProfit ?? "");
  const hint = (at: string) =>
    `Hasil bila tersentuh: ${cash(desk, valueAt(desk, { symbol: raw.instrument, side: p.side, entry: raw.openPrice, price: at, volume: raw.volume }))}`;
  const step = { max: 1e7, step: 10 ** -digits * 10, digits };
  const save = async () => {
    if (await act.setLevels(raw, sl, tp, `SL dan TP ${p.symbol} tersimpan.`)) close();
  };
  return (
    <section className="nx-card">
      <CardHead title={`Atur SL dan TP ${p.symbol}`} close={close} label="Tutup panel" />
      <Stepper
        label="Stop Loss"
        value={Number(sl)}
        onChange={(n) => setOwn({ ...own, sl: fixed(n, digits) })}
        hint={hint(sl)}
        {...step}
      />
      {raw.takeProfit ? null : (
        <Switch
          label="Pasang Take Profit"
          hint="Posisi ini belum punya Take Profit."
          checked={tp !== null}
          onChange={(on) => setOwn({ ...own, tp: on ? away(2) : null })}
        />
      )}
      {tp === null ? null : (
        <Stepper
          label="Take Profit"
          value={Number(tp)}
          onChange={(n) => setOwn({ ...own, tp: fixed(n, digits) })}
          hint={hint(tp)}
          {...step}
        />
      )}
      {lock ? <p className="caption nx-muted">{lock}</p> : null}
      <Button size="l" block loading={busy} disabled={!!lock || !changed} onClick={() => void save()}>
        Simpan SL dan TP
      </Button>
    </section>
  );
}

function Stop() {
  const { close } = useUi();
  const lock = useOffline();
  const act = useActions();
  const admin = useAdmin();
  const [doing, setDoing] = useState<"bots" | "all" | null>(null);
  const positions = usePositions().data?.items.length;
  const orders = usePending().length;
  const go = (what: "bots" | "all") => {
    setDoing(what);
    void (what === "bots" ? act.stopBots() : act.killAll()).then(close);
  };
  return (
    <div className="nx-sheet" role="alertdialog" aria-modal="true" aria-label="Hentikan bot">
      <span className="nx-grab" aria-hidden />
      <h2 className="title">Hentikan bot</h2>
      <p className="body nx-muted">
        Hentikan bot saja menjeda semua bot{admin ? " dan mematikan AI Autopilot" : ""}. Posisi tetap terbuka dengan SL dan TP yang sama.
      </p>
      <p className="body nx-muted">
        Tutup semua posisi menjalankan kill switch: semua posisi ditutup di harga pasar termasuk posisi manual, semua pending
        order dibatalkan, {admin ? "bot dan AI Autopilot" : "bot"} mati, lalu trading terkunci sampai Anda membukanya.
      </p>
      <dl className="nx-facts">
        <div>
          <dt className="nx-muted">Posisi terbuka</dt>
          <dd className="nx-num">{positions ?? "-"}</dd>
        </div>
        <div>
          <dt className="nx-muted">Pending order</dt>
          <dd className="nx-num">{orders}</dd>
        </div>
      </dl>
      {lock ? <p className="caption nx-muted">{lock}</p> : null}
      <div style={{ display: "grid", gap: 8 }}>
        <Button size="l" block loading={doing === "bots"} disabled={!!lock || doing === "all"} onClick={() => go("bots")}>
          Hentikan bot saja
        </Button>
        <Button
          size="l"
          block
          variant="danger"
          loading={doing === "all"}
          disabled={!!lock || doing === "bots"}
          onClick={() => go("all")}
        >
          Tutup semua posisi
        </Button>
        <Button size="l" block variant="neutral" onClick={close}>
          Batal
        </Button>
      </div>
    </div>
  );
}

function InstallIos() {
  const { close } = useUi();
  return (
    <section className="nx-card">
      <CardHead title="Pasang aplikasi" close={close} label="Tutup panel" />
      <ol className="body ly-steps">
        <li>Tekan tombol Bagikan di browser.</li>
        <li>Pilih Tambah ke Layar Utama (Add to Home Screen).</li>
        <li>Tekan Tambah, lalu buka Nyxholm dari layar utama.</li>
      </ol>
      <p className="caption nx-muted">Anda perlu login sekali lagi, karena sesinya terpisah dari browser.</p>
    </section>
  );
}

export function Panels() {
  const { panel, close, leave } = useUi();
  if (!panel) return null;
  switch (panel.kind) {
    case "notif":
      return (
        <Dialog label="Notifikasi" onClose={close}>
          <Notices />
        </Dialog>
      );
    case "install":
      return (
        <Dialog label="Pasang aplikasi" onClose={close}>
          <InstallIos />
        </Dialog>
      );
    case "share":
      return (
        <Dialog wide label={panel.of === "portfolio" ? "Bagikan portfolio" : "Bagikan order"} onClose={close}>
          {panel.of === "portfolio" ? (
            <SharePortfolio />
          ) : panel.of === "position" ? (
            <SharePosition id={panel.id} />
          ) : (
            <ShareTrade id={panel.id} />
          )}
        </Dialog>
      );
    case "bot":
      return (
        <Dialog label={`Pengaturan ${BOTS[panel.bot].name}`} onClose={close}>
          <Settings bot={panel.bot} onClose={close} />
        </Dialog>
      );
    case "risk":
      return (
        <Dialog label={`Lot dan risiko ${BOTS[panel.bot].name}`} onClose={close}>
          <BotLimits bot={panel.bot} />
        </Dialog>
      );
    case "limits":
      return (
        <Dialog label="Batas risiko akun" onClose={close}>
          <AccountLimits />
        </Dialog>
      );
    case "audit":
      return (
        <Dialog label={`Log audit ${BOTS[panel.bot].name}`} onClose={close}>
          <section className="nx-card" style={{ gap: 4 }}>
            <CardHead title={`Log audit ${BOTS[panel.bot].name}`} close={close} label="Tutup log audit" />
            <AuditRows bot={panel.bot} />
          </section>
        </Dialog>
      );
    case "close":
      return (
        <Dialog label="Tutup posisi" onClose={close}>
          <CloseSheet id={panel.id} />
        </Dialog>
      );
    case "levels":
      return (
        <Dialog label="Atur SL dan TP" onClose={close}>
          <Levels id={panel.id} />
        </Dialog>
      );
    case "stop":
      return (
        <Dialog label="Hentikan bot" onClose={close}>
          <Stop />
        </Dialog>
      );
    case "confirm":
      return (
        <Dialog key={panel.title} label={panel.title} onClose={() => leave(panel)}>
          <Confirming panel={panel} />
        </Dialog>
      );
  }
}
