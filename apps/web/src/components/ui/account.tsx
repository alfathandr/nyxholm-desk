"use client";

import { useState, useId } from "react";
import { Sk, Icon, Button, Segmented, Delta, InstrumentMark, Sparkline, ModeTag, BotBadge, pathOf, useWidth, cx } from "./base";
import type {
  BalanceHeroProps,
  InstrumentRowProps,
  InstrumentTabsProps,
  KpiTileProps,
  MarketCardProps,
  NavBarProps,
  PerformanceCardProps,
  ProfileSwitcherProps,
} from "./types";

const NAV = [
  { value: "home", label: "Beranda", icon: "home" },
  { value: "market", label: "Pasar", icon: "market" },
  { value: "terminal", label: "Terminal", icon: "terminal" },
  { value: "bot", label: "Bot", icon: "bot" },
  { value: "ai", label: "AI", icon: "chat" },
];
export function NavBar({ value, onChange = () => {}, items = NAV, layout = "bar", alerts = [] }: NavBarProps) {
  return (
    <nav className={cx("nx-nav", `nx-nav-${layout}`)} aria-label="Navigasi utama">
      {items.map((i) => (
        <button
          key={i.value}
          type="button"
          aria-current={i.value === value ? "page" : undefined}
          aria-label={i.label}
          className={cx("nx-nav-item", i.value === value && "is-active")}
          onClick={() => onChange(i.value)}
        >
          <span className="nx-nav-ic">
            <Icon name={i.icon} size={22} />
            {alerts.includes(i.value) ? <span className="nx-dot" aria-hidden /> : null}
          </span>
          <span className="nx-nav-label">{i.label}</span>
        </button>
      ))}
    </nav>
  );
}

const CONN: Record<"ok" | "failed" | "unknown", [icon: string, text: string]> = {
  ok: ["online", "Terhubung"],
  failed: ["offline", "Gagal terhubung"],
  unknown: ["offline", "Belum dites"],
};
export function ProfileSwitcher({
  profiles,
  value,
  onChange = () => {},
  defaultOpen = false,
  onHero,
  onManage,
  links = [],
  onInstall,
  onLogout,
  locked,
}: ProfileSwitcherProps) {
  const [open, setOpen] = useState(defaultOpen);
  const id = useId();
  const cur = profiles.find((p) => p.id === value) || profiles[0];
  if (!cur) return null;
  return (
    <div className="nx-profile" onKeyDown={(e) => e.key === "Escape" && setOpen(false)}>
      <button
        type="button"
        className={cx("nx-profile-btn", onHero && "on-hero")}
        aria-expanded={open}
        aria-controls={id}
        onClick={() => setOpen(!open)}
      >
        <span className="nx-profile-text">
          <span className="label">{cur.name}</span>
          <span className="caption">{cur.detail}</span>
        </span>
        {cur.mode ? <ModeTag mode={cur.mode} /> : null}
        <Icon name="down" size={18} />
      </button>
      {open ? (
        <div id={id} className="nx-profile-menu" role="radiogroup" aria-label="Pilih profile trading">
          {profiles.map((p) => {
            const [ic, t] = CONN[p.connection || "unknown"];
            return (
              <button
                key={p.id}
                type="button"
                role="radio"
                aria-checked={p.id === cur.id}
                className="nx-profile-opt"
                disabled={locked && p.id !== cur.id}
                onClick={() => {
                  onChange(p.id);
                  setOpen(false);
                }}
              >
                <span className="nx-profile-check">{p.id === cur.id ? <Icon name="check" size={18} /> : null}</span>
                <span className="nx-profile-text">
                  <span className="label">{p.name}</span>
                  <span className="caption nx-muted">{p.detail}</span>
                </span>
                <span className="nx-profile-side">
                  {p.mode ? <ModeTag mode={p.mode} /> : null}
                  <span className={cx("caption nx-conn", p.connection === "failed" ? "nx-down" : "nx-muted")}>
                    <Icon name={ic} size={14} />
                    {t}
                  </span>
                </span>
              </button>
            );
          })}
          {onManage ? (
            <Button variant="ghost" icon="settings" block onClick={onManage}>
              Kelola profile
            </Button>
          ) : null}
          {links.map((l) => (
            <Button
              key={l.label}
              variant="ghost"
              icon={l.icon}
              block
              onClick={() => {
                setOpen(false);
                l.onClick();
              }}
            >
              {l.label}
            </Button>
          ))}
          {onInstall ? (
            <Button
              variant="ghost"
              icon="download"
              block
              onClick={() => {
                setOpen(false);
                onInstall();
              }}
            >
              Pasang aplikasi
            </Button>
          ) : null}
          {onLogout ? (
            <Button variant="ghost" icon="power" block onClick={onLogout}>
              Keluar
            </Button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

export function BalanceHero({
  label = "Ekuitas",
  balance,
  cents,
  sub,
  pnl,
  pnlLabel = "PnL hari ini",
  floating,
  running,
  curve,
  header,
  defaultHidden = false,
  loading,
}: BalanceHeroProps) {
  const [hidden, setHidden] = useState(defaultHidden);
  const [ref, w] = useWidth(320);
  const m = "••••••";
  return (
    <section className="nx-hero" aria-label="Ringkasan akun">
      {header ? <div className="nx-hero-head">{header}</div> : null}
      <div className="nx-hero-main">
        <div className="nx-hero-label">
          <span className="label">{label}</span>
          <button
            type="button"
            className="nx-hero-eye"
            aria-label={hidden ? "Tampilkan saldo" : "Sembunyikan saldo"}
            aria-pressed={hidden}
            onClick={() => setHidden(!hidden)}
          >
            <Icon name={hidden ? "eye-off" : "eye"} size={18} />
          </button>
        </div>
        <div className="num-hero nx-num">
          {loading ? (
            <Sk w={190} h={36} />
          ) : hidden ? (
            m
          ) : (
            <>
              {balance}
              <span className="nx-hero-cents">{cents}</span>
            </>
          )}
        </div>
        {sub ? <div className="num-sm nx-num">{hidden ? m : sub}</div> : null}
      </div>
      {curve ? (
        <div ref={ref} className="nx-hero-curve">
          <svg width={w} height="64" viewBox={`0 0 ${w} 64`} role="img" aria-label="Kurva ekuitas">
            <path
              d={loading ? "" : pathOf(curve, w - 8, 64, 5)}
              fill="none"
              stroke="currentColor"
              strokeWidth="2.25"
              strokeLinejoin="round"
              strokeLinecap="round"
            />
          </svg>
        </div>
      ) : null}
      <div className="nx-hero-stats">
        <div className="nx-hero-chip">
          <span className="caption">{pnlLabel}</span>
          <span className="num-md nx-num">{loading ? <Sk w={64} h={16} /> : hidden ? m : pnl}</span>
        </div>
        <div className="nx-hero-chip">
          <span className="caption">Floating</span>
          <span className="num-md nx-num">{loading ? <Sk w={48} h={16} /> : hidden ? m : floating}</span>
        </div>
        <div className="nx-hero-chip">
          <span className="caption">Running</span>
          <span className="num-md nx-num">{loading && running === null ? <Sk w={52} h={16} /> : `${running ?? "-"} posisi`}</span>
        </div>
      </div>
    </section>
  );
}

export function KpiTile({ label, value, tone, sub, icon }: KpiTileProps) {
  return (
    <div className="nx-kpi">
      <span className="caption nx-muted nx-kpi-label">
        {icon ? <Icon name={icon} size={14} /> : null}
        {label}
      </span>
      {tone ? <Delta value={value} tone={tone} size="lg" icon={false} /> : <span className="num-lg nx-num">{value}</span>}
      {sub ? <span className="caption nx-muted nx-num">{sub}</span> : null}
    </div>
  );
}

export function InstrumentRow({
  symbol,
  name,
  price,
  change,
  tone,
  spread,
  spark,
  selected,
  onClick,
  bots = [],
  closed,
  loading,
}: InstrumentRowProps) {
  return (
    <button type="button" className={cx("nx-irow", selected && "is-active")} aria-pressed={selected} onClick={onClick}>
      <InstrumentMark symbol={symbol} />
      <span className="nx-irow-name">
        <span className="nx-irow-sym">
          <span className="num-md">{symbol}</span>
          {bots.map((b) => (
            <BotBadge key={b} bot={b} compact />
          ))}
        </span>
        <span className="caption nx-muted">{closed ? "Pasar tutup" : name}</span>
      </span>
      <span className="nx-irow-spark">{spark ? <Sparkline data={spark} tone={closed ? "flat" : tone} /> : null}</span>
      <span className="nx-irow-val">
        <span className="num-md nx-num">{loading ? <Sk w={68} h={16} /> : price}</span>
        <span className="nx-irow-sub">
          {loading ? <Sk w={44} /> : <Delta value={change} tone={tone} size="sm" icon={false} />}
          {spread ? <span className="caption nx-muted nx-num nx-irow-spread">spr {spread}</span> : null}
        </span>
      </span>
    </button>
  );
}

/** Kartu instrumen untuk halaman tamu: harga, arah, dan apa yang sedang dilakukan AI di sana. */
export function MarketCard({
  symbol,
  name,
  price,
  change,
  tone,
  spark,
  status,
  statusTone = "idle",
  note,
  href,
  onClick,
}: MarketCardProps) {
  const [ref, w] = useWidth<HTMLSpanElement>(300),
    h = 72,
    d = pathOf(spark, w, h, 6);
  return (
    <a className="nx-card nx-market" href={href} onClick={onClick}>
      <span className="nx-row">
        <InstrumentMark symbol={symbol} size={44} />
        <span className="nx-grow nx-market-name">
          <span className="heading">{symbol}</span>
          <span className="caption nx-muted">{name}</span>
        </span>
        <span className="nx-market-val">
          <span className="num-lg nx-num">{price}</span>
          <Delta value={change} tone={tone} size="sm" icon={false} />
        </span>
      </span>
      <span ref={ref} className={`nx-market-line nx-${tone}`} aria-hidden>
        <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`}>
          {spark.length > 1 ? (
            <>
              <path d={`${d}L${w} ${h}L0 ${h}Z`} fill="currentColor" opacity=".1" />
              <path d={d} fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
            </>
          ) : null}
        </svg>
      </span>
      <span className="nx-row nx-market-ai">
        <span className={`nx-pill nx-pill-${statusTone}`}>
          <Icon name="ai" size={14} />
          {status}
        </span>
        <span className="caption nx-muted nx-grow">{note}</span>
        <Icon name="right" size={18} />
      </span>
    </a>
  );
}

/** Deret instrumen di bilah atas desktop. Isi href agar setiap tab menjadi tautan ke Terminal. */
export function InstrumentTabs({ items, value, onChange = () => {}, href }: InstrumentTabsProps) {
  return (
    <div className="nx-itabs" role="group" aria-label="Instrumen">
      {items.map((i) => {
        const body = (
          <>
            <InstrumentMark symbol={i.symbol} size={28} />
            <span className="nx-itab-main">
              <span className="label">{i.symbol}</span>
              {i.loading ? <Sk w={44} /> : <Delta value={i.change} tone={i.tone} size="sm" icon={false} />}
            </span>
            <span className="num-md nx-num">{i.loading ? <Sk w={60} h={16} /> : i.price}</span>
          </>
        );
        const p = { className: cx("nx-itab", i.symbol === value && "is-active"), onClick: () => onChange(i.symbol) };
        return href ? (
          <a key={i.symbol} href={href} {...p}>
            {body}
          </a>
        ) : (
          <button key={i.symbol} type="button" aria-pressed={i.symbol === value} {...p}>
            {body}
          </button>
        );
      })}
    </div>
  );
}

export function PerformanceCard({
  curve,
  stats,
  range = "7H",
  ranges = ["1H", "7H", "30H", "Semua"],
  onRange,
  total,
  tone,
}: PerformanceCardProps) {
  const [ref, w] = useWidth(600);
  const h = 120,
    zero = curve[0] ?? 0,
    lo = Math.min(...curve),
    hi = Math.max(...curve);
  const y0 = 4 + (1 - (zero - lo) / (hi - lo || 1)) * (h - 8);
  return (
    <section className="nx-card">
      <header className="nx-cardhead">
        <div>
          <h3 className="heading">Performa</h3>
          <Delta value={total} tone={tone} size="xl" />
        </div>
        <Segmented
          variant="quiet"
          size="s"
          label="Rentang performa"
          options={ranges.map((r) => ({ value: r, label: r }))}
          value={range}
          onChange={onRange}
        />
      </header>
      <div ref={ref} className={`nx-${tone}`}>
        <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`} role="img" aria-label={`Kurva PnL ${range}`}>
          <path d={`${pathOf(curve, w, h, 4)}L${w} ${h}L0 ${h}Z`} fill="currentColor" opacity=".1" />
          <line x1="0" x2={w} y1={y0} y2={y0} stroke="var(--line-strong)" strokeDasharray="3 4" />
          <path d={pathOf(curve, w, h, 4)} fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
        </svg>
      </div>
      <dl className="nx-stats">
        {stats.map((s) => (
          <div key={s.label}>
            <dt className="caption nx-muted">{s.label}</dt>
            <dd className={cx("num-md nx-num", s.tone && `nx-${s.tone}`)}>{s.value}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}
export { NAV };
