"use client";

import { botOf, isCustom } from "@/components/ui/bot-id";
import { cx } from "@/components/ui/base";
import { useState } from "react";
import { BotSettings, Button, ConfirmSheet, IconButton, InstrumentMark, Stepper, Switch } from "@/components/ui";
import type { AiSettings, PythonBotSettings, Symbol4 } from "@/components/ui/types";
import type { TradingScaleOut } from "@/lib/api/types/trading";
import { fixed, sameDecimal } from "@/lib/decimal";
import { notices, type BotKey } from "@/lib/desk/account";
import { useBusy } from "@/lib/desk/act";
import { auditText, logDecision, newest } from "@/lib/desk/ai";
import { partialLot } from "@/lib/desk/alarms";
import { cash, digitsOf, specOf, STOP, SYMBOLS, valueAt } from "@/lib/desk/base";
import { useAudit, useAutopilot, useBots, useConditions, useDesk, useEvents, usePositions } from "@/lib/desk/data";
import type { PositionView } from "@/lib/desk/orders";
import { useBotViews, useCondition, useLock, useOffline, usePending, usePositionViews } from "@/lib/desk/views";
import { clock, lot, toNumber } from "@/lib/format";
import { useAdmin } from "@/lib/session";
import dynamic from "next/dynamic";
import { slots, useActions } from "./actions";
import { CardHead, Dialog, Load } from "./parts";
import { useUi, type Confirm } from "./ui-state";

const BotRules = dynamic(() => import("./custom-bots").then((m) => m.BotRules));
const ImportBot = dynamic(() => import("./custom-bots").then((m) => m.ImportBot));
const AccountLimits = dynamic(() => import("./limits").then((m) => m.AccountLimits));
const BotLimits = dynamic(() => import("./limits").then((m) => m.BotLimits));
const BotNews = dynamic(() => import("./news").then((m) => m.BotNews));
const Replay = dynamic(() => import("./replay").then((m) => m.Replay));
const BotSchedule = dynamic(() => import("./schedule").then((m) => m.BotSchedule));
const SharePortfolio = dynamic(() => import("./share").then((m) => m.SharePortfolio));
const SharePosition = dynamic(() => import("./share").then((m) => m.SharePosition));
const ShareTrade = dynamic(() => import("./share").then((m) => m.ShareTrade));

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
          choices={SYMBOLS}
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
          onSchedule={() => open({ kind: "schedule", bot })}
          {...(bot === "ai_autopilot" ? {} : { onNews: () => open({ kind: "news", bot }), onReplay: () => open({ kind: "replay", bot }) })}
          {...(v.schedule ? { schedule: v.schedule } : {})}
          {...(isCustom(bot) ? { onRules: () => open({ kind: "rules", bot }) } : {})}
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

const CLOSE_PRESETS = [25, 50, 75, 100] as const;
const SCALE_PRESETS = [25, 50, 75] as const;

function CloseSheet({ id }: { id: string }) {
  const { close } = useUi();
  const lock = useLock();
  const act = useActions();
  const [busy, setBusy] = useState(false);
  const all = usePositionViews();
  const desk = useDesk();
  const [part, setPart] = useState<number | null>(null);
  const live = all.find((x) => x.id === id);
  /* Posisi hilang dari daftar sebelum jawaban datang. Isinya ditahan supaya dialog tidak berkedip. */
  const [last, setLast] = useState<PositionView | null>(null);
  const p = live ?? last;
  if (!p) return <Gone />;
  const spec = specOf(desk, p.symbol);
  const [full, min, lotStep] = [Number(p.raw.volume), spec?.volumeMin ?? 0.01, spec?.volumeStep ?? 0.01];
  const size = part ?? full;
  const some = size < full - 1e-9;
  const rawFloating = toNumber(p.raw.floatingPnl);
  const estClosePnl = rawFloating !== null && full > 0 ? (rawFloating * size) / full : null;
  const against = all.filter((x) => x.symbol === p.symbol && x.side !== p.side);
  const run = (task: Promise<unknown>) => {
    setBusy(true);
    setLast(p);
    void task.then(close);
  };
  return (
    <ConfirmSheet
      title={`Tutup posisi ${p.symbol}?`}
      body={`Order ditutup di harga pasar. ${
        p.bot === "unknown"
          ? "Pembuat posisi ini tidak diketahui."
          : p.bot === "manual"
            ? "Posisi ini Anda buka sendiri."
            : `Posisi ini dibuka oleh ${botOf(p.bot).name}.`
      }`}
      facts={[
        { label: "Posisi", value: `${p.side === "buy" ? "Buy" : "Sell"} ${p.lot} lot` },
        { label: "PnL sekarang", value: p.pnl },
      ]}
      confirmLabel={some ? `Tutup ${lot(size)} lot` : "Tutup posisi"}
      cancelLabel="Biarkan posisi"
      {...(lock ? { blocked: lock } : {})}
      busy={busy}
      onCancel={close}
      onConfirm={() => run(act.closePosition(p, some ? fixed(size, 2) : undefined))}
    >
      {full > min ? (
        <>
          <div className="nx-presets" role="group" aria-label="Pilihan cepat tutup parsial">
            {CLOSE_PRESETS.map((pct) => {
              const v = partialLot(full, pct, { min, step: lotStep });
              const active = pct === 100 ? !some : Math.abs(size - v) < 1e-6 && some;
              return (
                <button
                  key={pct}
                  type="button"
                  className={cx("nx-chip", active && "is-active")}
                  aria-pressed={active}
                  disabled={busy}
                  onClick={() => setPart(pct === 100 ? null : v)}
                >
                  {pct}%
                </button>
              );
            })}
          </div>
          <Stepper
            label="Lot yang ditutup"
            value={size}
            onChange={setPart}
            min={min}
            max={full}
            step={lotStep}
            digits={2}
            {...(some
              ? {
                  hint: `Sisa ${lot(full - size)} lot tetap terbuka.${estClosePnl !== null ? ` Perkiraan tutup ${cash(desk, estClosePnl)}.` : ""}`,
                }
              : {})}
            disabled={busy}
          />
        </>
      ) : null}
      {against.map((x) => (
        <Button key={x.id} variant="neutral" block disabled={!!lock || busy} onClick={() => run(act.closeBy(p, x))}>
          Close By {x.side === "buy" ? "Buy" : "Sell"} {x.lot} lot di {x.entry}
        </Button>
      ))}
    </ConfirmSheet>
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
  const [own, setOwn] = useState<{
    sl?: string | null;
    tp?: string | null;
    trail?: string | null;
    scale?: TradingScaleOut | null;
  }>({});
  if (!p) return <Gone />;
  const { raw } = p;
  const mine = p.bot === "manual" || p.bot === "unknown";
  const digits = digitsOf(desk, raw.instrument, raw.openPrice);
  const spec = specOf(desk, p.symbol);
  const [full, min, lotStep] = [Number(raw.volume), spec?.volumeMin ?? 0.01, spec?.volumeStep ?? 0.01];
  const canSplit = mine && full >= min * 2 - 1e-9;
  const maxPart = Math.max(min, Math.floor((full - min + 1e-9) / lotStep) * lotStep);
  const d = p.side === "buy" ? 1 : -1;
  const away = (k: number) => fixed(Number(raw.currentPrice) + k * d * STOP[p.symbol], digits);
  const sl = own.sl === undefined ? (raw.stopLoss ?? (mine ? null : away(-1))) : own.sl;
  const tp = own.tp === undefined ? (raw.takeProfit ?? null) : own.tp;
  const trail = own.trail === undefined ? (raw.trailingDistance ?? null) : own.trail;
  const scale = own.scale === undefined ? (raw.scaleOut ?? null) : own.scale;
  const moved = !sameDecimal(sl, raw.stopLoss, digits) || !sameDecimal(tp, raw.takeProfit, digits);
  const trailed = !sameDecimal(trail, raw.trailingDistance, digits);
  const sameScale = (a: TradingScaleOut | null, b: TradingScaleOut | null) =>
    !a && !b
      ? true
      : !!a &&
        !!b &&
        sameDecimal(a.targetPrice, b.targetPrice, digits) &&
        sameDecimal(a.closeVolume, b.closeVolume, 2) &&
        a.moveSlToBe === b.moveSlToBe;
  const scaled = !sameScale(scale, raw.scaleOut ?? null);
  const hint = (at: string, vol: string = raw.volume) =>
    `Hasil bila tersentuh: ${cash(desk, valueAt(desk, { symbol: raw.instrument, side: p.side, entry: raw.openPrice, price: at, volume: vol }))}`;
  const defaultScale = (): TradingScaleOut => {
    if (raw.scaleOut) return raw.scaleOut;
    const cur = Number(raw.currentPrice);
    const entry = Number(raw.openPrice);
    const base = p.side === "buy" ? Math.max(cur, entry) : Math.min(cur, entry);
    const targetPrice =
      tp && (Number(tp) - base) * d > 10 ** -digits * 2
        ? fixed((base + Number(tp)) / 2, digits)
        : fixed(base + d * STOP[p.symbol], digits);
    const half = Math.min(maxPart, partialLot(full, 50, { min, step: lotStep }));
    return { targetPrice, closeVolume: fixed(half, 2), moveSlToBe: true };
  };
  const step = { max: 1e7, step: 10 ** -digits * 10, digits };
  const save = async () => {
    if (moved && !(await act.setLevels(raw, sl, tp, `SL dan TP ${p.symbol} tersimpan.`))) return;
    if (trailed && !(await act.setTrailing(raw, trail))) return;
    if (scaled && !(await act.setScaleOut(raw, scale))) return;
    close();
  };
  return (
    <section className="nx-card">
      <CardHead title={`Atur SL dan TP ${p.symbol}`} close={close} label="Tutup panel" />
      {mine ? (
        <Switch label="Pasang Stop Loss" checked={sl !== null} onChange={(on) => setOwn({ ...own, sl: on ? (raw.stopLoss ?? away(-1)) : null })} />
      ) : null}
      {sl === null ? null : (
        <Stepper
          label="Stop Loss"
          value={Number(sl)}
          onChange={(n) => setOwn({ ...own, sl: fixed(n, digits) })}
          hint={hint(sl)}
          {...step}
        />
      )}
      <Switch label="Pasang Take Profit" checked={tp !== null} onChange={(on) => setOwn({ ...own, tp: on ? (raw.takeProfit ?? away(2)) : null })} />
      {tp === null ? null : (
        <Stepper
          label="Take Profit"
          value={Number(tp)}
          onChange={(n) => setOwn({ ...own, tp: fixed(n, digits) })}
          hint={hint(tp)}
          {...step}
        />
      )}
      {mine ? (
        <>
          <Switch
            label="Trailing Stop"
            hint="Dijalankan server aplikasi ini, bukan Exness. Berhenti bergerak bila servernya mati."
            checked={trail !== null}
            onChange={(on) => setOwn({ ...own, trail: on ? (raw.trailingDistance ?? fixed(STOP[p.symbol], digits)) : null })}
          />
          {trail === null ? null : (
            <Stepper
              label="Jarak Trailing Stop"
              value={Number(trail)}
              onChange={(n) => setOwn({ ...own, trail: fixed(n, digits) })}
              hint="Mulai setelah untung sejauh ini. Stop Loss lalu mengikuti harga dan tidak pernah mundur."
              min={10 ** -digits}
              {...step}
            />
          )}
        </>
      ) : null}
      {canSplit ? (
        <>
          <Switch
            label="Ambil profit parsial (TP1)"
            hint="Dijalankan server aplikasi ini, bukan Exness. Berhenti bila servernya mati."
            checked={scale !== null}
            onChange={(on) => setOwn({ ...own, scale: on ? defaultScale() : null })}
          />
          {scale === null ? null : (
            <>
              <Stepper
                label="Harga TP1"
                value={Number(scale.targetPrice)}
                onChange={(n) => setOwn({ ...own, scale: { ...scale, targetPrice: fixed(n, digits) } })}
                hint={hint(scale.targetPrice, scale.closeVolume)}
                {...step}
              />
              <div
                className="nx-presets"
                style={{ gridTemplateColumns: "repeat(3, minmax(0, 1fr))" }}
                role="group"
                aria-label="Pilihan cepat lot TP1"
              >
                {SCALE_PRESETS.map((pct) => {
                  const v = Math.min(maxPart, partialLot(full, pct, { min, step: lotStep }));
                  const active = Math.abs(Number(scale.closeVolume) - v) < 1e-6;
                  return (
                    <button
                      key={pct}
                      type="button"
                      className={cx("nx-chip", active && "is-active")}
                      aria-pressed={active}
                      onClick={() => setOwn({ ...own, scale: { ...scale, closeVolume: fixed(v, 2) } })}
                    >
                      {pct}%
                    </button>
                  );
                })}
              </div>
              <Stepper
                label="Lot yang ditutup di TP1"
                value={Number(scale.closeVolume)}
                onChange={(n) => setOwn({ ...own, scale: { ...scale, closeVolume: fixed(Math.min(maxPart, Math.max(min, n)), 2) } })}
                min={min}
                max={maxPart}
                step={lotStep}
                digits={2}
                hint={`Sisa ${lot(Math.max(0, full - Number(scale.closeVolume)))} lot tetap terbuka sampai TP utama atau ditutup manual.`}
              />
              <Switch
                label="Pindahkan SL ke entry setelah TP1 kena"
                checked={scale.moveSlToBe}
                onChange={(on) => setOwn({ ...own, scale: { ...scale, moveSlToBe: on } })}
              />
            </>
          )}
        </>
      ) : null}
      {lock ? <p className="caption nx-muted">{lock}</p> : null}
      <Button size="l" block loading={busy} disabled={!!lock || !(moved || trailed || scaled)} onClick={() => void save()}>
        Simpan
      </Button>
    </section>
  );
}

/** Harga tunggu, SL, dan TP satu pending order. */
function EditOrder({ id }: { id: string }) {
  const { close } = useUi();
  const desk = useDesk();
  const act = useActions();
  const lock = useCondition().orderLock;
  const busy = useBusy().has(slots.pending(id));
  const o = usePending().find((x) => x.id === id);
  const [own, setOwn] = useState<{ price?: string; sl?: string | null; tp?: string | null }>({});
  if (!o || o.price === null)
    return (
      <section className="nx-card">
        <CardHead title="Order sudah selesai" close={close} label="Tutup panel" />
        <p className="body nx-muted">Order ini sudah tidak ada di daftar order yang menunggu.</p>
      </section>
    );
  const { raw } = o;
  const digits = digitsOf(desk, raw.instrument, raw.price);
  const at = own.price ?? raw.price!;
  const d = raw.side === "sell" ? -1 : 1;
  const away = (k: number) => fixed(Number(at) + k * d * STOP[o.symbol], digits);
  const sl = own.sl === undefined ? (raw.stopLoss ?? null) : own.sl;
  const tp = own.tp === undefined ? (raw.takeProfit ?? null) : own.tp;
  const changed =
    !sameDecimal(at, raw.price, digits) || !sameDecimal(sl, raw.stopLoss, digits) || !sameDecimal(tp, raw.takeProfit, digits);
  const step = { max: 1e7, step: 10 ** -digits * 10, digits };
  const save = async () => {
    if (await act.editOrder(raw, { price: at, stopLoss: sl, takeProfit: tp })) close();
  };
  return (
    <section className="nx-card">
      <CardHead title={`Ubah order ${o.symbol}`} close={close} label="Tutup panel" />
      <p className="body nx-muted nx-num">{o.text}</p>
      <Stepper label="Harga order" value={Number(at)} onChange={(n) => setOwn({ ...own, price: fixed(n, digits) })} {...step} />
      <Switch label="Pasang Stop Loss" checked={sl !== null} onChange={(on) => setOwn({ ...own, sl: on ? (raw.stopLoss ?? away(-1)) : null })} />
      {sl === null ? null : (
        <Stepper label="Stop Loss" value={Number(sl)} onChange={(n) => setOwn({ ...own, sl: fixed(n, digits) })} {...step} />
      )}
      <Switch label="Pasang Take Profit" checked={tp !== null} onChange={(on) => setOwn({ ...own, tp: on ? (raw.takeProfit ?? away(2)) : null })} />
      {tp === null ? null : (
        <Stepper label="Take Profit" value={Number(tp)} onChange={(n) => setOwn({ ...own, tp: fixed(n, digits) })} {...step} />
      )}
      {lock ? <p className="caption nx-muted">{lock}</p> : null}
      <Button size="l" block loading={busy} disabled={!!lock || !changed} onClick={() => void save()}>
        Simpan
      </Button>
    </section>
  );
}

const EXEC: Record<string, string> = { INSTANT: "Instant", MARKET: "Market" };
/** Syarat instrumen dari Exness. Baris yang tidak dikirim broker tidak ditampilkan. */
function Conditions({ sym }: { sym: Symbol4 }) {
  const { close } = useUi();
  const q = useConditions(sym);
  const c = q.data;
  const pay = c?.commission as { commission_type?: string; commission_value?: { amount?: string; currency?: string } } | null | undefined;
  const PER: Record<string, string> = {
    per_lot_per_side: "per lot per sisi",
    per_lot_per_trade: "per lot per trade",
    per_million_usd: "per juta USD",
  };
  const rows: [string, string | number | null | undefined][] = [
    ["Simbol broker", c?.symbol],
    ["Ukuran kontrak", c?.contractSize],
    ["Lot minimal", c?.volumeMin],
    ["Lot maksimal", c?.volumeMax],
    ["Kelipatan lot", c?.volumeStep],
    ["Swap Buy", c?.swapLong],
    ["Swap Sell", c?.swapShort],
    [
      "Komisi",
      pay?.commission_value?.amount
        ? `${pay.commission_value.amount} ${pay.commission_value.currency ?? ""} ${PER[pay.commission_type ?? ""] ?? ""}`.trim()
        : null,
    ],
    ["Tipe eksekusi", EXEC[c?.execMode?.toUpperCase() ?? ""]],
    ["Persen margin", c?.marginPercent],
    ["Mata uang margin", c?.marginCurrency],
  ];
  return (
    <section className="nx-card">
      <CardHead title={`Syarat ${sym}`} close={close} label="Tutup panel" />
      <Load name="Syarat instrumen" as="lines" of={q}>
        {c?.description ? <p className="body nx-muted">{c.description}</p> : null}
        <dl className="nx-facts">
          {rows.map(([k, v]) =>
            v === null || v === undefined || v === "" ? null : (
              <div key={k}>
                <dt className="nx-muted">{k}</dt>
                <dd className="nx-num">{v}</dd>
              </div>
            ),
          )}
        </dl>
        {c?.higherMarginNow ? <p className="label nx-warn">Margin sedang dinaikkan Exness.</p> : null}
        {(c?.higherMarginPeriods ?? []).map((h) => (
          <p key={h.startsAt} className="caption nx-muted nx-num">
            Margin tinggi {day(h.startsAt)} sampai {day(h.endsAt)}
            {h.leverage ? `, leverage 1:${h.leverage}` : ""}
          </p>
        ))}
      </Load>
    </section>
  );
}
const DAY = new Intl.DateTimeFormat("id-ID", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "Asia/Jakarta" });
const day = (iso: string) => `${DAY.format(new Date(iso))} WIB`;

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
        <Dialog label={`Pengaturan ${botOf(panel.bot).name}`} onClose={close}>
          <Settings bot={panel.bot} onClose={close} />
        </Dialog>
      );
    case "risk":
      return (
        <Dialog label={`Lot dan risiko ${botOf(panel.bot).name}`} onClose={close}>
          <BotLimits bot={panel.bot} />
        </Dialog>
      );
    case "schedule":
      return (
        <Dialog label={`Jadwal ${botOf(panel.bot).name}`} onClose={close}>
          <BotSchedule bot={panel.bot} />
        </Dialog>
      );
    case "news":
      return (
        <Dialog label={`Jeda berita ${botOf(panel.bot).name}`} onClose={close}>
          <BotNews bot={panel.bot} />
        </Dialog>
      );
    case "replay":
      return (
        <Dialog label={`Uji data lampau ${botOf(panel.bot).name}`} onClose={close}>
          <Replay bot={panel.bot} />
        </Dialog>
      );
    case "import":
      return (
        <Dialog label={panel.bot ? "Ganti aturan bot" : "Impor bot JSON"} onClose={close}>
          <ImportBot bot={panel.bot} />
        </Dialog>
      );
    case "rules":
      return (
        <Dialog label={`Aturan ${botOf(panel.bot).name}`} onClose={close}>
          <BotRules bot={panel.bot} />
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
        <Dialog label={`Log audit ${botOf(panel.bot).name}`} onClose={close}>
          <section className="nx-card" style={{ gap: 4 }}>
            <CardHead title={`Log audit ${botOf(panel.bot).name}`} close={close} label="Tutup log audit" />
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
    case "order":
      return (
        <Dialog label="Ubah order" onClose={close}>
          <EditOrder id={panel.id} />
        </Dialog>
      );
    case "conditions":
      return (
        <Dialog label="Syarat instrumen" onClose={close}>
          <Conditions sym={panel.sym} />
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
