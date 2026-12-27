"use client";

import { shortSymbol } from "@/lib/format";
import { botOf } from "./bot-id";
import { useState } from "react";
import { Icon, IconButton, Button, Switch, Stepper, BotBadge, StatusPill, ModeTag, Delta, cx } from "./base";
import type {
  AiSettings,
  PythonBotSettings,
  Symbol4,
  BotCardProps,
  BotRowProps,
  BotSettingsProps,
  BotTileProps,
  ConfirmSheetProps,
  InstrumentChipsProps,
  RiskGuardProps,
} from "./types";

export function BotCard({
  bot,
  mode,
  status,
  statusDetail,
  enabled,
  onToggle,
  pnl,
  tone = "flat",
  trades,
  winRate,
  open,
  instruments = [],
  aiGuard,
  warning,
  onSettings,
  onPause,
  onAudit,
  locked,
}: BotCardProps) {
  const b = botOf(bot);
  return (
    <article className={cx("nx-card nx-bot", !enabled && "is-off")} style={{ "--bot": `var(--bot-${b.v})` }}>
      <header className="nx-bot-head">
        <span className="nx-bot-ic">
          <Icon name={b.icon} size={22} />
        </span>
        <div className="nx-bot-title">
          <h3 className="heading">{b.name}</h3>
          <span className="caption nx-muted">{b.focus}</span>
        </div>
        <Switch
          hideLabel
          label={`${enabled ? "Matikan" : "Nyalakan"} ${b.name}`}
          checked={enabled}
          onChange={onToggle}
          disabled={locked}
        />
      </header>
      <div className="nx-bot-tags">
        <StatusPill status={status} detail={statusDetail} />
        {mode ? <ModeTag mode={mode} /> : null}
        {aiGuard != null ? <AiFlag on={aiGuard} /> : null}
      </div>
      <dl className="nx-bot-kpi">
        <div>
          <dt className="caption nx-muted">PnL hari ini</dt>
          <dd>
            <Delta value={pnl} tone={tone} size="md" icon={false} />
          </dd>
        </div>
        <div>
          <dt className="caption nx-muted">Posisi</dt>
          <dd className="num-md nx-num">{open}</dd>
        </div>
        <div>
          <dt className="caption nx-muted">Trade</dt>
          <dd className="num-md nx-num">{trades}</dd>
        </div>
        <div>
          <dt className="caption nx-muted">Win rate</dt>
          <dd className="num-md nx-num">{winRate}</dd>
        </div>
      </dl>
      {warning ? (
        <p className="nx-note nx-note-warn">
          <Icon name="warning" size={18} />
          <span>{warning}</span>
        </p>
      ) : null}
      <footer className="nx-bot-foot">
        <span className="caption nx-muted nx-bot-ins">{instruments.join(", ")}</span>
        {onPause ? (
          <IconButton
            variant="ghost"
            icon={status === "PAUSED" ? "play" : "pause"}
            label={`${status === "PAUSED" ? "Lanjutkan" : "Jeda"} ${b.name}`}
            onClick={onPause}
            disabled={!enabled || locked}
          />
        ) : null}
        {onAudit ? <IconButton variant="ghost" icon="history" label={`Log audit ${b.name}`} onClick={onAudit} /> : null}
        <IconButton variant="ghost" icon="settings" label={`Pengaturan ${b.name}`} onClick={onSettings} />
      </footer>
    </article>
  );
}

/** Status saklar AI Autopilot di satu bot Python. */
function AiFlag({ on }: { on: boolean }) {
  return (
    <span className={cx("nx-aiflag", on && "is-on")}>
      <Icon name="ai" size={14} />
      {on ? "AI on" : "AI off"}
    </span>
  );
}

/** Versi ringkas untuk Beranda, dua kolom di mobile. Area atas membuka BotSettings, saklar hanya on dan off. */
export function BotTile({
  bot,
  mode,
  instruments = [],
  aiGuard,
  note,
  status,
  statusDetail,
  enabled,
  onToggle,
  pnl,
  tone = "flat",
  onOpen,
  locked,
}: BotTileProps) {
  const b = botOf(bot);
  return (
    <article className="nx-card nx-bottile">
      <button type="button" className="nx-bottile-open" onClick={onOpen}>
        <span className="nx-sr">Buka pengaturan </span>
        <span className="nx-bottile-top">
          <BotBadge bot={bot} />
          <Icon name="right" size={16} />
        </span>
        <Delta value={pnl} tone={tone} size="lg" icon={false} />
        <span className="nx-bottile-info">
          {mode ? <ModeTag mode={mode} /> : null}
          {aiGuard != null ? <AiFlag on={aiGuard} /> : null}
          {note ? <span className="caption nx-muted nx-num">{note}</span> : null}
        </span>
        <span className={cx("caption", instruments.length ? "nx-text" : "nx-warn")}>
          {instruments.length ? instruments.map(shortSymbol).join(", ") : "Pilih instrumen"}
        </span>
      </button>
      <div className="nx-cardhead">
        <StatusPill status={status} detail={statusDetail} />
        <Switch
          hideLabel
          label={`${enabled ? "Matikan" : "Nyalakan"} ${b.name}`}
          checked={enabled}
          onChange={onToggle}
          disabled={locked}
        />
      </div>
    </article>
  );
}

/** Baris bot satu lebar panel, untuk panel kanan di desktop. */
export function BotRow({
  bot,
  mode,
  instruments = [],
  aiGuard,
  note,
  status,
  statusDetail,
  enabled,
  onToggle,
  pnl,
  tone = "flat",
  onOpen,
  locked,
}: BotRowProps) {
  const b = botOf(bot);
  return (
    <article className="nx-botrow">
      <div className="nx-botrow-top">
        <span className="nx-grow">
          <BotBadge bot={bot} />
        </span>
        <Delta value={pnl} tone={tone} size="md" icon={false} />
      </div>
      <div className="nx-botrow-tags">
        {mode ? <ModeTag mode={mode} /> : null}
        {aiGuard != null ? <AiFlag on={aiGuard} /> : null}
        {note ? <span className="caption nx-muted nx-num">{note}</span> : null}
        <span className={cx("caption", instruments.length ? "nx-muted" : "nx-warn")}>
          {instruments.length ? instruments.map(shortSymbol).join(", ") : "Pilih instrumen"}
        </span>
      </div>
      <div className="nx-botrow-foot">
        <span className="nx-grow">
          <StatusPill status={status} detail={statusDetail} />
        </span>
        <IconButton variant="ghost" icon="settings" label={`Pengaturan ${b.name}`} onClick={onOpen} />
        <Switch
          hideLabel
          label={`${enabled ? "Matikan" : "Nyalakan"} ${b.name}`}
          checked={enabled}
          onChange={onToggle}
          disabled={locked}
        />
      </div>
    </article>
  );
}

/** Isi komponen desain. Aplikasi mengirim daftarnya sendiri lewat `options` atau `choices`. */
const ALL: Symbol4[] = ["XAUUSD", "BTCUSD", "ETHUSD", "EURUSD"];
export function InstrumentChips({ value, onChange = () => {}, options = ALL, label = "Instrumen" }: InstrumentChipsProps) {
  return (
    <div className="nx-field" role="group" aria-label={label}>
      <span className="label">{label}</span>
      <div className="nx-chips">
        {options.map((s) => {
          const on = value.includes(s);
          return (
            <button
              key={s}
              type="button"
              aria-pressed={on}
              className={cx("nx-chip", on && "is-active")}
              onClick={() => onChange(on ? value.filter((x) => x !== s) : [...value, s])}
            >
              {on ? <Icon name="check" size={16} /> : null}
              {s}
            </button>
          );
        })}
      </div>
    </div>
  );
}

function Period({ title, items, foot }: { title: string; items: NonNullable<BotSettingsProps["today"]>; foot?: string | null }) {
  return (
    <div className="nx-period">
      <h4 className="label">{title}</h4>
      <dl>
        {items.map((x) => (
          <div key={x.label}>
            <dt className="caption nx-muted">{x.label}</dt>
            <dd className={cx("num-md nx-num", x.tone && x.tone !== "flat" && `nx-${x.tone}`)}>{x.value}</dd>
          </div>
        ))}
      </dl>
      {foot ? <span className="caption nx-muted">{foot}</span> : null}
    </div>
  );
}

/** Panel satu bot, dibuka dari panah di BotTile atau tombol pengaturan di BotCard. Semua saklar langsung berlaku. Hanya interval AI yang perlu disimpan. */
export function BotSettings({
  bot,
  value,
  choices = ALL,
  onChange = () => {},
  onSave,
  saving,
  dirty = true,
  status,
  statusDetail,
  open = 0,
  today,
  month,
  monthSince,
  warning,
  locked,
  busy,
  onPause,
  onAudit,
  onRisk,
  onSchedule,
  onNews,
  onReplay,
  schedule,
  onRules,
  onClose,
}: BotSettingsProps) {
  const b = botOf(bot),
    ai = bot === "ai_autopilot";
  const v = value as AiSettings & PythonBotSettings;
  const set = (k: string) => (next: unknown) => onChange({ ...value, [k]: next } as typeof value, k);
  const ins = v.instruments || [];
  const off = !!locked || !!busy;
  return (
    <section className="nx-card nx-settings" aria-label={`Pengaturan ${b.name}`} style={{ "--bot": `var(--bot-${b.v})` }}>
      <header className="nx-bot-head">
        <span className="nx-bot-ic">
          <Icon name={b.icon} size={22} />
        </span>
        <div className="nx-bot-title">
          <h3 className="heading">{b.name}</h3>
          {status ? (
            <span className="nx-row">
              <StatusPill status={status} detail={statusDetail} />
            </span>
          ) : (
            <span className="caption nx-muted">{b.focus}</span>
          )}
        </div>
        <Switch
          hideLabel
          label={`${value.enabled ? "Matikan" : "Nyalakan"} ${b.name}`}
          checked={value.enabled}
          onChange={set("enabled")}
          disabled={off}
        />
        {onClose ? <IconButton icon="close" label="Tutup panel" onClick={onClose} /> : null}
      </header>
      {warning ? (
        <p className="nx-note nx-note-warn">
          <Icon name="warning" size={18} />
          <span>{warning}</span>
        </p>
      ) : null}
      {locked ? <p className="caption nx-muted">{locked}</p> : null}
      {ai ? (
        <>
          <Stepper
            label="Entry Scan Interval"
            unit="detik"
            min={10}
            max={3600}
            step={10}
            value={v.scanInterval}
            onChange={set("scanInterval")}
            hint="Dipakai saat tidak ada posisi. Rentang 10 sampai 3600."
            disabled={off}
          />
          <Stepper
            label="Active Position Guard"
            unit="detik"
            min={10}
            max={300}
            step={5}
            value={v.guardInterval}
            onChange={set("guardInterval")}
            hint="Dipakai saat ada posisi terbuka (scalping). Rentang 10 sampai 300."
            disabled={off}
          />
          <Button block loading={saving} disabled={!dirty || off} onClick={onSave}>
            Simpan interval
          </Button>
        </>
      ) : (
        <>
          <div className="nx-field" role="group" aria-label="Instrumen aktif">
            <span className="label">Instrumen aktif</span>
            <div className="nx-insgrid">
              {choices.map((s) => {
                const on = ins.includes(s);
                return (
                  <div key={s} className={cx("nx-ins", on && "is-on")}>
                    <span className="num-sm">{s}</span>
                    <Switch
                      hideLabel
                      label={`${b.name} di ${s}`}
                      checked={on}
                      disabled={off}
                      onChange={() =>
                        set("instruments")(on ? ins.filter((x) => x !== s) : choices.filter((x) => x === s || ins.includes(x)))
                      }
                    />
                  </div>
                );
              })}
            </div>
            {ins.length === 0 ? (
              <span className="caption nx-warn">
                <Icon name="warning" size={14} /> Pilih minimal satu instrumen agar bot bisa berjalan.
              </span>
            ) : null}
          </div>
          {v.aiGuard === undefined ? null : (
            <Switch
              label="AI Autopilot"
              hint={
                !v.aiGuard
                  ? "Mati. Bot mengelola posisinya sendiri."
                  : open
                    ? `Mengawal ${open} posisi bot ini. AI tidak membuka order baru.`
                    : "Aktif. Belum ada posisi terbuka."
              }
              checked={v.aiGuard}
              onChange={set("aiGuard")}
              disabled={off}
            />
          )}
        </>
      )}
      {onRisk ? (
        <Button variant="neutral" block icon="shield" onClick={onRisk}>
          Lot dan risiko
        </Button>
      ) : null}
      {onSchedule ? (
        <div className="nx-field">
          <Button variant="neutral" block icon="cooldown" onClick={onSchedule}>
            Jadwal
          </Button>
          <span className="caption nx-muted">{schedule ? `Aktif ${schedule}` : "Belum memakai jadwal."}</span>
        </div>
      ) : null}
      {onNews ? (
        <Button variant="neutral" block icon="calendar" onClick={onNews}>
          Jeda berita
        </Button>
      ) : null}
      {onReplay ? (
        <Button variant="neutral" block icon="history" onClick={onReplay}>
          Uji di data lampau
        </Button>
      ) : null}
      {onRules ? (
        <Button variant="neutral" block onClick={onRules}>
          Aturan bot
        </Button>
      ) : null}
      {today || month ? (
        <div className="nx-periods">
          {today ? <Period title="Hari ini" items={today} /> : null}
          {month ? <Period title="Bulan ini" items={month} foot={monthSince ? `Sejak ${monthSince}` : null} /> : null}
        </div>
      ) : null}
      {onPause || onAudit ? (
        <div className="nx-setact">
          {onPause ? (
            <Button
              variant="neutral"
              icon={status === "PAUSED" ? "play" : "pause"}
              disabled={!value.enabled || off}
              onClick={onPause}
            >
              {status === "PAUSED" ? "Lanjut" : "Jeda"}
            </Button>
          ) : null}
          {onAudit ? (
            <Button variant="neutral" icon="history" onClick={onAudit}>
              Audit
            </Button>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

export function ConfirmSheet({
  title,
  body,
  facts = [],
  confirmLabel,
  cancelLabel = "Batal",
  danger = true,
  acknowledge,
  onConfirm,
  onCancel,
  busy,
  blocked,
  children,
}: ConfirmSheetProps) {
  const [ok, setOk] = useState(!acknowledge);
  return (
    <div className="nx-sheet" role="alertdialog" aria-modal="true" aria-label={title}>
      <span className="nx-grab" aria-hidden />
      <h2 className="title">{title}</h2>
      <p className="body nx-muted">{body}</p>
      {facts.length ? (
        <dl className="nx-facts">
          {facts.map((f) => (
            <div key={f.label}>
              <dt className="nx-muted">{f.label}</dt>
              <dd className="nx-num">{f.value}</dd>
            </div>
          ))}
        </dl>
      ) : null}
      {children}
      {acknowledge ? (
        <label className="nx-ack">
          <input type="checkbox" checked={ok} onChange={(e) => setOk(e.target.checked)} />
          <span>{acknowledge}</span>
        </label>
      ) : null}
      {blocked ? <p className="caption nx-muted">{blocked}</p> : null}
      <div className="nx-sheet-act">
        <Button size="l" variant="neutral" onClick={onCancel}>
          {cancelLabel}
        </Button>
        <Button size="l" variant={danger ? "danger" : "primary"} disabled={!ok || !!blocked} loading={busy} onClick={onConfirm}>
          {confirmLabel}
        </Button>
      </div>
    </div>
  );
}

export function RiskGuard({ items, killActive, onKill, onEdit, locked, note }: RiskGuardProps) {
  return (
    <section className="nx-card">
      <header className="nx-cardhead">
        <h3 className="heading nx-row">
          <Icon name={killActive ? "shield-off" : "shield"} />
          Risk Guard
        </h3>
        {killActive ? (
          <span className="nx-pill nx-pill-down">
            <Icon name="halt" size={14} />
            Kill switch aktif
          </span>
        ) : items.some((i) => i.pct >= 100) ? (
          <span className="nx-pill nx-pill-warn">
            <Icon name="warning" size={14} />
            Batas tercapai
          </span>
        ) : (
          <span className="nx-pill nx-pill-up">
            <Icon name="check" size={14} />
            Aman
          </span>
        )}
      </header>
      {items.map((i) => {
        const t = i.pct >= 90 ? "down" : i.pct >= 70 ? "warn" : "ok";
        return (
          <div key={i.label} className="nx-meter">
            <div className="nx-meter-top">
              <span className="label">{i.label}</span>
              <span className={cx("num-sm nx-num", t !== "ok" && `nx-${t}`)}>
                {i.used} / {i.limit}
              </span>
            </div>
            <div
              className="nx-track"
              role="meter"
              aria-label={i.label}
              aria-valuenow={i.pct}
              aria-valuemin={0}
              aria-valuemax={100}
            >
              <span className={`nx-fill-${t}`} style={{ width: `${Math.min(100, i.pct)}%` }} />
            </div>
          </div>
        );
      })}
      {onEdit ? (
        <Button variant="neutral" block onClick={onEdit}>
          Ubah batas akun
        </Button>
      ) : null}
      <Button
        variant={killActive ? "neutral" : "danger"}
        icon={killActive ? "play" : "halt"}
        block
        onClick={onKill}
        disabled={locked}
      >
        {killActive ? "Buka kunci trading" : "Hentikan semua bot"}
      </Button>
      {note ? <p className="caption nx-muted">{note}</p> : null}
    </section>
  );
}
