"use client";

import { useLayoutEffect, useRef } from "react";
import { Icon, IconButton, Button, Segmented, Stepper, BotBadge, ModeTag, Delta, InstrumentMark, cx } from "./base";
import type {
  OrderBookProps,
  OrderTicketProps,
  PositionCardProps,
  PositionTableProps,
  QuickOrderProps,
  TradeRowProps,
} from "./types";

const Side = ({ side }: { side: "buy" | "sell" }) => (
  <span className={cx("nx-side", side === "buy" ? "is-buy" : "is-sell")}>{side === "buy" ? "Buy" : "Sell"}</span>
);

export function QuickOrder({
  bid,
  ask,
  spread,
  lot,
  minLot,
  maxLot = 200,
  lotStep = 0.01,
  onLot,
  onBuy,
  onSell,
  disabled,
  note,
  warn,
  spreadWarn,
  presets,
  action,
}: QuickOrderProps) {
  return (
    <div className="nx-quick" role="group" aria-label="Order cepat">
      {warn ? <div className="nx-quick-warn">{warn}</div> : null}
      <button type="button" className="nx-order nx-order-sell" disabled={disabled} onClick={onSell}>
        <span className="label">Sell</span>
        <span className="num-md nx-num">{bid}</span>
      </button>
      <div className="nx-quick-lot">
        <Stepper label="Lot" value={lot} onChange={onLot} min={minLot ?? lotStep} max={maxLot} step={lotStep} digits={2} />
        <span className={cx("caption nx-num", spreadWarn ? "nx-warn" : "nx-muted")}>Spread {spread}</span>
      </div>
      <button type="button" className="nx-order nx-order-buy" disabled={disabled} onClick={onBuy}>
        <span className="label">Buy</span>
        <span className="num-md nx-num">{ask}</span>
      </button>
      {presets ? <div className="nx-quick-presets">{presets}</div> : null}
      {action ? (
        <div className="nx-quick-note">{action}</div>
      ) : note ? (
        <p className="caption nx-muted nx-num nx-quick-note">{note}</p>
      ) : null}
    </div>
  );
}

export function OrderTicket({
  symbol,
  profile,
  mode,
  side,
  onSide,
  type = "market",
  onType,
  lot,
  minLot,
  maxLot = 200,
  lotStep = 0.01,
  onLot,
  sl,
  onSl,
  tp,
  onTp,
  price,
  onPrice,
  digits = 2,
  risk,
  target,
  rr,
  margin,
  onSubmit,
  blockedReason,
  action,
  busy,
  info,
  levels,
  sizing,
  sized,
}: OrderTicketProps) {
  const step = 10 ** -digits * 10;
  return (
    <section className="nx-card nx-ticket" aria-label={`Order ${symbol}`}>
      <header className="nx-cardhead">
        <div className="nx-row">
          <InstrumentMark symbol={symbol} size={36} />
          <div>
            <h3 className="heading">{symbol}</h3>
            <span className="caption nx-muted">{profile}</span>
          </div>
        </div>
        {mode ? <ModeTag mode={mode} /> : null}
      </header>
      {info}
      <div className="nx-sidepick" role="radiogroup" aria-label="Arah order">
        {(["sell", "buy"] as const).map((s) => (
          <button
            key={s}
            type="button"
            role="radio"
            aria-checked={side === s}
            className={cx("nx-order", `nx-order-${s}`, side !== s && "is-idle")}
            onClick={() => onSide && onSide(s)}
          >
            <span className="label">{s === "buy" ? "Buy" : "Sell"}</span>
          </button>
        ))}
      </div>
      <Segmented
        variant="quiet"
        label="Tipe order"
        options={(["market", "limit", "stop"] as const).map((v) => ({ value: v, label: { market: "Market", limit: "Limit", stop: "Stop" }[v] }))}
        value={type}
        onChange={onType}
      />
      {type !== "market" ? (
        <Stepper label="Harga entry" value={price ?? 0} onChange={onPrice} max={1e6} step={step} digits={digits} />
      ) : null}
      <Stepper label="Lot" value={lot} onChange={onLot} min={sized ? 0 : (minLot ?? lotStep)} max={maxLot} step={lotStep} digits={2} disabled={sized} />
      {sizing}
      <div className="nx-two">
        {levels}
        {sl === null ? (
          tp === null ? null : <span />
        ) : (
          <Stepper label="Stop Loss" value={sl} onChange={onSl} max={1e6} step={step} digits={digits} />
        )}
        {tp === null ? null : <Stepper label="Take Profit" value={tp} onChange={onTp} max={1e6} step={step} digits={digits} />}
      </div>
      <dl className="nx-facts nx-facts-3">
        <div>
          <dt className="nx-muted">Risiko</dt>
          <dd className="nx-num nx-down">{risk}</dd>
        </div>
        <div>
          <dt className="nx-muted">Target</dt>
          <dd className="nx-num nx-up">{target}</dd>
        </div>
        <div>
          <dt className="nx-muted">R:R</dt>
          <dd className="nx-num">{rr}</dd>
        </div>
        {margin !== undefined ? (
          <div>
            <dt className="nx-muted">Margin</dt>
            <dd className="nx-num">{margin}</dd>
          </div>
        ) : null}
      </dl>
      {blockedReason ? (
        <p className="nx-note nx-note-warn">
          <Icon name="warning" size={18} />
          <span>{blockedReason}</span>
        </p>
      ) : null}
      {action}
      <Button
        size="l"
        block
        variant={side}
        disabled={!!blockedReason}
        loading={busy}
        onClick={onSubmit}
      >{`${side === "buy" ? "Buy" : "Sell"} ${lot.toFixed(2).replace(".", ",")} lot ${symbol}`}</Button>
    </section>
  );
}

/** progress: letak harga sekarang antara SL (0) dan TP (100). entryAt: letak entry di skala yang sama. */
export function PositionCard({
  symbol,
  bot,
  mode,
  side,
  lot,
  entry,
  current,
  sl,
  tp,
  pnl,
  tone,
  r,
  age,
  progress,
  entryAt,
  aiGuard,
  slLabel = "SL",
  trailing,
  scaleOut,
  onEdit,
  onBreakeven,
  onClose,
  onShare,
  readOnly,
  locked,
  slLocked,
}: PositionCardProps) {
  return (
    <article className="nx-card nx-pos">
      <header className="nx-pos-head">
        <InstrumentMark symbol={symbol} size={40} />
        <div className="nx-grow">
          <div className="nx-row">
            <h3 className="num-md">{symbol}</h3>
            <Side side={side} />
            <span className="num-sm nx-num">{lot}</span>
          </div>
          <div className="nx-row nx-pos-meta">
            <BotBadge bot={bot} />
            {aiGuard ? <BotBadge bot="ai_autopilot" compact /> : null}
            {mode ? <ModeTag mode={mode} /> : null}
            {trailing ? <span className="caption nx-info nx-num">{trailing}</span> : null}
            {scaleOut ? <span className="caption nx-up nx-num">{scaleOut}</span> : null}
          </div>
        </div>
        <div className="nx-pos-pnl">
          <Delta value={pnl} tone={tone} size="lg" icon={false} />
          <span className="caption nx-muted nx-num">{r}</span>
        </div>
      </header>
      <div className="nx-range" role="img" aria-label={`Harga ${current}, antara SL ${sl} dan TP ${tp}`}>
        {progress !== undefined && entryAt !== undefined ? (
          <span className="nx-range-track">
            <span
              className={`nx-range-fill nx-${tone}`}
              style={{ left: `${Math.min(entryAt, progress)}%`, width: `${Math.abs(progress - entryAt)}%` }}
            />
            <span className="nx-range-entry" style={{ left: `${entryAt}%` }} />
            <span className={`nx-range-now nx-${tone}`} style={{ left: `${progress}%` }} />
          </span>
        ) : null}
        <span className="nx-range-lab num-sm nx-num">
          <span>
            <span className="caption nx-muted">{slLabel}</span>
            {sl}
          </span>
          <span>
            <span className="caption nx-muted">Entry · {age}</span>
            {entry} → {current}
          </span>
          <span>
            <span className="caption nx-muted">TP</span>
            {tp}
          </span>
        </span>
      </div>
      {readOnly ? null : (
        <div className={cx("nx-pos-act", onShare && "has-share")}>
          <Button variant="neutral" onClick={onEdit} disabled={locked}>
            Atur SL/TP
          </Button>
          <Button variant="neutral" onClick={onBreakeven} disabled={locked || slLocked}>
            SL ke entry
          </Button>
          <Button variant="sell-soft" onClick={onClose} disabled={locked}>
            Tutup
          </Button>
          {onShare ? <IconButton icon="share" label={`Bagikan ${symbol}`} onClick={onShare} /> : null}
        </div>
      )}
    </article>
  );
}

/**
 * Kolom aksi menempel di kanan, jadi tabel yang lebih lebar dari wadahnya akan tertutup olehnya. Di sini tabel
 * dirapatkan bertahap sampai muat: jarak kolom, kolom tambahan, lalu ukuran huruf. Bila tetap tidak muat, kolom aksi ikut bergulir.
 */
function useFit(rows: unknown, shape: string) {
  const ref = useRef<HTMLDivElement>(null);
  const fit = useRef(() => {
    const el = ref.current;
    if (!el) return;
    for (const level of ["", "1", "2", "3", "4"]) {
      el.dataset["fit"] = level;
      if (el.scrollWidth <= el.clientWidth) return;
    }
  });
  /* Angka yang bertambah panjang juga melebarkan tabel, jadi diukur lagi setiap isi barisnya berganti. */
  useLayoutEffect(() => fit.current(), [rows, shape]);
  useLayoutEffect(() => {
    const ro = new ResizeObserver(() => fit.current());
    ro.observe(ref.current!);
    return () => ro.disconnect();
  }, []);
  return ref;
}

export function PositionTable({
  rows,
  onEdit = () => {},
  onClose = () => {},
  onShare,
  onSelect,
  selected,
  readOnly,
  locked,
}: PositionTableProps) {
  const modes = rows.some((p) => p.mode);
  const off = typeof locked === "function" ? locked : () => !!locked;
  const wrap = useFit(rows, `${modes ? 1 : 0}:${readOnly ? 1 : 0}:${onShare ? 1 : 0}`);
  return (
    <div ref={wrap} className="nx-tablewrap" tabIndex={0} role="region" aria-label="Posisi terbuka">
      <table className="nx-table">
        <thead>
          <tr>
            {["Instrumen", "Bot", "Mode", "Lot", "Entry", "Harga", "SL", "TP", "R", "PnL"]
              .filter((h) => h !== "Mode" || modes)
              .map((h) => (
                <th
                  key={h}
                  className={cx(!["Instrumen", "Bot", "Mode"].includes(h) && "is-num", ["Harga", "R"].includes(h) && "is-extra")}
                >
                  {h}
                </th>
              ))}
            {readOnly ? null : (
              <th>
                <span className="nx-sr">Aksi</span>
              </th>
            )}
          </tr>
        </thead>
        <tbody>
          {rows.map((p) => (
            <tr key={p.id} className={p.id === selected ? "is-on" : undefined}>
              <td>
                {onSelect ? (
                  <button
                    type="button"
                    className="nx-row nx-rowpick"
                    aria-pressed={p.id === selected}
                    title="Tampilkan rencana order di chart"
                    onClick={() => onSelect(p.id)}
                  >
                    <b>{p.symbol}</b>
                    <Side side={p.side} />
                  </button>
                ) : (
                  <span className="nx-row">
                    <b>{p.symbol}</b>
                    <Side side={p.side} />
                  </span>
                )}
              </td>
              <td>
                <BotBadge bot={p.bot} />
              </td>
              {modes ? <td>{p.mode ? <ModeTag mode={p.mode} /> : null}</td> : null}
              {(["lot", "entry", "current", "sl", "tp", "r"] as const).map((k) => (
                <td key={k} className={cx("is-num nx-num", ["current", "r"].includes(k) && "is-extra")}>
                  {p[k]}
                </td>
              ))}
              <td className="is-num">
                <Delta value={p.pnl} tone={p.tone} size="sm" icon={false} />
              </td>
              {readOnly ? null : (
                <td>
                  <span className="nx-row nx-end">
                    {onShare ? (
                      <IconButton variant="ghost" icon="share" label={`Bagikan ${p.symbol}`} onClick={() => onShare(p.id)} />
                    ) : null}
                    <IconButton
                      variant="ghost"
                      icon="draw"
                      label={`Atur SL/TP ${p.symbol}`}
                      onClick={() => onEdit(p.id)}
                      disabled={off(p.id)}
                    />
                    <IconButton
                      variant="ghost"
                      icon="close"
                      label={`Tutup posisi ${p.symbol}`}
                      onClick={() => onClose(p.id)}
                      disabled={off(p.id)}
                    />
                  </span>
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const EXIT = {
  SL: "SL",
  SL_PLUS: "SL+",
  BE: "Breakeven",
  TP: "TP",
  AI: "AI",
  BOT: "Bot",
  MANUAL: "Manual",
  SYSTEM: "Sistem",
  UNKNOWN: "Ditutup",
};
export function TradeRow({ symbol, bot, side, lot, open, close, exit, pnl, tone, time, onShare }: TradeRowProps) {
  return (
    <div className="nx-trade">
      <InstrumentMark symbol={symbol} size={40} />
      <div className="nx-grow">
        <div className="nx-row">
          <span className="num-md">{symbol}</span>
          {side ? <Side side={side} /> : null}
          <span className="num-sm nx-num">{lot}</span>
        </div>
        <div className="nx-row caption nx-muted nx-num">
          <BotBadge bot={bot} compact />
          <span>
            {open} → {close}
          </span>
        </div>
      </div>
      <div className="nx-pos-pnl">
        <Delta value={pnl} tone={tone} size="md" icon={false} />
        <span className="caption nx-muted nx-num">
          {EXIT[exit]} · {time}
        </span>
      </div>
      {onShare ? <IconButton variant="ghost" icon="share" label={`Bagikan order ${symbol} ${time}`} onClick={onShare} /> : null}
    </div>
  );
}

export function OrderBook({ asks, bids, spread, buyPressure, note }: OrderBookProps) {
  const max = Math.max(...asks.concat(bids).map((r) => r.total));
  const Row = ({ r, k }: { r: OrderBookProps["asks"][number]; k: "ask" | "bid" }) => (
    <div className={`nx-ob-row is-${k}`}>
      <span className="nx-ob-bar" style={{ width: `${(r.total / max) * 100}%` }} />
      <span className={k === "ask" ? "nx-down" : "nx-up"}>{r.price}</span>
      <span>
        {r.size}
        {r.wall ? <span className="nx-wall">Wall</span> : null}
      </span>
      <span>{r.total.toLocaleString("id-ID")}</span>
    </div>
  );
  return (
    <section className="nx-card nx-ob">
      <header className="nx-cardhead">
        <h3 className="heading">Order book</h3>
        <span className="num-sm nx-num nx-muted">Spread {spread}</span>
      </header>
      <div className="nx-ob-row nx-ob-h caption nx-muted">
        <span>Harga</span>
        <span>Ukuran</span>
        <span>Total</span>
      </div>
      <div className="nx-num num-sm">
        {asks.map((r) => (
          <Row key={r.price} r={r} k="ask" />
        ))}
        <div className="nx-ob-mid" />
        {bids.map((r) => (
          <Row key={r.price} r={r} k="bid" />
        ))}
      </div>
      <div className="nx-press">
        <span className="nx-press-buy" style={{ width: `${buyPressure}%` }} />
      </div>
      <div className="nx-meter-top caption nx-num">
        <span className="nx-up">Tekanan beli {buyPressure}%</span>
        <span className="nx-down">Tekanan jual {100 - buyPressure}%</span>
      </div>
      {note ? <p className="caption nx-muted">{note}</p> : null}
    </section>
  );
}
