"use client";

import { useId, useState, useRef, useLayoutEffect, type KeyboardEvent, type RefObject } from "react";
import {
  IconAlignLeft2,
  IconBulb,
  IconHelpCircle,
  IconHome,
  IconList,
  IconChartCandleFilled,
  IconRobot,
  IconMessage2,
  IconBell,
  IconSettings,
  IconEye,
  IconEyeOff,
  IconChevronDown,
  IconChevronRight,
  IconCheck,
  IconMinus,
  IconPlus,
  IconSearch,
  IconX,
  IconAlertTriangle,
  IconTrendingUp,
  IconTrendingDown,
  IconSparkles,
  IconCrosshair,
  IconBolt,
  IconRoute,
  IconHandClick,
  IconRadar2,
  IconClockPause,
  IconPlayerPause,
  IconPlayerPlay,
  IconPower,
  IconHandStop,
  IconTargetArrow,
  IconMathFunction,
  IconPencil,
  IconCamera,
  IconMaximize,
  IconDeviceFloppy,
  IconPointer,
  IconLine,
  IconSquare,
  IconArrowBackUp,
  IconArrowForwardUp,
  IconMagnet,
  IconTrash,
  IconRuler2,
  IconSeparatorHorizontal,
  IconArrowUp,
  IconRefresh,
  IconShieldCheck,
  IconShieldX,
  IconCurrencyBitcoin,
  IconCurrencyEthereum,
  IconCurrencyEuro,
  IconStack2,
  IconPlugConnected,
  IconPlugConnectedX,
  IconBriefcase,
  IconHistory,
  IconCalendarEvent,
  IconLock,
  IconLayersSubtract,
  IconBoxAlignTop,
  IconBoxAlignBottom,
  IconArrowsVertical,
  IconChartLine,
  IconArrowsHorizontal,
  IconPlayerTrackNext,
  IconShare2,
  IconDownload,
  IconChevronLeft,
  IconKey,
  IconQrcode,
  IconLayoutBoard,
  IconLayoutColumns,
  IconLayoutRows,
  IconColumns3,
  IconLayoutSidebarRight,
  IconLayoutGrid,
  IconGripVertical,
  type Icon as TablerIcon,
} from "@tabler/icons-react";
import type {
  BotStatus,
  BotBadgeProps,
  ButtonProps,
  DeltaProps,
  IconButtonProps,
  IconProps,
  InstrumentMarkProps,
  ModeTagProps,
  SegmentedProps,
  SparklineProps,
  StatusPillProps,
  StepperProps,
  SwitchProps,
} from "./types";

const ICONS: Record<string, TablerIcon> = {
  home: IconHome,
  market: IconList,
  terminal: IconChartCandleFilled,
  bot: IconRobot,
  chat: IconMessage2,
  bell: IconBell,
  settings: IconSettings,
  eye: IconEye,
  "eye-off": IconEyeOff,
  down: IconChevronDown,
  right: IconChevronRight,
  check: IconCheck,
  minus: IconMinus,
  plus: IconPlus,
  search: IconSearch,
  close: IconX,
  warning: IconAlertTriangle,
  "trend-up": IconTrendingUp,
  "trend-down": IconTrendingDown,
  ai: IconSparkles,
  hunter: IconCrosshair,
  scalper: IconBolt,
  runner: IconRoute,
  manual: IconHandClick,
  scan: IconRadar2,
  cooldown: IconClockPause,
  pause: IconPlayerPause,
  play: IconPlayerPlay,
  power: IconPower,
  halt: IconHandStop,
  position: IconTargetArrow,
  indicator: IconMathFunction,
  draw: IconPencil,
  camera: IconCamera,
  fullscreen: IconMaximize,
  save: IconDeviceFloppy,
  cursor: IconPointer,
  trendline: IconLine,
  rect: IconSquare,
  undo: IconArrowBackUp,
  redo: IconArrowForwardUp,
  magnet: IconMagnet,
  trash: IconTrash,
  measure: IconRuler2,
  hline: IconSeparatorHorizontal,
  send: IconArrowUp,
  refresh: IconRefresh,
  shield: IconShieldCheck,
  "shield-off": IconShieldX,
  btc: IconCurrencyBitcoin,
  eth: IconCurrencyEthereum,
  eur: IconCurrencyEuro,
  book: IconStack2,
  online: IconPlugConnected,
  offline: IconPlugConnectedX,
  briefcase: IconBriefcase,
  history: IconHistory,
  calendar: IconCalendarEvent,
  lock: IconLock,
  fib: IconLayersSubtract,
  "ob-bull": IconBoxAlignBottom,
  "ob-bear": IconBoxAlignTop,
  spread: IconArrowsVertical,
  style: IconChartLine,
  fit: IconArrowsHorizontal,
  latest: IconPlayerTrackNext,
  share: IconShare2,
  download: IconDownload,
  left: IconChevronLeft,
  key: IconKey,
  qr: IconQrcode,
};
/** Ikon yang tidak ada di desain. */
const EXTRA: Record<string, TablerIcon> = {
  info: IconHelpCircle,
  hint: IconBulb,
  frvp: IconAlignLeft2,
  multi: IconLayoutBoard,
  cols: IconLayoutColumns,
  rows: IconLayoutRows,
  cols3: IconColumns3,
  "main-side": IconLayoutSidebarRight,
  grid: IconLayoutGrid,
  move: IconGripVertical,
};
export const iconNames = Object.keys(ICONS);
export const cx = (...a: unknown[]) => a.filter(Boolean).join(" ");

export function Icon({ name, size = 20, label }: IconProps) {
  const I = ICONS[name] ?? EXTRA[name];
  if (!I) return null;
  return (
    <I
      size={size}
      stroke={size < 16 ? 2 : 1.75}
      role={label ? "img" : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
      className="nx-icon"
    />
  );
}

export function Button({
  variant = "primary",
  size = "m",
  icon,
  block,
  loading,
  disabled,
  children,
  className,
  ...p
}: ButtonProps) {
  return (
    <button
      type="button"
      className={cx("nx-btn", `nx-btn-${variant}`, `nx-btn-${size}`, block && "nx-block", className)}
      disabled={disabled || loading}
      aria-busy={loading || undefined}
      {...p}
    >
      {loading ? <span className="nx-spin" aria-hidden /> : icon ? <Icon name={icon} size={18} /> : null}
      <span>{children}</span>
    </button>
  );
}

export function IconButton({ icon, label, active, badge, variant = "solid", onClick, disabled }: IconButtonProps) {
  return (
    <button
      type="button"
      className={cx("nx-iconbtn", `nx-iconbtn-${variant}`, active && "is-active")}
      aria-label={badge ? `${label}, ${badge} baru` : label}
      title={label}
      aria-pressed={active == null ? undefined : active}
      onClick={onClick}
      disabled={disabled}
    >
      <Icon name={icon} size={20} />
      {badge ? <span className="nx-dot" aria-hidden /> : null}
    </button>
  );
}

export function Segmented<T extends string>({
  options,
  value,
  onChange = () => {},
  label,
  variant = "pill",
  size = "m",
  disabled,
}: SegmentedProps<T>) {
  const ref = useRef<HTMLDivElement>(null);
  const move = (e: KeyboardEvent) => {
    const i = options.findIndex((o) => o.value === value);
    const d = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
    if (!d) return;
    e.preventDefault();
    const n = (i + d + options.length) % options.length;
    onChange(options[n]!.value);
    (ref.current?.children[n] as HTMLElement | undefined)?.focus();
  };
  return (
    <div
      ref={ref}
      className={cx("nx-seg", `nx-seg-${variant}`, `nx-seg-${size}`)}
      role="radiogroup"
      aria-label={label}
      onKeyDown={move}
    >
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="radio"
          aria-checked={o.value === value}
          tabIndex={o.value === value || (o === options[0] && !options.some((x) => x.value === value)) ? 0 : -1}
          className={cx("nx-seg-item", o.value === value && "is-active")}
          onClick={() => onChange(o.value)}
          disabled={disabled}
        >
          {o.icon ? <Icon name={o.icon} size={16} /> : null}
          <span>{o.label}</span>
          {o.count != null ? <span className="nx-count">{o.count}</span> : null}
        </button>
      ))}
    </div>
  );
}

export function Switch({ checked, onChange = () => {}, label, hint, disabled, hideLabel }: SwitchProps) {
  const id = useId();
  return (
    <div className="nx-switchrow">
      {hideLabel ? null : (
        <label htmlFor={id} className="nx-switchtext">
          <span className="label">{label}</span>
          {hint ? <span className="caption nx-muted">{hint}</span> : null}
        </label>
      )}
      <button
        id={id}
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label={hideLabel ? label : undefined}
        disabled={disabled}
        className={cx("nx-switch", checked && "is-on")}
        onClick={() => onChange(!checked)}
      >
        <span className="nx-knob" />
      </button>
    </div>
  );
}

/** Angka dengan tombol kurang dan tambah. Nilai dibatasi ke min dan max setelah field ditinggalkan. */
export function Stepper({
  label,
  value,
  onChange = () => {},
  min = 0,
  max = 100,
  step = 1,
  unit,
  hint,
  digits = 0,
  disabled,
}: StepperProps) {
  const id = useId();
  const [draft, setDraft] = useState<string | null>(null);
  const fmt = (n: number) => Number(n).toLocaleString("id-ID", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  const clamp = (n: number) => Math.min(max, Math.max(min, Number(n.toFixed(6))));
  /* Tanpa koma, titik dibaca sebagai desimal. */
  const parse = (t: string) => parseFloat(t.includes(",") ? t.replace(/\./g, "").replace(",", ".") : t);
  /* Nilai yang sah langsung berlaku saat diketik, supaya angka turunannya terlihat sebelum tombol ditekan. */
  const type = (t: string) => {
    setDraft(t);
    const n = parse(t);
    if (n >= min && n <= max) onChange(clamp(n));
  };
  const commit = () => {
    if (draft == null) return;
    const n = parse(draft);
    if (Number.isFinite(n)) onChange(clamp(n));
    setDraft(null);
  };
  return (
    <div className="nx-field">
      <label htmlFor={id} className="label">
        {label}
      </label>
      <div className="nx-stepper">
        <button
          type="button"
          aria-label={`Kurangi ${label}`}
          disabled={disabled || value <= min}
          onClick={() => onChange(clamp(value - step))}
        >
          <Icon name="minus" size={18} />
        </button>
        <input
          id={id}
          inputMode="decimal"
          disabled={disabled}
          className="nx-num"
          value={draft ?? fmt(value)}
          onChange={(e) => type(e.target.value)}
          onBlur={commit}
          onKeyDown={(e) => e.key === "Enter" && commit()}
          aria-describedby={hint ? id + "h" : undefined}
        />
        {unit ? <span className="nx-unit nx-muted">{unit}</span> : null}
        <button
          type="button"
          aria-label={`Tambah ${label}`}
          disabled={disabled || value >= max}
          onClick={() => onChange(clamp(value + step))}
        >
          <Icon name="plus" size={18} />
        </button>
      </div>
      {hint ? (
        <span id={id + "h"} className="caption nx-muted">
          {hint}
        </span>
      ) : null}
    </div>
  );
}

/* Identitas dan status */
export const BOTS = {
  ai_autopilot: { name: "AI Autopilot", icon: "ai", v: "ai", focus: "Analisa AI, buka dan kawal posisi" },
  mm_hunter: { name: "MM Hunter", icon: "hunter", v: "mm", focus: "Liquidity sweep, mean reversion" },
  hyper_scalper: { name: "Hyper Scalper", icon: "scalper", v: "scalper", focus: "Momentum M1, time stop ketat" },
  trend_runner: { name: "Trend Runner", icon: "runner", v: "runner", focus: "Breakout, partial TP, pyramiding" },
  manual: { name: "Manual", icon: "manual", v: "manual", focus: "Posisi Anda sendiri" },
  /* Bot yang belum tercatat di engine sebagai pemilik posisi. Namanya sama dengan yang dikirim engine. */
  python_bot: { name: "Bot Python", icon: "bot", v: "manual", focus: "" },
  unknown: { name: "Pembuat tidak diketahui", icon: "eye-off", v: "manual", focus: "" },
};
export function BotBadge({ bot, compact }: BotBadgeProps) {
  const b = BOTS[bot];
  return (
    <span className="nx-botbadge" style={{ color: `var(--bot-${b.v})` }}>
      <Icon name={b.icon} size={14} label={compact ? b.name : undefined} />
      {compact ? null : <span>{b.name}</span>}
    </span>
  );
}
const STATUS: Record<BotStatus, [text: string, icon: string, tone: string]> = {
  OFF: ["Mati", "power", "idle"],
  SCANNING: ["Memindai", "scan", "info"],
  IN_POSITION: ["Dalam posisi", "position", "up"],
  COOLDOWN: ["Cooldown", "cooldown", "warn"],
  PAUSED: ["Jeda", "pause", "idle"],
  DAY_HALTED: ["Stop harian", "halt", "down"],
  ERROR: ["Error", "warning", "down"],
};
export function StatusPill({ status, detail }: StatusPillProps) {
  const [t, i, tone] = STATUS[status];
  return (
    <span role="status" className={cx("nx-pill", `nx-pill-${tone}`)}>
      <Icon name={i} size={14} />
      <span>
        {t}
        {detail ? <span className="nx-num"> · {detail}</span> : null}
      </span>
    </span>
  );
}
const MODE = { shadow: "Shadow", demo_sim: "Demo Sim", live: "Live" };
export function ModeTag({ mode }: ModeTagProps) {
  return <span className={cx("nx-mode", `nx-mode-${mode}`)}>{MODE[mode]}</span>;
}
/** Nilai untung atau rugi: warna, tanda, dan ikon arah selalu bersama. */
export function Delta({ value, tone, size = "md", icon = true }: DeltaProps) {
  return (
    <span className={cx("nx-delta nx-num", `nx-${tone}`, `num-${size}`)}>
      {icon && tone !== "flat" ? (
        <Icon name={tone === "up" ? "trend-up" : "trend-down"} size={size === "lg" || size === "xl" ? 18 : 14} />
      ) : null}
      <span className="nx-sr">{tone === "up" ? "Untung" : tone === "down" ? "Rugi" : "Impas"}</span>
      {value}
    </span>
  );
}
export function InstrumentMark({ symbol, size = 44 }: InstrumentMarkProps) {
  const m = { XAUUSD: "Au", BTCUSD: "btc", ETHUSD: "eth", EURUSD: "eur" }[symbol];
  return (
    <span className={cx("nx-mark", `nx-mark-${symbol}`)} style={{ width: size, height: size, fontSize: size * 0.38 }} aria-hidden>
      {m === "Au" ? "Au" : <Icon name={m} size={size * 0.52} />}
    </span>
  );
}

/** Satu balok kerangka selama data dimuat. Tanpa lebar, balok mengisi barisnya. */
export const Sk = ({ w, h = 12, round }: { w?: number | string; h?: number; round?: boolean }) => (
  <span className={cx("nx-sk", w === undefined && "is-fill", round && "is-round")} style={{ width: w, height: h }} aria-hidden />
);

export function useWidth<E extends HTMLElement = HTMLDivElement>(initial = 640): [RefObject<E | null>, number] {
  const ref = useRef<E>(null);
  const [w, setW] = useState(initial);
  useLayoutEffect(() => {
    if (!ref.current) return;
    const el = ref.current;
    const set = () => {
      if (el.clientWidth) setW(el.clientWidth);
    };
    set();
    const ro = new ResizeObserver(set);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, w];
}
export function pathOf(data: number[], w: number, h: number, pad = 2) {
  const lo = Math.min(...data),
    hi = Math.max(...data),
    r = hi - lo || 1;
  return data
    .map(
      (v, i) =>
        `${i ? "L" : "M"}${((i / (data.length - 1)) * w).toFixed(1)} ${(pad + (1 - (v - lo) / r) * (h - pad * 2)).toFixed(1)}`,
    )
    .join("");
}
export function Sparkline({ data, tone = "up", width = 72, height = 28 }: SparklineProps) {
  return (
    <svg
      className={`nx-${tone}`}
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      preserveAspectRatio="none"
      aria-hidden
    >
      <path
        d={pathOf(data, width, height)}
        fill="none"
        stroke="currentColor"
        strokeWidth="1.75"
        strokeLinejoin="round"
        strokeLinecap="round"
      />
    </svg>
  );
}
