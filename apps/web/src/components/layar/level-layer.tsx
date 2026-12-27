"use client";

import { useEffect, useRef, useState, type KeyboardEvent, type PointerEvent } from "react";
import { cx, Icon } from "@/components/ui/base";
import { botVar, stack } from "@/components/ui/chart-math";
import type { BotId, Candle, ChartGeometry, Symbol4 } from "@/components/ui/types";
import type { TradingOrder, TradingPosition } from "@/lib/api/types/trading";
import { fixed, sameDecimal } from "@/lib/decimal";
import { useBusy } from "@/lib/desk/act";
import { cash, ownerOf, STOP, symbolOf, valueAt, type Desk } from "@/lib/desk/base";
import { useCondition } from "@/lib/desk/views";
import { lot, price } from "@/lib/format";
import { slots, useActions } from "./actions";
import { useUi } from "./ui-state";

export type Grip = "sl" | "tp" | "price";
/** Posisi atau pending order yang levelnya bisa diatur di chart. */
export interface LevelItem {
  id: string;
  kind: "position" | "order";
  side: "buy" | "sell";
  bot: BotId;
  entry: string;
  volume: string;
  sl: string | null;
  tp: string | null;
  /** Milik pengguna sendiri. Stop Loss posisi bot boleh digeser, tetapi tidak boleh dilepas. */
  own: boolean;
  title: string;
}
const NAME: Record<Grip, string> = { sl: "Stop Loss", tp: "Take Profit", price: "Harga order" };
const HEAD = { sl: "SL", tp: "TP" } as const;
const INK: Record<Grip, string> = { sl: "--chart-sl", tp: "--chart-tp", price: "--info" };
/** Geseran di bawah ini masih dianggap ketukan. */
const TAP = 5;
/** Jarak antar label, supaya label yang berdekatan tetap bisa disentuh. */
const GAP = 28;
const HOUR = 120;

export function levelItems(sym: Symbol4, positions: TradingPosition[], orders: TradingOrder[], shown: ReadonlySet<string>, focus: string | null) {
  const own = (b: BotId) => b === "manual" || b === "unknown";
  const items: LevelItem[] = positions
    .filter((p) => symbolOf(p.instrument) === sym && shown.has(p.id) && (focus ? p.id === focus : own(ownerOf(p))))
    .map((p) => ({
      id: p.id,
      kind: "position",
      side: p.side,
      bot: ownerOf(p),
      entry: p.openPrice,
      volume: p.volume,
      sl: p.stopLoss ?? null,
      tp: p.takeProfit ?? null,
      own: own(ownerOf(p)),
      title: lot(p.volume),
    }));
  if (focus) return items;
  for (const o of orders) {
    if (o.orderType === "sltp" || !["placed", "pending_new"].includes(o.state)) continue;
    if (symbolOf(o.instrument) !== sym || !o.price || !o.side || !o.volume) continue;
    items.push({
      id: o.id,
      kind: "order",
      side: o.side,
      bot: "manual",
      entry: o.price,
      volume: o.volume,
      sl: o.stopLoss ?? null,
      tp: o.takeProfit ?? null,
      own: true,
      title: `${o.side === "buy" ? "Buy" : "Sell"} ${o.orderType === "limit" ? "Limit" : "Stop"} ${lot(o.volume)}`,
    });
  }
  return items;
}

/** Alasan level ini pasti ditolak, atau null. `now` adalah harga penutup posisi, atau harga tunggu pending order. */
export function levelProblem(grip: "sl" | "tp", side: "buy" | "sell", value: string, now: string, digits: number): string | null {
  const below = (grip === "sl") === (side === "buy");
  const gap = Number(value) - Number(now);
  if (below ? gap < 0 : gap > 0) return null;
  return `${NAME[grip]} ${side === "buy" ? "Buy" : "Sell"} harus di ${below ? "bawah" : "atas"} ${price(now, digits)}.`;
}

interface Move {
  item: LevelItem;
  grip: Grip;
  value: string;
  /** Letaknya saat mulai digeser. Skala chart memakai nilai ini supaya tidak bergerak selama digeser. */
  from: string;
  /** `drag`: sedang digeser. `draft`: menunggu ditekan Pasang. `send`: menunggu jawaban server. */
  state: "drag" | "draft" | "send";
}
const keyOf = (id: string, grip: Grip) => `${id}:${grip}`;

/**
 * Label Stop Loss dan Take Profit yang bisa digeser di chart. Posisi tanpa level punya tombol TP dan SL di samping labelnya:
 * digeser langsung terpasang di tempat dilepas, ditekan memunculkan garis yang bisa digeser atau dipasang di sana.
 */
export function useLevelLayer(o: {
  sym: Symbol4;
  on: boolean;
  desk: Desk;
  digits: number;
  quote: { bid: string; ask: string } | null;
  positions: TradingPosition[];
  orders: TradingOrder[];
  shown: ReadonlySet<string>;
  focus: string | null;
  candles: Candle[];
}) {
  const { sym, digits, quote, desk } = o;
  const { say } = useUi();
  const act = useActions();
  const busy = useBusy();
  const { lock, orderLock } = useCondition();
  const [moves, setMoves] = useState<Record<string, Move>>({});
  const grab = useRef<{ key: string; from: number; at: number; moved: boolean; before: Move | undefined } | null>(null);
  useEffect(() => setMoves({}), [sym]);

  const items = o.on ? levelItems(sym, o.positions, o.orders, o.shown, o.focus) : [];
  const put = (m: Move) => setMoves((all) => ({ ...all, [keyOf(m.item.id, m.grip)]: m }));
  const drop = (key: string) => setMoves(({ [key]: _, ...rest }) => rest);
  const stored = (i: LevelItem, g: Grip) => (g === "price" ? (i.kind === "order" ? i.entry : null) : i[g]);
  const value = (i: LevelItem, g: Grip) => moves[keyOf(i.id, g)]?.value ?? stored(i, g);
  /** Harga yang dibandingkan dengan SL dan TP. */
  const base = (i: LevelItem) => (i.kind === "order" ? value(i, "price")! : quote ? (i.side === "buy" ? quote.bid : quote.ask) : null);
  const slotOf = (i: LevelItem) => (i.kind === "order" ? slots.pending(i.id) : slots.position(i.id));
  const locked = (i: LevelItem) => orderLock ?? (busy.has(slotOf(i)) ? "Perubahan sebelumnya masih diproses." : null);

  const save = async (i: LevelItem, g: Grip, next: string | null) => {
    const key = keyOf(i.id, g);
    if (sameDecimal(next, stored(i, g), digits)) return drop(key);
    const now = base(i);
    const wrong = next && g !== "price" && now ? levelProblem(g, i.side, next, now, digits) : null;
    if (wrong) {
      drop(key);
      return say(wrong, true);
    }
    if (next) put({ item: i, grip: g, value: next, from: next, state: "send" });
    const field = { sl: "stopLoss", tp: "takeProfit", price: "price" }[g];
    const p = o.positions.find((x) => x.id === i.id);
    const w = o.orders.find((x) => x.id === i.id);
    if (w) await act.editOrder(w, { [field]: next });
    else if (p)
      await act.setLevels(
        p,
        g === "sl" ? next : (p.stopLoss ?? null),
        g === "tp" ? next : (p.takeProfit ?? null),
        `${NAME[g]} ${sym} tersimpan.`,
      );
    drop(key);
  };
  /** Titik awal garis baru: jarak bawaan dari harga sekarang. */
  const start = (i: LevelItem, g: "sl" | "tp") => {
    const k = (g === "sl" ? -1 : 2) * (i.side === "buy" ? 1 : -1);
    return fixed(Number(base(i) ?? i.entry) + k * STOP[sym], digits);
  };

  const begin = (i: LevelItem, g: "sl" | "tp") => {
    const at = start(i, g);
    put({ item: i, grip: g, value: at, from: at, state: "draft" });
  };

  const pull = (g: ChartGeometry, i: LevelItem, grip: Grip) => {
    const key = keyOf(i.id, grip);
    const from = value(i, grip) ?? i.entry;
    const end = (e: PointerEvent, done: boolean) => {
      const s = grab.current;
      if (!s || s.key !== key) return;
      grab.current = null;
      if (done && s.moved) return void save(i, grip, moves[key]?.value ?? from);
      if (!done || grip === "price" || value(i, grip)) return s.before ? put(s.before) : drop(key);
      begin(i, grip);
    };
    return {
      onPointerDown: (e: PointerEvent<HTMLElement>) => {
        e.stopPropagation();
        if (!e.isPrimary || e.button) return;
        const why = locked(i);
        if (why) return say(why);
        e.currentTarget.setPointerCapture(e.pointerId);
        grab.current = { key, from: g.y(Number(from)), at: e.clientY, moved: false, before: moves[key] };
      },
      onPointerMove: (e: PointerEvent<HTMLElement>) => {
        const s = grab.current;
        if (!s || s.key !== key || !e.isPrimary) return;
        const d = e.clientY - s.at;
        if (!s.moved && Math.abs(d) < TAP) return;
        s.moved = true;
        const y = Math.min(g.height - 2, Math.max(g.top + 2, s.from + d));
        put({ item: i, grip, value: fixed(g.price(y), digits), from, state: "drag" });
      },
      onPointerUp: (e: PointerEvent<HTMLElement>) => end(e, true),
      onPointerCancel: (e: PointerEvent<HTMLElement>) => end(e, false),
    };
  };
  const keys = (i: LevelItem, grip: Grip) => (e: KeyboardEvent<HTMLElement>) => {
    const key = keyOf(i.id, grip);
    const now = value(i, grip);
    const d = { ArrowUp: 1, ArrowDown: -1 }[e.key];
    if (!now || !(d || (moves[key]?.state === "draft" && ["Enter", "Escape"].includes(e.key)))) return;
    e.preventDefault();
    e.stopPropagation();
    if (d) {
      const why = locked(i);
      if (why) return say(why);
      const next = fixed(Number(now) + d * 10 ** -digits * (e.shiftKey ? 100 : 10), digits);
      put({ item: i, grip, value: next, from: next, state: "draft" });
    } else if (e.key === "Enter") void save(i, grip, now);
    else drop(key);
  };
  const remove = (i: LevelItem, grip: Grip) => {
    if (grip === "price") {
      if (lock) return say(lock);
      return void act.cancel(i.id, sym);
    }
    const why = locked(i);
    if (why) return say(why);
    void save(i, grip, null);
  };

  const lines = items.flatMap((i) =>
    (["price", "tp", "sl"] as const).flatMap((grip) => {
      const at = value(i, grip);
      return at === null ? [] : [{ i, grip, at, move: moves[keyOf(i.id, grip)] }];
    }),
  );
  const moneyAt = (i: LevelItem, at: string) =>
    cash(desk, valueAt(desk, { symbol: sym, side: i.side, entry: value(i, "price") ?? i.entry, price: at, volume: i.volume }));

  const layer = (g: ChartGeometry) => {
    if (!items.length) return null;
    const near = (p: number) => {
      const y = g.y(p);
      return y >= g.top && y <= g.height;
    };
    const tags = [
      ...items
        .filter((i) => i.kind === "position" && near(Number(i.entry)))
        .map((i) => ({ i, grip: null, at: i.entry, move: undefined as Move | undefined, y: g.y(Number(i.entry)) })),
      ...lines.filter((l) => near(Number(l.at))).map((l) => ({ ...l, y: g.y(Number(l.at)) })),
    ].map((t) => ({ ...t, h: GAP - 1 }));
    /* Chart pendek tidak memuat semua label. Yang terjauh dari harga dilepas, kecuali yang sedang diatur. */
    const last = g.y(o.candles[o.candles.length - 1]?.c ?? 0);
    while (tags.length > 1 && tags.length * GAP > g.height - g.top) {
      const spare = tags.filter((t) => !t.move);
      if (!spare.length) break;
      tags.splice(tags.indexOf(spare.reduce((p, q) => (Math.abs(q.y - last) > Math.abs(p.y - last) ? q : p))), 1);
    }
    const missing = (i: LevelItem) =>
      (["tp", "sl"] as const).filter((k) => !stored(i, k) && (!moves[keyOf(i.id, k)] || moves[keyOf(i.id, k)]!.state === "drag"));
    const chips = (i: LevelItem) =>
      missing(i).map((k) => (
        <button
          key={k}
          type="button"
          className="nx-lvl-chip"
          style={{ color: `var(${INK[k]})` }}
          aria-label={`Pasang ${NAME[k]} ${i.title}`}
          title={`Geser untuk memasang ${NAME[k]}`}
          {...pull(g, i, k)}
          onClick={(e) => {
            e.stopPropagation();
            /* Dari keyboard. Sentuhan dan mouse sudah ditangani saat dilepas. */
            if (e.detail) return;
            const why = locked(i);
            if (why) return say(why);
            begin(i, k);
          }}
        >
          {HEAD[k]}
        </button>
      ));
    return (
      <>
        <svg width={g.width} height={g.height} style={{ position: "absolute", inset: 0, pointerEvents: "none" }} aria-hidden>
          {lines
            .filter((l) => near(Number(l.at)))
            .map((l) => (
              <line
                key={keyOf(l.i.id, l.grip)}
                x1="0"
                x2={g.width}
                y1={g.y(Number(l.at))}
                y2={g.y(Number(l.at))}
                stroke={`var(${INK[l.grip]})`}
                strokeWidth={l.move ? 2 : 1.4}
                strokeDasharray={l.grip === "price" ? "6 3" : l.move?.state === "draft" ? "3 3" : "6 4"}
              />
            ))}
          {items
            .filter((i) => i.kind === "position" && near(Number(i.entry)))
            .map((i) => (
              <line
                key={i.id}
                x1="0"
                x2={g.width}
                y1={g.y(Number(i.entry))}
                y2={g.y(Number(i.entry))}
                stroke={botVar(i.bot)}
                strokeDasharray="2 4"
                opacity=".6"
              />
            ))}
        </svg>
        {stack(tags, g.top + 13, g.height - 13, GAP).map(({ i, grip, at, move, ty }) => {
          if (!grip)
            return (
              <div key={i.id} role="group" aria-label={`${i.side === "buy" ? "Buy" : "Sell"} ${i.title} lot di ${price(at, digits)}`} className="nx-lvl nx-num" style={{ top: ty, color: botVar(i.bot) }}>
                <span className="nx-lvl-text">{i.title}</span>
                {chips(i)}
              </div>
            );
          const text = grip === "price" ? i.title : moneyAt(i, at);
          const draft = move?.state === "draft";
          const may = grip !== "sl" || i.own;
          return (
            <div
              key={keyOf(i.id, grip)}
              className={cx("nx-lvl nx-num", move && "is-moving")}
              style={{ top: ty, color: `var(${INK[grip]})` }}
              aria-busy={move?.state === "send"}
            >
              <span
                role="slider"
                tabIndex={0}
                aria-orientation="vertical"
                aria-label={`${NAME[grip]} ${grip === "price" ? "" : `${i.title}${i.kind === "position" ? " lot" : ""}`}`.trim()}
                aria-valuenow={Number(at)}
                aria-valuetext={`${price(at, digits)}, ${text}`}
                aria-disabled={!!locked(i)}
                className="nx-lvl-grip"
                {...pull(g, i, grip)}
                onKeyDown={keys(i, grip)}
              >
                {grip === "price" ? null : <b>{HEAD[grip]}</b>}
                <span className="nx-lvl-text">{text}</span>
              </span>
              {grip === "price" ? chips(i) : null}
              {draft ? (
                <button type="button" className="nx-lvl-set" onClick={() => void save(i, grip, at)}>
                  Pasang
                </button>
              ) : null}
              {draft || may ? (
                <button
                  type="button"
                  className="nx-lvl-x"
                  aria-label={draft ? `Batal mengatur ${NAME[grip]}` : grip === "price" ? `Batalkan ${i.title}` : `Hapus ${NAME[grip]} ${i.title}`}
                  onClick={() => (draft ? drop(keyOf(i.id, grip)) : remove(i, grip))}
                >
                  <Icon name="close" size={14} />
                </button>
              ) : null}
            </div>
          );
        })}
      </>
    );
  };

  /* Level yang jauh tidak ikut skala, supaya candle tidak menjadi gepeng. Rencana satu order selalu dimuat utuh. */
  const recent = o.candles.slice(-HOUR);
  const [lo, hi] = [Math.min(...recent.map((c) => c.l)), Math.max(...recent.map((c) => c.h))];
  const fit = [
    ...lines.filter((l) => l.move?.state !== "drag").map((l) => Number(l.at)),
    ...items.map((i) => Number(i.entry)),
    ...Object.values(moves).flatMap((m) => (m.state === "drag" ? [Number(m.from)] : [])),
  ].filter((p) => o.focus || (p > lo - (hi - lo) && p < hi + (hi - lo)));
  return {
    layer,
    fit,
    /** Label harga di sumbu kanan. */
    axis: lines.map((l) => ({ price: Number(l.at), v: INK[l.grip] })),
    /** Order yang level utamanya sudah digambar di sini. */
    handles: new Set(items.map((i) => i.id)),
    /** Nilai yang sedang digeser, supaya blok TP dan SL ikut bergerak. */
    live: (id: string) => {
      const [sl, tp] = [moves[keyOf(id, "sl")], moves[keyOf(id, "tp")]];
      return { ...(sl ? { sl: Number(sl.value) } : {}), ...(tp ? { tp: Number(tp.value) } : {}) };
    },
  };
}
