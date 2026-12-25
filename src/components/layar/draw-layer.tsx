"use client";

import { useCallback, useEffect, useState, type PointerEvent, type ReactNode } from "react";
import type { Candle, ChartGeometry, Symbol4 } from "@/components/ui/types";
import {
  FIB,
  indexOfTime,
  loadDrawings,
  saveDrawings,
  snap,
  timeOfIndex,
  type Drawing,
  type DrawTool,
  type Point,
} from "@/lib/desk/drawings";
import { percent, price } from "@/lib/format";

/** Riwayat gambar satu instrumen, dengan urungkan dan ulangi. */
export function useDrawings(sym: Symbol4) {
  const [s, set] = useState({ sym, list: [] as Drawing[], past: [] as Drawing[][], next: [] as Drawing[][] });
  useEffect(() => set({ sym, list: loadDrawings(sym), past: [], next: [] }), [sym]);
  const list = s.sym === sym ? s.list : [];
  const put = useCallback(
    (after: Drawing[]) => {
      saveDrawings(sym, after);
      set((v) => ({ sym, list: after, past: [...v.past, v.list], next: [] }));
    },
    [sym],
  );
  const step = (from: "past" | "next", to: "past" | "next") => {
    const after = s[from][s[from].length - 1];
    if (!after) return false;
    saveDrawings(sym, after);
    set({ ...s, list: after, [from]: s[from].slice(0, -1), [to]: [...s[to], s.list] });
    return true;
  };
  return {
    list,
    add: (d: Drawing) => put([...list, d]),
    undo: () => step("past", "next"),
    redo: () => step("next", "past"),
    clear: () => (list.length ? (put([]), true) : false),
  };
}

const REACH = 14;
export function DrawLayer({
  g,
  candles,
  step,
  digits,
  list,
  tool,
  magnet,
  onAdd,
}: {
  g: ChartGeometry;
  candles: Candle[];
  /** Lebar satu candle dalam detik. */
  step: number;
  digits: number;
  list: Drawing[];
  tool: DrawTool | null;
  magnet: boolean;
  onAdd: (d: Drawing) => void;
}) {
  const [draft, setDraft] = useState<{ tool: DrawTool; a: Point; b: Point; done?: boolean } | null>(null);
  useEffect(() => setDraft(null), [tool]);

  const at = (e: PointerEvent<SVGRectElement>): Point => {
    const box = e.currentTarget.getBoundingClientRect();
    const [x, y] = [e.clientX - box.left, e.clientY - box.top + g.top];
    const i = g.at(x);
    const p = g.price(Math.min(g.height, Math.max(g.top, y)));
    const reach = Math.abs(g.price(0) - g.price(REACH));
    return { t: timeOfIndex(candles, i, step), p: Number((magnet ? snap(candles[Math.round(i)], p, reach) : p).toFixed(digits)) };
  };
  const down = (e: PointerEvent<SVGRectElement>) => {
    if (!tool || !e.isPrimary) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    const a = at(e);
    setDraft({ tool, a, b: a });
  };
  const move = (e: PointerEvent<SVGRectElement>) => {
    if (!draft || draft.done || !e.isPrimary) return;
    const b = at(e);
    setDraft({ ...draft, b, ...(draft.tool === "hline" ? { a: b } : {}) });
  };
  const up = () => {
    if (!draft || draft.done) return;
    if (draft.tool === "measure") return setDraft({ ...draft, done: true });
    const { tool: kind, a, b } = draft;
    setDraft(null);
    /* Sentuhan tanpa geseran tidak menghasilkan garis atau kotak. */
    if (kind !== "hline" && a.t === b.t && a.p === b.p) return;
    onAdd({ id: `${Date.now()}`, tool: kind, a, b });
  };

  const x = (p: Point) => g.x(indexOfTime(candles, p.t, step));
  const f = (v: number) => price(v, digits);
  const shape = (d: { tool: DrawTool; a: Point; b: Point }, key: string): ReactNode => {
    const [xa, xb, ya, yb] = [x(d.a), x(d.b), g.y(d.a.p), g.y(d.b.p)];
    const [l, r, t, b] = [Math.min(xa, xb), Math.max(xa, xb), Math.min(ya, yb), Math.max(ya, yb)];
    const note = (text: string, nx: number, ny: number, fill = "var(--text)") => (
      <text x={Math.max(4, nx)} y={Math.max(g.top + 10, ny)} className="nx-axis" style={{ fill, fontWeight: 700 }}>
        {text}
      </text>
    );
    if (d.tool === "hline")
      return (
        <g key={key}>
          <line x1="0" x2={g.width} y1={ya} y2={ya} stroke="var(--info)" strokeWidth="1.5" />
          {note(f(d.a.p), 6, ya - 5, "var(--info)")}
        </g>
      );
    if (d.tool === "trendline")
      return <line key={key} x1={xa} y1={ya} x2={xb} y2={yb} stroke="var(--info)" strokeWidth="1.8" strokeLinecap="round" />;
    if (d.tool === "fib")
      return (
        <g key={key}>
          {FIB.map((q) => {
            const p = d.b.p + (d.a.p - d.b.p) * q;
            return (
              <g key={q}>
                <line
                  x1={l}
                  x2={Math.max(r, l + 40)}
                  y1={g.y(p)}
                  y2={g.y(p)}
                  stroke="var(--warn)"
                  strokeWidth="1.2"
                  opacity=".85"
                />
                {note(`${price(q, q % 1 ? 3 : 0)} ${f(p)}`, l, g.y(p) - 3, "var(--warn)")}
              </g>
            );
          })}
        </g>
      );
    const up = d.tool === "measure" ? d.b.p >= d.a.p : d.tool === "ob-bull";
    const color = d.tool === "rect" ? "var(--info)" : up ? "var(--up)" : "var(--down)";
    const diff = d.b.p - d.a.p;
    const bars = Math.round((d.b.t - d.a.t) / step);
    return (
      <g key={key}>
        <rect
          x={l}
          y={t}
          width={Math.max(1, r - l)}
          height={Math.max(1, b - t)}
          fill={color}
          fillOpacity=".14"
          stroke={color}
          strokeWidth="1.3"
        />
        {d.tool === "ob-bull" || d.tool === "ob-bear" ? note(up ? "OB Bullish" : "OB Bearish", l + 4, t + 13, color) : null}
        {d.tool === "measure"
          ? note(
              `${diff > 0 ? "+" : diff < 0 ? "-" : ""}${f(Math.abs(diff))} · ${percent((diff / d.a.p) * 100)} · ${Math.abs(bars)} candle`,
              l,
              t - 6,
              color,
            )
          : null}
      </g>
    );
  };

  return (
    <>
      <svg
        width={g.width}
        height={g.height - g.top}
        viewBox={`0 ${g.top} ${g.width} ${g.height - g.top}`}
        /* Canvas chart punya z-index sendiri. Saat menggambar, lapisan ini harus menerima sentuhan lebih dulu. */
        style={{ position: "absolute", left: 0, top: g.top, ...(tool ? { zIndex: 5 } : { pointerEvents: "none" }) }}
        role="img"
        aria-label={`${list.length} gambar di chart`}
      >
        {list.map((d) => shape(d, d.id))}
        {draft ? shape(draft, "draft") : null}
        {tool ? (
          <rect
            x="0"
            y={g.top}
            width={g.width}
            height={g.height - g.top}
            fill="transparent"
            style={{ cursor: "crosshair", touchAction: "none" }}
            onPointerDown={down}
            onPointerMove={move}
            onPointerUp={up}
            onPointerCancel={() => setDraft(null)}
            onClick={(e) => e.stopPropagation()}
          />
        ) : null}
      </svg>
    </>
  );
}
