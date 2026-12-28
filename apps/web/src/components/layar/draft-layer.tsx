"use client";

import { useRef, useState, type KeyboardEvent, type PointerEvent } from "react";
import { cx, Icon } from "@/components/ui/base";
import { stack } from "@/components/ui/chart-math";
import type { Candle, ChartGeometry, Symbol4 } from "@/components/ui/types";
import { fixed } from "@/lib/decimal";
import { cash, valueAt, type Desk } from "@/lib/desk/base";
import { lot, price } from "@/lib/format";
import { riskReward } from "@/lib/pnl";

/** Nilai yang belum disentuh mengikuti harga. Yang sudah diubah pengguna tetap. Null berarti tanpa level itu. */
export interface Draft {
  sym: Symbol4;
  side: "buy" | "sell";
  type: "market" | "limit" | "stop";
  price?: string;
  sl?: string | null | undefined;
  tp?: string | null | undefined;
}

type DraftGrip = "price" | "sl" | "tp";
const NAME: Record<DraftGrip, string> = { price: "Harga entry", sl: "Stop Loss", tp: "Take Profit" };
const HEAD: Record<DraftGrip, string> = { price: "Entry", sl: "SL", tp: "TP" };
const INK: Record<DraftGrip, string> = { price: "--info", sl: "--chart-sl", tp: "--chart-tp" };
const TAP = 4;
const GAP = 28;
const HOUR = 120;

/**
 * Garis pratinjau order baru (Entry, SL, TP) yang bisa digeser langsung di chart sebelum order dikirim.
 * Bila mode hitung lot dari risiko aktif, menggeser garis SL langsung menghitung ulang ukuran lot di tiket.
 */
export function useDraftLayer(o: {
  sym: Symbol4;
  on: boolean;
  desk: Desk;
  digits: number;
  side: "buy" | "sell";
  type: "market" | "limit" | "stop";
  entry: string;
  sl: string | null;
  tp: string | null;
  lots: number;
  candles: Candle[];
  onChange: (patch: Partial<Draft>) => void;
}) {
  const { sym, on, desk, digits, side, type, entry, sl, tp, lots, candles, onChange } = o;
  const [dragging, setDragging] = useState<DraftGrip | null>(null);
  const grab = useRef<{ grip: DraftGrip; fromY: number; atY: number; moved: boolean } | null>(null);

  const entryNum = Number(entry);
  const validEntry = on && Number.isFinite(entryNum) && entryNum > 0;
  const slNum = sl !== null ? Number(sl) : null;
  const tpNum = tp !== null ? Number(tp) : null;

  const lines: { grip: DraftGrip; at: string; num: number; draggable: boolean }[] = [];
  if (validEntry) {
    lines.push({ grip: "price", at: entry, num: entryNum, draggable: type !== "market" });
    if (sl !== null && slNum !== null && Number.isFinite(slNum) && slNum > 0)
      lines.push({ grip: "sl", at: sl, num: slNum, draggable: true });
    if (tp !== null && tpNum !== null && Number.isFinite(tpNum) && tpNum > 0)
      lines.push({ grip: "tp", at: tp, num: tpNum, draggable: true });
  }

  const updateGrip = (grip: DraftGrip, next: string | null) => {
    if (grip === "price") {
      if (next !== null) onChange({ price: next });
    } else if (grip === "sl") {
      onChange({ sl: next });
    } else {
      onChange({ tp: next });
    }
  };

  const pull = (g: ChartGeometry, grip: DraftGrip, current: number, draggable: boolean) => {
    if (!draggable) return {};
    const finish = () => {
      if (grab.current?.grip === grip) grab.current = null;
      setDragging((cur) => (cur === grip ? null : cur));
    };
    return {
      onPointerDown: (e: PointerEvent<HTMLElement>) => {
        e.stopPropagation();
        if (!e.isPrimary || e.button) return;
        e.currentTarget.setPointerCapture(e.pointerId);
        grab.current = { grip, fromY: g.y(current), atY: e.clientY, moved: false };
        setDragging(grip);
      },
      onPointerMove: (e: PointerEvent<HTMLElement>) => {
        const s = grab.current;
        if (!s || s.grip !== grip || !e.isPrimary) return;
        const dy = e.clientY - s.atY;
        if (!s.moved && Math.abs(dy) < TAP) return;
        s.moved = true;
        const y = Math.min(g.height - 2, Math.max(g.top + 2, s.fromY + dy));
        const nextPrice = g.price(y);
        if (Number.isFinite(nextPrice) && nextPrice > 0) updateGrip(grip, fixed(nextPrice, digits));
      },
      onPointerUp: finish,
      onPointerCancel: finish,
    };
  };

  const keys = (grip: DraftGrip, current: number, draggable: boolean) => (e: KeyboardEvent<HTMLElement>) => {
    if (!draggable) return;
    const dir = { ArrowUp: 1, ArrowDown: -1 }[e.key];
    if (!dir) return;
    e.preventDefault();
    e.stopPropagation();
    const step = 10 ** -digits * (e.shiftKey ? 100 : 10);
    const next = Math.max(10 ** -digits, current + dir * step);
    updateGrip(grip, fixed(next, digits));
  };

  const rr = validEntry && slNum !== null && tpNum !== null ? riskReward(side, entryNum, slNum, tpNum) : null;
  const labelFor = (grip: DraftGrip, at: string) => {
    if (grip === "price") {
      const sideLabel = side === "buy" ? "Buy" : "Sell";
      const typeLabel = type === "market" ? "" : type === "limit" ? " Limit" : " Stop";
      return `${sideLabel}${typeLabel} ${lot(lots)} lot`;
    }
    const v = lots > 0 ? valueAt(desk, { symbol: sym, side, entry, price: at, volume: lots }) : null;
    const moneyText = cash(desk, v);
    if (grip === "tp" && rr !== null) return `${moneyText} · 1:${price(rr, 1)}`;
    return moneyText;
  };

  const layer = (g: ChartGeometry) => {
    if (!validEntry || g.focused) return null;
    const clampY = (p: number) => Math.min(g.height, Math.max(g.top, g.y(p)));
    const near = (p: number) => {
      const y = g.y(p);
      return y >= g.top && y <= g.height;
    };
    const d = side === "buy" ? 1 : -1;
    const slValid = slNum !== null && (entryNum - slNum) * d > 0;
    const tpValid = tpNum !== null && (tpNum - entryNum) * d > 0;
    const yEntry = clampY(entryNum);
    const ySl = slNum !== null ? clampY(slNum) : null;
    const yTp = tpNum !== null ? clampY(tpNum) : null;

    const tags = lines
      .filter((l) => near(l.num))
      .map((l) => ({ ...l, y: g.y(l.num), h: GAP - 1 }));

    return (
      <>
        <svg width={g.width} height={g.height} style={{ position: "absolute", inset: 0, pointerEvents: "none" }} aria-hidden>
          {slValid && ySl !== null ? (
            <rect
              x="0"
              y={Math.min(yEntry, ySl)}
              width={g.width}
              height={Math.abs(ySl - yEntry)}
              fill="var(--down)"
              fillOpacity={0.09}
            />
          ) : null}
          {tpValid && yTp !== null ? (
            <rect
              x="0"
              y={Math.min(yEntry, yTp)}
              width={g.width}
              height={Math.abs(yTp - yEntry)}
              fill="var(--up)"
              fillOpacity={0.09}
            />
          ) : null}
          {lines
            .filter((l) => near(l.num))
            .map((l) => (
              <line
                key={l.grip}
                x1="0"
                x2={g.width}
                y1={g.y(l.num)}
                y2={g.y(l.num)}
                stroke={`var(${INK[l.grip]})`}
                strokeWidth={dragging === l.grip ? 2.2 : 1.5}
                strokeDasharray={l.grip === "price" && type === "market" ? "2 4" : "5 4"}
              />
            ))}
        </svg>
        {stack(tags, g.top + 13, g.height - 13, GAP).map((l) => {
          const text = labelFor(l.grip, l.at);
          return (
            <div
              key={l.grip}
              className={cx("nx-lvl nx-lvl-draft nx-num", dragging === l.grip && "is-moving")}
              style={{ top: l.ty, color: `var(${INK[l.grip]})` }}
            >
              <span
                role={l.draggable ? "slider" : "status"}
                tabIndex={l.draggable ? 0 : undefined}
                aria-orientation={l.draggable ? "vertical" : undefined}
                aria-label={`Pratinjau ${NAME[l.grip]} ${sym}`}
                aria-valuenow={l.draggable ? l.num : undefined}
                aria-valuetext={l.draggable ? `${price(l.at, digits)}, ${text}` : undefined}
                className={l.draggable ? "nx-lvl-grip" : undefined}
                style={l.draggable ? undefined : { display: "flex", gap: 6 }}
                {...pull(g, l.grip, l.num, l.draggable)}
                onKeyDown={keys(l.grip, l.num, l.draggable)}
              >
                <b>{HEAD[l.grip]}</b>
                <span className="nx-lvl-text">{text}</span>
              </span>
              {l.grip !== "price" ? (
                <button
                  type="button"
                  className="nx-lvl-x"
                  aria-label={`Hapus pratinjau ${NAME[l.grip]}`}
                  onClick={() => updateGrip(l.grip, null)}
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

  const recent = candles.slice(-HOUR);
  const [lo, hi] = recent.length
    ? [Math.min(...recent.map((c) => c.l)), Math.max(...recent.map((c) => c.h))]
    : [0, 0];
  const fit = dragging
    ? []
    : lines
        .map((l) => l.num)
        .filter((p) => !recent.length || (p > lo - (hi - lo) && p < hi + (hi - lo)));
  const axis = lines.map((l) => ({ price: l.num, v: INK[l.grip] }));

  return { layer, fit, axis };
}
