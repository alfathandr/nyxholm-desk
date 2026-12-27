"use client";

import { botOf } from "./bot-id";
import { cx, Icon, IconButton, Segmented, Switch } from "./base";
import { botVar, glyph, nf, orderLevels, type OrderLevel } from "./chart-math";
import type {
  BotId,
  ChartBotFilterProps,
  ChartToolbarProps,
  DrawingToolsProps,
  EventRowProps,
  IndicatorListProps,
  OrderLevelsProps,
} from "./types";

/** Rincian semua titik satu order, untuk panel di bawah chart. */
export function OrderLevels({ order, digits = 2 }: OrderLevelsProps) {
  const rows: OrderLevel[] = [
    ...orderLevels(order),
    { key: "entry", price: order.entry, head: "Entry", tone: "flat", v: "--chart-entry" },
  ].sort((a, b) => b.price - a.price);
  return (
    <dl className="nx-levels">
      {rows.map((l) => (
        <div key={l.key} className={cx(l.done && "is-done")}>
          <dt className={cx("label", l.key !== "entry" && `nx-${l.tone}`)}>
            {l.done ? <Icon name="check" size={14} label="Sudah terlewati" /> : null}
            {l.head}
          </dt>
          <dd className="num-sm nx-num">
            {l.est ? "≈ " : ""}
            {nf(l.price, digits)}
          </dd>
          <dd className="num-sm nx-num nx-levels-m">
            {l.locks ? <span className="nx-muted">kunci </span> : null}
            {l.money || ""}
          </dd>
        </div>
      ))}
    </dl>
  );
}

const ORDER: BotId[] = ["ai_autopilot", "mm_hunter", "trend_runner", "custom", "manual"];
/** Bot impor tidak dipunyai semua orang, jadi tombolnya hanya ada bila halamannya memintanya. */
const NO_IMPORTS: BotId[] = ["custom"];
/** Pilih order milik siapa yang tampil di chart. Sekaligus legenda bentuk penanda. */
export function ChartBotFilter({
  value = ORDER,
  onChange = () => {},
  counts = {},
  history,
  onHistory,
  compact,
  hide = NO_IMPORTS,
}: ChartBotFilterProps) {
  return (
    <div className={cx("nx-botfilter", compact && "is-compact")} role="group" aria-label="Tampilkan order di chart">
      {ORDER.filter((b) => !hide.includes(b)).map((b) => {
        const on = value.includes(b);
        return (
          <button
            key={b}
            type="button"
            aria-pressed={on}
            title={botOf(b).name}
            aria-label={compact ? `${botOf(b).name}${counts[b] ? `, ${counts[b]}` : ""}` : undefined}
            className={cx("nx-chip nx-bfchip", on && "is-on", compact && "is-compact")}
            onClick={() => onChange(on ? value.filter((x) => x !== b) : [...value, b])}
          >
            <svg width="14" height="14" viewBox="-8 -8 16 16" aria-hidden>
              <path d={glyph(b, 6)} fill={on ? botVar(b) : "none"} stroke={botVar(b)} strokeWidth="1.5" />
            </svg>
            {compact ? null : botOf(b).name}
            {counts[b] ? <span className="nx-count">{counts[b]}</span> : null}
          </button>
        );
      })}
      {onHistory ? (
        <button
          type="button"
          aria-pressed={!!history}
          aria-label="Riwayat order"
          className={cx("nx-chip nx-bfchip", history && "is-on", compact && "is-compact")}
          onClick={() => onHistory(!history)}
        >
          <Icon name="history" size={16} />
          {compact ? null : "Riwayat"}
        </button>
      ) : null}
    </div>
  );
}

export function ChartToolbar({
  timeframe,
  onTimeframe,
  active = [],
  onTool = () => {},
  indicatorCount,
  readOnly,
  aiPanel,
  hint,
  alarm,
  hide = [],
}: ChartToolbarProps) {
  const all: [string, string][] = [
    ["indicator", "Indikator"],
    ["style", "Tipe chart"],
    ["draw", "Alat gambar"],
    ["plan", "Rencana AI"],
    ...(hint ? [["hint", "Rekomendasi Entry"] as [string, string]] : []),
    ...(alarm ? [["alarm", "Alarm harga"] as [string, string]] : []),
    ["calendar", "Kalender ekonomi"],
    ["save", "Simpan layout"],
    ["camera", "Simpan gambar"],
    ["settings", "Pengaturan chart"],
  ];
  const T = all.filter(([k]) => !readOnly || !["save", "draw", "camera"].includes(k)).filter(([k]) => !hide.includes(k));
  return (
    <div className="nx-toolbar" role="toolbar" aria-label="Alat chart">
      <Segmented
        variant="quiet"
        size="s"
        label="Timeframe"
        options={(["M1", "M5", "M15", "H1", "H4"] as const).map((t) => ({ value: t, label: t }))}
        value={timeframe}
        onChange={onTimeframe}
      />
      <span className="nx-toolfull nx-row">
        {aiPanel ? (
          <IconButton variant="ghost" icon="chat" label="Panel AI" active={active.includes("ai")} onClick={() => onTool("ai")} />
        ) : null}
        <IconButton
          variant="ghost"
          icon="fullscreen"
          label="Layar penuh"
          active={active.includes("fullscreen")}
          onClick={() => onTool("fullscreen")}
        />
      </span>
      <div className="nx-tools">
        {T.map(([k, l]) => (
          <span key={k} className="nx-toolwrap">
            <IconButton
              variant="ghost"
              icon={k === "plan" ? "ai" : k}
              label={l}
              active={active.includes(k)}
              onClick={() => onTool(k)}
            />
            {k === "indicator" && indicatorCount ? (
              <span className="nx-toolcount" aria-hidden>
                {indicatorCount}
              </span>
            ) : null}
          </span>
        ))}
      </div>
    </div>
  );
}

const TOOLS: [string, string][] = [
  ["cursor", "Crosshair"],
  ["hline", "Garis horizontal (S/R)"],
  ["trendline", "Garis tren"],
  ["rect", "Kotak atau zona"],
  ["fib", "Fibonacci retracement"],
  ["ob-bull", "Order block bullish"],
  ["ob-bear", "Order block bearish"],
  ["measure", "Pengukur jarak"],
];
const PROFILE: [string, string] = ["frvp", "Fixed Range Volume Profile"];
export function DrawingTools({
  tool = "cursor",
  onTool = () => {},
  magnet,
  onMagnet,
  onUndo,
  onRedo,
  onClear,
  layout = "horizontal",
  profile,
}: DrawingToolsProps) {
  return (
    <div className={cx("nx-draw", `nx-draw-${layout}`)} role="toolbar" aria-label="Alat gambar">
      {(profile ? [...TOOLS, PROFILE] : TOOLS).map(([k, l]) => (
        <IconButton key={k} variant="ghost" icon={k} label={l} active={k === tool} onClick={() => onTool(k)} />
      ))}
      <span className="nx-sep" aria-hidden />
      <IconButton variant="ghost" icon="magnet" label="Mode magnet ke OHLC" active={!!magnet} onClick={onMagnet} />
      <IconButton variant="ghost" icon="undo" label="Urungkan gambar" onClick={onUndo} />
      <IconButton variant="ghost" icon="redo" label="Ulangi gambar" onClick={onRedo} />
      <IconButton variant="ghost" icon="trash" label="Hapus semua gambar" onClick={onClear} />
    </div>
  );
}

export function IndicatorList({ items, onToggle = () => {}, onEdit }: IndicatorListProps) {
  const g = [...new Set(items.map((i) => i.group))];
  return (
    <section className="nx-card">
      {g.map((x) => (
        <div key={x} className="nx-indgroup">
          <h4 className="caption nx-muted">{x}</h4>
          {items
            .filter((i) => i.group === x)
            .map((i) => (
              <div key={i.id} className="nx-indrow">
                <div className="nx-grow">
                  <Switch label={i.name} hint={i.detail} checked={i.on} onChange={() => onToggle(i.id)} />
                </div>
                {onEdit ? (
                  <IconButton variant="ghost" icon="settings" label={`Atur ${i.name}`} onClick={() => onEdit(i.id)} />
                ) : null}
              </div>
            ))}
        </div>
      ))}
    </section>
  );
}

export function EventRow({ time, currency, title, impact, forecast, previous, eta, detail }: EventRowProps) {
  return (
    <div className="nx-event">
      <span className="num-md nx-num">{time}</span>
      <span className="nx-event-main">
        <span className="label">{title}</span>
        <span className="caption nx-muted nx-num">
          {detail ?? `${currency} · Perkiraan ${forecast} · Sebelumnya ${previous}`}
        </span>
      </span>
      <span className="nx-event-side">
        {impact ? (
          <span
            className={cx(
              "nx-pill",
              impact === "Tinggi" ? "nx-pill-down" : impact === "Sedang" ? "nx-pill-warn" : "nx-pill-idle",
            )}
          >
            {impact}
          </span>
        ) : null}
        {eta ? <span className="caption nx-muted nx-num">{eta}</span> : null}
      </span>
    </div>
  );
}
