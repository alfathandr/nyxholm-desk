"use client";

import { useCallback, useEffect, useRef, useState, type PointerEvent, type ReactNode } from "react";
import { IconButton } from "@/components/ui";
import type { Candle, ChartGeometry, Symbol4 } from "@/components/ui/types";
import {
  FIB,
  indexOfTime,
  isPlan,
  loadDrawings,
  planOf,
  pull,
  saveDrawings,
  shift,
  snap,
  timeOfIndex,
  type Drawing,
  type DrawTool,
  type Grip,
  type Plan,
  type Point,
} from "@/lib/desk/drawings";
import { percent, price } from "@/lib/format";
import { riskReward } from "@/lib/pnl";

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
    change: (d: Drawing) => put(list.map((x) => (x.id === d.id ? d : x))),
    remove: (id: string) => put(list.filter((x) => x.id !== id)),
    undo: () => step("past", "next"),
    redo: () => step("next", "past"),
    clear: () => (list.length ? (put([]), true) : false),
  };
}

const REACH = 14;
/** Perkiraan lebar satu huruf label. */
const CHAR = 5;
const NAME: Record<Drawing["tool"], string> = {
  hline: "Garis horizontal",
  trendline: "Garis tren",
  rect: "Kotak",
  fib: "Fibonacci",
  "ob-bull": "Order block bullish",
  "ob-bear": "Order block bearish",
};
type Shape = Omit<Drawing, "id" | "tool"> & { tool: DrawTool };
/** Tarikan yang sedang berjalan pada gambar yang sudah ada. */
interface Drag {
  from: Drawing;
  now: Drawing;
  grip: Grip | "move";
  x: number;
  y: number;
}

export function DrawLayer({
  g,
  candles,
  step,
  digits,
  list,
  tool,
  magnet,
  lot,
  money,
  onAdd,
  onChange,
  onRemove,
  onDone,
}: {
  g: ChartGeometry;
  candles: Candle[];
  /** Lebar satu candle dalam detik. */
  step: number;
  digits: number;
  list: Drawing[];
  tool: DrawTool | null;
  magnet: boolean;
  /** Lot yang sedang dipasang, sudah berupa teks. */
  lot: string;
  /** Untung atau rugi dalam mata uang akun dengan lot itu. Null bila server belum mengirim datanya. */
  money: (side: "buy" | "sell", entry: number, exit: number) => string | null;
  onAdd: (d: Drawing) => void;
  onChange: (d: Drawing) => void;
  onRemove: (id: string) => void;
  /** Alat selesai atau dibatalkan. */
  onDone: () => void;
}) {
  const svg = useRef<SVGSVGElement>(null);
  const [draft, setDraft] = useState<{ tool: DrawTool; a: Point; b: Point } | null>(null);
  /* Hasil penggaris tetap terlihat sampai chart ditekan lagi. */
  const [ruler, setRuler] = useState<{ a: Point; b: Point } | null>(null);
  const [picked, setPicked] = useState<string | null>(null);
  const [drag, setDrag] = useState<Drag | null>(null);
  useEffect(() => {
    if (!tool) return;
    setDraft(null);
    setRuler(null);
    setPicked(null);
  }, [tool]);
  const chosen = list.find((d) => d.id === picked);

  /* Tekan ruang kosong untuk melepas pilihan dan menutup penggaris. Menggeser chart tidak melepasnya. */
  useEffect(() => {
    if (!picked && !ruler) return;
    let [x, y] = [-99, -99];
    const down = (e: globalThis.PointerEvent) => {
      [x, y] = e.target instanceof HTMLCanvasElement ? [e.clientX, e.clientY] : [-99, -99];
    };
    const up = (e: globalThis.PointerEvent) => {
      if (Math.hypot(e.clientX - x, e.clientY - y) > 4) return;
      setPicked(null);
      setRuler(null);
    };
    window.addEventListener("pointerdown", down);
    window.addEventListener("pointerup", up);
    return () => {
      window.removeEventListener("pointerdown", down);
      window.removeEventListener("pointerup", up);
    };
  }, [picked, ruler]);
  useEffect(() => {
    if (!picked && !ruler && !tool) return;
    const on = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLElement && e.target.closest("input, textarea, [contenteditable], [role=dialog]")) return;
      if (e.key === "Escape") {
        setPicked(null);
        setRuler(null);
        setDraft(null);
        if (tool) onDone();
      } else if ((e.key === "Delete" || e.key === "Backspace") && picked) {
        e.preventDefault();
        onRemove(picked);
        setPicked(null);
      }
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [picked, ruler, tool, onDone, onRemove]);

  const round = (p: number) => Number(p.toFixed(digits));
  const where = (e: PointerEvent) => {
    const box = svg.current!.getBoundingClientRect();
    return { x: e.clientX - box.left, y: e.clientY - box.top + g.top };
  };
  const at = (e: PointerEvent): Point => {
    const { x, y } = where(e);
    const i = g.at(x);
    const p = g.price(Math.min(g.height, Math.max(g.top, y)));
    const reach = Math.abs(g.price(0) - g.price(REACH));
    return { t: timeOfIndex(candles, i, step), p: round(magnet ? snap(candles[Math.round(i)], p, reach) : p) };
  };
  const tidy = (d: Drawing): Drawing => ({
    ...d,
    a: { ...d.a, p: round(d.a.p) },
    b: { ...d.b, p: round(d.b.p) },
    ...(isPlan(d) ? { sl: round(d.sl), tp: round(d.tp) } : {}),
  });
  /** Order block dari satu tekanan memakai seperdelapan tinggi chart sebagai SL dan seperempat lebarnya, cukup untuk labelnya. */
  const plan = (kind: Plan["tool"], a: Point, b: Point): Omit<Plan, "id"> => {
    const wide = Math.max(8, Math.ceil(g.at(Math.max(130, g.plot * 0.25)) - g.at(0)));
    const from = indexOfTime(candles, a.t, step);
    const to = a.t === b.t ? { t: timeOfIndex(candles, from + wide, step), p: b.p } : b;
    return tidy({ id: "", ...planOf(kind, a, to, Math.abs(g.price(g.top) - g.price(g.height)) / 8) }) as Plan;
  };

  const down = (e: PointerEvent<SVGRectElement>) => {
    if (!tool || !e.isPrimary || e.button) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    const a = at(e);
    setDraft({ tool, a, b: a });
  };
  const move = (e: PointerEvent<SVGRectElement>) => {
    if (!draft || !e.isPrimary) return;
    const b = at(e);
    setDraft({ ...draft, b, ...(draft.tool === "hline" ? { a: b } : {}) });
  };
  const up = () => {
    if (!draft) return;
    const { tool: kind, a, b } = draft;
    setDraft(null);
    const tap = a.t === b.t && a.p === b.p;
    if (kind === "ob-bull" || kind === "ob-bear") {
      const d = { ...plan(kind, a, b), id: `${Date.now()}` };
      onAdd(d);
      return setPicked(d.id);
    }
    /* Sentuhan tanpa geseran tidak menghasilkan garis, kotak, atau ukuran. */
    if (kind !== "hline" && tap) return;
    if (kind === "measure") {
      onDone();
      return setRuler({ a, b });
    }
    const id = `${Date.now()}`;
    onAdd({ id, tool: kind, a, b });
    setPicked(id);
  };

  /* Memindahkan gambar atau menarik pegangannya. Disimpan sekali saat dilepas, jadi satu tarikan satu langkah urungkan. */
  const grab = (d: Drawing, grip: Drag["grip"]) => ({
    onPointerDown: (e: PointerEvent<SVGElement>) => {
      if (tool || !e.isPrimary || e.button) return;
      e.stopPropagation();
      e.currentTarget.setPointerCapture(e.pointerId);
      setPicked(d.id);
      setDrag({ from: d, now: d, grip, ...where(e) });
    },
    onPointerMove: (e: PointerEvent<SVGElement>) => {
      if (!drag || !e.isPrimary) return;
      if (drag.grip !== "move") return setDrag({ ...drag, now: tidy(pull(drag.from, drag.grip, at(e), 10 ** -digits)) });
      const { x, y } = where(e);
      if (drag.now === drag.from && Math.hypot(x - drag.x, y - drag.y) < 3) return;
      const bars = Math.round(g.at(x) - g.at(drag.x));
      const time = (t: number) => timeOfIndex(candles, indexOfTime(candles, t, step) + bars, step);
      setDrag({ ...drag, now: tidy(shift(drag.from, time, g.price(y) - g.price(drag.y))) });
    },
    onPointerUp: () => {
      if (drag && drag.now !== drag.from) onChange(drag.now);
      setDrag(null);
    },
    onPointerCancel: () => setDrag(null),
    onClick: (e: { stopPropagation: () => void }) => e.stopPropagation(),
  });

  const x = (p: Point) => g.x(indexOfTime(candles, p.t, step));
  const f = (v: number) => price(v, digits);
  /** Teks rata kiri, digeser secukupnya supaya tidak keluar dari chart. */
  const note = (text: string, nx: number, ny: number, fill = "var(--text)") => (
    <text
      x={Math.max(4, Math.min(nx, g.width - 4 - text.length * CHAR))}
      y={Math.min(g.height - 5, Math.max(g.top + 12, ny))}
      className="nx-axis nx-drawnote"
      style={{ fill, pointerEvents: "none" }}
    >
      {text}
    </text>
  );
  const planShape = (d: Omit<Plan, "id">): ReactNode => {
    const side = d.tool === "ob-bull" ? "buy" : "sell";
    const [l, r] = [x(d.a), Math.max(x(d.a) + 8, x(d.b))];
    const [entry, sl, tp] = [g.y(d.a.p), g.y(d.sl), g.y(d.tp)];
    const zone = (to: number, color: string) => (
      <rect
        x={l}
        y={Math.min(entry, to)}
        width={r - l}
        height={Math.max(1, Math.abs(to - entry))}
        fill={color}
        fillOpacity=".2"
        stroke={color}
        strokeOpacity=".7"
      />
    );
    const line = (head: string, p: number) => [head, f(p), money(side, d.a.p, p)].filter(Boolean).join(" · ");
    const outside = (y: number) => (y < entry ? y - 6 : y + 15);
    const rr = riskReward(side, d.a.p, d.sl, d.tp);
    const head = `${side === "buy" ? "Buy" : "Sell"} ${f(d.a.p)}`;
    const ratio = rr === null ? null : `1 : ${price(rr, 1)}`;
    /* Label entry tidak boleh keluar dari kotaknya, jadi dipilih yang terpanjang yang masih muat. */
    const label = [[head, `${lot} lot`, ratio], [head, ratio], [head]]
      .map((v) => v.filter(Boolean).join(" · "))
      .find((v) => v.length * CHAR + 10 <= r - l);
    return (
      <>
        {zone(tp, "var(--up)")}
        {zone(sl, "var(--down)")}
        <line x1={l} x2={r} y1={entry} y2={entry} stroke="var(--text)" strokeWidth="1.5" />
        {note(line("TP", d.tp), l + 8, outside(tp), "var(--up)")}
        {note(line("SL", d.sl), l + 8, outside(sl), "var(--down)")}
        {Math.abs(tp - entry) > 22 && label ? note(label, l + 8, tp < entry ? entry - 6 : entry + 15) : null}
      </>
    );
  };
  const rulerShape = (a: Point, b: Point): ReactNode => {
    const [xa, xb, ya, yb] = [x(a), x(b), g.y(a.p), g.y(b.p)];
    const diff = b.p - a.p;
    const [side, color] = diff >= 0 ? (["buy", "var(--up)"] as const) : (["sell", "var(--down)"] as const);
    const gain = money(side, a.p, b.p);
    const bars = Math.round((b.t - a.t) / step);
    const turn = (Math.atan2(yb - ya, xb - xa) * 180) / Math.PI;
    const top = diff >= 0;
    const left = Math.min(xa, xb) + 6;
    return (
      <>
        <rect
          x={Math.min(xa, xb)}
          y={Math.min(ya, yb)}
          width={Math.max(1, Math.abs(xb - xa))}
          height={Math.max(1, Math.abs(yb - ya))}
          fill={color}
          fillOpacity=".12"
        />
        <line x1={xa} y1={ya} x2={xb} y2={yb} stroke={color} strokeWidth="1.8" />
        <circle cx={xa} cy={ya} r="4" fill={color} />
        <path d="M0 0L-10 -5L-10 5Z" fill={color} transform={`translate(${xb} ${yb}) rotate(${turn})`} />
        {note(
          gain ? `${gain} · ${side === "buy" ? "Buy" : "Sell"} ${lot} lot` : `${side === "buy" ? "Buy" : "Sell"} ${lot} lot`,
          left,
          Math.max(top ? yb - 24 : 0, top ? g.top + 12 : Math.min(yb + 16, g.height - 21)),
          color,
        )}
        {note(
          `${diff > 0 ? "+" : diff < 0 ? "-" : ""}${f(Math.abs(diff))} · ${percent((diff / a.p) * 100)} · ${Math.abs(bars)} candle`,
          left,
          Math.max(top ? yb - 8 : 0, top ? g.top + 28 : Math.min(yb + 32, g.height - 5)),
          "var(--text)",
        )}
      </>
    );
  };
  const shape = (d: Shape): ReactNode => {
    if (d.tool === "measure") return rulerShape(d.a, d.b);
    const own = d as Drawing;
    if (isPlan(own)) return planShape(own);
    const [xa, xb, ya, yb] = [x(d.a), x(d.b), g.y(d.a.p), g.y(d.b.p)];
    const [l, r, t, b] = [Math.min(xa, xb), Math.max(xa, xb), Math.min(ya, yb), Math.max(ya, yb)];
    if (d.tool === "hline")
      return (
        <>
          <line x1="0" x2={g.width} y1={ya} y2={ya} stroke="var(--info)" strokeWidth="1.5" />
          {note(f(d.a.p), 6, ya - 5, "var(--info)")}
        </>
      );
    if (d.tool === "trendline")
      return <line x1={xa} y1={ya} x2={xb} y2={yb} stroke="var(--info)" strokeWidth="1.8" strokeLinecap="round" />;
    if (d.tool === "fib")
      return FIB.map((q) => {
        const p = d.b.p + (d.a.p - d.b.p) * q;
        return (
          <g key={q}>
            <line x1={l} x2={Math.max(r, l + 40)} y1={g.y(p)} y2={g.y(p)} stroke="var(--warn)" strokeWidth="1.2" opacity=".85" />
            {note(`${price(q, q % 1 ? 3 : 0)} ${f(p)}`, l, g.y(p) - 3, "var(--warn)")}
          </g>
        );
      });
    return (
      <rect
        x={l}
        y={t}
        width={Math.max(1, r - l)}
        height={Math.max(1, b - t)}
        fill="var(--info)"
        fillOpacity=".14"
        stroke="var(--info)"
        strokeWidth="1.3"
      />
    );
  };
  /** Batas gambar di layar, untuk area sentuh dan letak tombol hapus. */
  const bounds = (d: Drawing) => {
    const xs = d.tool === "hline" ? [0, g.width] : [x(d.a), x(d.b)];
    const ys = (isPlan(d) ? [d.sl, d.tp] : [d.a.p, d.b.p]).map(g.y);
    return { l: Math.min(...xs), r: Math.max(...xs), t: Math.min(...ys), b: Math.max(...ys) };
  };
  const touch = (d: Drawing) => {
    const live = { ...grab(d, "move"), style: { pointerEvents: "all", cursor: "move", touchAction: "none" } as const };
    const q = bounds(d);
    if (d.tool === "trendline")
      return (
        <line
          x1={x(d.a)}
          y1={g.y(d.a.p)}
          x2={x(d.b)}
          y2={g.y(d.b.p)}
          stroke="transparent"
          strokeWidth="18"
          {...live}
          style={{ ...live.style, pointerEvents: "stroke" }}
        />
      );
    const pad = d.tool === "hline" ? 9 : 2;
    return (
      <rect x={q.l} y={q.t - pad} width={Math.max(8, q.r - q.l)} height={q.b - q.t + pad * 2} fill="transparent" {...live} />
    );
  };
  const grips = (d: Drawing): [Grip, number, number, string][] => {
    if (d.tool === "hline") return [];
    const [xa, xb, ya, yb] = [x(d.a), x(d.b), g.y(d.a.p), g.y(d.b.p)];
    if (isPlan(d))
      return [
        ["a", xa, ya, "Entry"],
        ["right", Math.max(xa + 8, xb), ya, "Lebar"],
        ["tp", (xa + Math.max(xa + 8, xb)) / 2, g.y(d.tp), "Take Profit"],
        ["sl", (xa + Math.max(xa + 8, xb)) / 2, g.y(d.sl), "Stop Loss"],
      ];
    const ends: [Grip, number, number, string][] = [
      ["a", xa, ya, "Titik awal"],
      ["b", xb, yb, "Titik akhir"],
    ];
    return d.tool === "trendline" ? ends : [...ends, ["ab", xa, yb, "Sudut"], ["ba", xb, ya, "Sudut"]];
  };
  const CURSOR: Partial<Record<Grip, string>> = { tp: "ns-resize", sl: "ns-resize", right: "ew-resize" };

  const live = (d: Drawing) => (drag?.from.id === d.id ? drag.now : d);
  const bar = chosen && !drag ? bounds(chosen) : null;
  return (
    <>
      <svg
        ref={svg}
        width={g.width}
        height={g.height - g.top}
        viewBox={`0 ${g.top} ${g.width} ${g.height - g.top}`}
        style={{ position: "absolute", left: 0, top: g.top, pointerEvents: "none", zIndex: tool || drag ? 5 : 1 }}
        role="img"
        aria-label={`${list.length} gambar di chart`}
      >
        {list.map((s) => {
          const d = live(s);
          return (
            <g key={d.id} data-drawing={d.tool}>
              {shape(d)}
              {/* Pegangan tidak berpindah induk selama ditarik, supaya tarikan tidak terputus. */}
              {touch(d)}
              {d.id === picked
                ? grips(d).map(([k, cx, cy, label]) => (
                    <g
                      key={k}
                      data-grip={k}
                      {...grab(d, k)}
                      style={{ pointerEvents: "all", cursor: CURSOR[k] ?? "grab", touchAction: "none" }}
                    >
                      <title>{label}</title>
                      <circle cx={cx} cy={cy} r="16" fill="transparent" />
                      <circle cx={cx} cy={cy} r="5" fill="var(--canvas)" stroke="var(--text)" strokeWidth="2" />
                    </g>
                  ))
                : null}
            </g>
          );
        })}
        {draft
          ? shape(draft.tool === "ob-bull" || draft.tool === "ob-bear" ? plan(draft.tool, draft.a, draft.b) : { ...draft })
          : null}
        {ruler ? <g data-drawing="measure">{rulerShape(ruler.a, ruler.b)}</g> : null}
        {tool ? (
          <rect
            x="0"
            y={g.top}
            width={g.width}
            height={g.height - g.top}
            fill="transparent"
            style={{ cursor: "crosshair", touchAction: "none", pointerEvents: "all" }}
            onPointerDown={down}
            onPointerMove={move}
            onPointerUp={up}
            onPointerCancel={() => setDraft(null)}
            onClick={(e) => e.stopPropagation()}
          />
        ) : null}
      </svg>
      {chosen && bar ? (
        <div
          className="nx-drawbar"
          role="group"
          aria-label={NAME[chosen.tool]}
          style={{
            left: Math.min(g.width - 28, Math.max(28, (bar.l + bar.r) / 2)),
            top: bar.t - g.top > 72 ? bar.t - 68 : Math.min(g.height - 48, bar.b + 24),
          }}
        >
          <IconButton
            variant="ghost"
            icon="trash"
            label={`Hapus ${NAME[chosen.tool]}`}
            onClick={() => {
              onRemove(chosen.id);
              setPicked(null);
            }}
          />
        </div>
      ) : null}
    </>
  );
}
