"use client";

import { useEffect, useRef, useState, type KeyboardEvent, type PointerEvent } from "react";
import { cx, Icon } from "@/components/ui/base";
import { stack } from "@/components/ui/chart-math";
import type { Candle, ChartGeometry, Symbol4 } from "@/components/ui/types";
import { fixed, sameDecimal } from "@/lib/decimal";
import { waiting } from "@/lib/desk/alarms";
import { useBusy } from "@/lib/desk/act";
import { symbolOf } from "@/lib/desk/base";
import { useAlarms } from "@/lib/desk/data";
import { useLock } from "@/lib/desk/views";
import { price } from "@/lib/format";
import { slots, useActions } from "./actions";
import { useUi } from "./ui-state";

const INK = "--warn";
/** Geseran di bawah ini masih dianggap ketukan. */
const TAP = 5;
const GAP = 28;
/** Di sebelah label SL dan TP, yang menempel di tepi kiri. */
const SIDE = 142;
const HOUR = 120;

/** Garis alarm harga di chart. Digeser untuk memindahkannya, silang untuk menghapusnya. */
export function useAlarmLayer({ sym, on, digits, candles }: { sym: Symbol4; on: boolean; digits: number; candles: Candle[] }) {
  const { say } = useUi();
  const act = useActions();
  const lock = useLock();
  const busy = useBusy();
  const data = useAlarms().data?.items;
  const [move, setMove] = useState<{ id: string; at: string } | null>(null);
  const grab = useRef<{ id: string; y: number; from: number; moved: boolean } | null>(null);
  useEffect(() => setMove(null), [sym]);
  const items = on ? waiting(data).filter((a) => symbolOf(a.instrument) === sym) : [];
  const at = (a: { id: string; price: string }) => (move?.id === a.id ? move.at : a.price);
  const why = (id: string) => lock ?? (busy.has(slots.alarm(id)) ? "Perubahan sebelumnya masih diproses." : null);

  const save = async (a: { id: string; price: string }, next: string) => {
    if (!sameDecimal(next, a.price, digits)) await act.moveAlarm(a.id, next);
    setMove(null);
  };
  const pull = (g: ChartGeometry, a: (typeof items)[number]) => {
    const end = (done: boolean) => {
      const s = grab.current;
      if (s?.id !== a.id) return;
      grab.current = null;
      if (done && s.moved) void save(a, at(a));
      else setMove(null);
    };
    return {
      onPointerDown: (e: PointerEvent<HTMLElement>) => {
        e.stopPropagation();
        if (!e.isPrimary || e.button) return;
        const no = why(a.id);
        if (no) return say(no);
        e.currentTarget.setPointerCapture(e.pointerId);
        grab.current = { id: a.id, y: e.clientY, from: g.y(Number(at(a))), moved: false };
      },
      onPointerMove: (e: PointerEvent<HTMLElement>) => {
        const s = grab.current;
        if (s?.id !== a.id || !e.isPrimary) return;
        const d = e.clientY - s.y;
        if (!s.moved && Math.abs(d) < TAP) return;
        s.moved = true;
        setMove({ id: a.id, at: fixed(g.price(Math.min(g.height - 2, Math.max(g.top + 2, s.from + d))), digits) });
      },
      onPointerUp: () => end(true),
      onPointerCancel: () => end(false),
    };
  };
  /* Dari keyboard: panah menggeser, Enter menyimpan, Escape membatalkan. */
  const keys = (a: (typeof items)[number]) => (e: KeyboardEvent<HTMLElement>) => {
    const d = { ArrowUp: 1, ArrowDown: -1 }[e.key];
    if (!d && !(move?.id === a.id && ["Enter", "Escape"].includes(e.key))) return;
    e.preventDefault();
    e.stopPropagation();
    const no = why(a.id);
    if (no) return say(no);
    if (d) setMove({ id: a.id, at: fixed(Number(at(a)) + d * 10 ** -digits * (e.shiftKey ? 100 : 10), digits) });
    else if (e.key === "Enter") void save(a, at(a));
    else setMove(null);
  };

  const layer = (g: ChartGeometry) => {
    const seen = items
      .map((a) => ({ a, y: g.y(Number(at(a))), h: GAP - 1 }))
      .filter((t) => t.y >= g.top && t.y <= g.height);
    if (!seen.length || g.focused) return null;
    /* Yang tidak muat labelnya tetap tampil sebagai garis, dan bisa dihapus dari daftar alarm. */
    const room = Math.max(1, Math.floor((g.height - g.top) / GAP));
    return (
      <>
        <svg width={g.width} height={g.height} style={{ position: "absolute", inset: 0, pointerEvents: "none" }} aria-hidden>
          {seen.map(({ a, y }) => (
            <line key={a.id} x1="0" x2={g.width} y1={y} y2={y} stroke={`var(${INK})`} strokeWidth={move?.id === a.id ? 2 : 1.4} strokeDasharray="2 3" />
          ))}
        </svg>
        {stack(seen.slice(0, room), g.top + 13, g.height - 13, GAP).map(({ a, ty }) => (
          <div key={a.id} className={cx("nx-lvl nx-num", move?.id === a.id && "is-moving")} style={{ top: ty, left: SIDE, color: `var(${INK})` }}>
            <span
              role="slider"
              tabIndex={0}
              aria-orientation="vertical"
              aria-label={`Alarm ${price(a.price, digits)}`}
              aria-valuenow={Number(at(a))}
              aria-valuetext={price(at(a), digits)}
              aria-disabled={!!why(a.id)}
              className="nx-lvl-grip"
              {...pull(g, a)}
              onKeyDown={keys(a)}
            >
              <Icon name="bell" size={14} />
            </span>
            <button
              type="button"
              className="nx-lvl-x"
              aria-label={`Hapus alarm ${price(a.price, digits)}`}
              onClick={() => {
                const no = why(a.id);
                if (no) say(no);
                else void act.removeAlarm(a.id);
              }}
            >
              <Icon name="close" size={14} />
            </button>
          </div>
        ))}
      </>
    );
  };

  /* Alarm yang jauh tidak ikut skala, supaya candle tidak menjadi gepeng. */
  const recent = candles.slice(-HOUR);
  const [lo, hi] = [Math.min(...recent.map((c) => c.l)), Math.max(...recent.map((c) => c.h))];
  return {
    layer,
    /* Selama digeser, skala memakai letak semula. */
    fit: items.map((a) => Number(a.price)).filter((p) => p > lo - (hi - lo) && p < hi + (hi - lo)),
    axis: items.map((a) => ({ price: Number(at(a)), v: INK })),
  };
}
