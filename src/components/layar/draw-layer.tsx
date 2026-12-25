"use client";

import { useCallback, useEffect, useRef, useState, type PointerEvent, type ReactNode } from "react";
import { IconButton } from "@/components/ui/base";
import { volumeByPrice } from "@/components/ui/chart-math";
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
  type Space,
} from "@/lib/desk/drawings";
import type { ShownSetup } from "./setups";
import { HINT_NAME, signalEnd, type Signal } from "@/lib/desk/signal";
import { percent, price } from "@/lib/format";
import { riskReward } from "@/lib/pnl";

/** Riwayat gambar satu instrumen, dengan urungkan dan ulangi. */
export function useDrawings(sym: Symbol4, space: Space = "") {
  const [s, set] = useState({ sym, list: [] as Drawing[], past: [] as Drawing[][], next: [] as Drawing[][] });
  useEffect(() => set({ sym, list: loadDrawings(sym, space), past: [], next: [] }), [sym, space]);
  const list = s.sym === sym ? s.list : [];
  const put = useCallback(
    (after: Drawing[]) => {
      saveDrawings(sym, after, space);
      set((v) => ({ sym, list: after, past: [...v.past, v.list], next: [] }));
    },
    [sym, space],
  );
  const step = (from: "past" | "next", to: "past" | "next") => {
    const after = s[from][s[from].length - 1];
    if (!after) return false;
    saveDrawings(sym, after, space);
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
  frvp: "Fixed Range Volume Profile",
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
  signal,
  note: status,
  onHide,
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
  /** Rekomendasi entry, atau setup dari pola candle yang ditekan. */
  signal?: Signal | ShownSetup | null;
  /** Keterangan saat tidak ada kotak yang tampil. */
  note?: string | null;
  /** Menutup kotak rekomendasi. */
  onHide?: () => void;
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
    if (kind !== "hline" && (tap || (kind === "frvp" && a.t === b.t))) return;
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
  const zones = (d: { a: Point; b: Point; sl: number; tp: number | null }, dash?: string) => {
    const [l, r] = [x(d.a), Math.max(x(d.a) + 8, x(d.b))];
    const [entry, sl, tp] = [g.y(d.a.p), g.y(d.sl), d.tp === null ? null : g.y(d.tp)];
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
        strokeDasharray={dash}
      />
    );
    const boxes = (
      <>
        {tp === null ? null : zone(tp, "var(--up)")}
        {zone(sl, "var(--down)")}
        <line x1={l} x2={r} y1={entry} y2={entry} stroke="var(--text)" strokeWidth="1.5" />
      </>
    );
    return { l, r, entry, sl, tp, boxes };
  };
  const planShape = (d: Omit<Plan, "id">): ReactNode => {
    const side = d.tool === "ob-bull" ? "buy" : "sell";
    const { l, r, entry, sl, tp, boxes } = zones(d);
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
        {boxes}
        {note(line("TP", d.tp), l + 8, outside(tp!), "var(--up)")}
        {note(line("SL", d.sl), l + 8, outside(sl), "var(--down)")}
        {Math.abs(tp! - entry) > 22 && label ? note(label, l + 8, tp! < entry ? entry - 6 : entry + 15) : null}
      </>
    );
  };
  /**
   * Rekomendasi memakai kotak yang sama dengan order block, tepinya putus-putus. Namanya di atas atau di bawah
   * kotak supaya tidak menutupi candle, dan label SL serta TP di kirinya, karena di kanan ada nama level dan harga.
   */
  const signalShape = (s: Signal | ShownSetup, part: "box" | "close" = "box"): ReactNode => {
    const setup = "be" in s ? s : null;
    const { l, r, entry, sl, tp, boxes } = zones(
      {
        a: { t: s.at, p: s.entry },
        b: { t: setup?.end ? Math.max(setup.end, s.at + 8 * step) : signalEnd(s.at, candles, step), p: s.entry },
        sl: s.sl,
        tp: s.tp,
      },
      "5 3",
    );
    if (r < 0 || l > g.width) return null;
    const rr = s.tp === null ? null : riskReward(s.side, s.entry, s.sl, s.tp);
    const act = `${s.side === "buy" ? "Buy" : "Sell"} ${f(s.entry)}`;
    const ratio = rr === null ? "" : ` · 1 : ${price(rr, 1)}`;
    const be = setup ? g.y(setup.be) : null;
    /* Label tidak saling menimpa saat jaraknya sempit. */
    const apart = (y: number) => (y < entry ? Math.min(y, entry - 15) : Math.max(y, entry + 15));
    /* Label SL dari pola berada di kiri penanda dan nama polanya. */
    const left = setup ? Math.min(l, x({ t: setup.from, p: 0 }) - 32) : l;
    const beside = (text: string[], y: number, fill?: string, l0 = l) => {
      const fit = text.find((v) => v.length * 6 + 12 <= l0);
      const at = Math.min(g.height - 5, Math.max(g.top + 12, y + 4));
      return fit ? (
        <text x={l0 - 6} y={at} textAnchor="end" className="nx-axis nx-drawnote" style={{ fill: fill ?? "var(--text)" }}>
          {fit}
        </text>
      ) : (
        note(text.at(-1)!, Math.max(l, 0) + 8, at, fill)
      );
    };
    const line = (head: string, p: number) => {
      const cash = money(s.side, s.entry, p);
      return [...(cash ? [`${head} · ${f(p)} · ${cash}`] : []), `${head} · ${f(p)}`];
    };
    const [high, low] = [Math.min(entry, sl, tp ?? entry), Math.max(entry, sl, tp ?? entry)];
    const close = !setup && onHide;
    const size = (v: string) => v.length * 5.8 + 8;
    const head = setup ? setup.name : HINT_NAME;
    const tail = setup ? `${f(s.entry)}${ratio}` : `${act}${ratio}`;
    /* Satu baris bila muat dari tepi kiri kotak, selain itu dua baris supaya tidak melebar ke kiri. */
    const one = `${head}${setup ? " " : " · "}${tail}`;
    const title = Math.max(l, 4) + size(one) + (close ? 34 : 0) <= g.plot ? [one] : [head, tail];
    const tall = title.length * 13;
    const wide = Math.max(size(title[0]!) + (close ? 34 : 0), size(title[1] ?? ""));
    const room = { up: high - 12 - tall > g.top, down: low + 12 + tall < g.height };
    /* Kartu setup berada di sisi SL, jadi namanya di sisi TP. */
    const up = setup && s.side === "sell" ? !room.down && room.up : room.up || !room.down;
    const ny = Math.min(g.height + 8 - tall, Math.max(g.top + 12, up ? high + 1 - tall : low + 21));
    const nx = Math.max(4, Math.min(l, g.plot - wide));
    if (part === "close")
      return close ? (
        <div className="nx-hintclose" style={{ left: nx + size(title[0]!) - 14, top: ny - 26 }}>
          <IconButton variant="ghost" icon="close" label={`Tutup ${HINT_NAME}`} onClick={onHide} />
        </div>
      ) : null;
    return (
      <g {...(setup ? { "data-setup": s.side } : { "data-signal": s.side })}>
        {boxes}
        {setup && be !== null ? (
          <>
            <line x1={l} x2={r} y1={be} y2={be} stroke="var(--info)" strokeWidth="1.5" strokeDasharray="4 3" />
            {/* Label BE mengalah bila jaraknya ke entry atau TP terlalu sempit. */}
            {Math.abs(be - entry) >= 15 && (tp === null || Math.abs(apart(tp) - be) >= 15)
              ? beside([`BE · ${f(setup.be)}`], be, "var(--info)")
              : null}
          </>
        ) : null}
        {title.map((v, i) => (
          <text key={v} x={nx} y={ny + i * 13} className="nx-axis nx-drawnote" style={{ fill: "var(--text)" }}>
            {v}
          </text>
        ))}
        {tp === null || s.tp === null ? null : beside(line("TP", s.tp), apart(tp), "var(--up)")}
        {beside(line("SL", s.sl), apart(sl), "var(--down)", left)}
      </g>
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
  /** Volume per harga dari candle di dalam rentang. Batangnya mulai dari tepi kiri, paling panjang 60% lebar rentang. */
  const profile = (d: Shape) => {
    const [i, j] = [indexOfTime(candles, d.a.t, step), indexOfTime(candles, d.b.t, step)].sort((p, q) => p - q) as [
      number,
      number,
    ];
    const inside = candles.slice(Math.max(0, Math.round(i)), Math.max(0, Math.round(j) + 1));
    const rows = volumeByPrice(inside);
    const [l, r] = [g.x(i), g.x(j)];
    return { l, r, inside, rows, wide: (r - l) * 0.6, partial: i < -0.5 };
  };
  const profileShape = (d: Shape): ReactNode => {
    const { l, r, inside, rows, wide, partial } = profile(d);
    if (!rows.length)
      return (
        <>
          <rect x={l} y={g.top} width={Math.max(1, r - l)} height={g.height - g.top} fill="var(--info)" fillOpacity=".08" />
          {note(
            inside.length ? "Volume belum dikirim untuk instrumen ini" : "Di luar data chart",
            l + 6,
            g.top + 28,
            "var(--info)",
          )}
        </>
      );
    const area = rows.filter((q) => q.va);
    const poc = rows.find((q) => q.t === 1)!;
    const top = rows.at(-1)!.hi;
    const level = (name: string, p: number, dash?: string) => (
      <g key={name}>
        <line x1={l} x2={r} y1={g.y(p)} y2={g.y(p)} stroke="var(--warn)" strokeWidth="1.3" strokeDasharray={dash} />
        {note(`${name} ${f(p)}`, r + 5, g.y(p) + 4, "var(--warn)")}
      </g>
    );
    return (
      <>
        <rect x={l} y={g.y(top)} width={r - l} height={g.y(rows[0]!.lo) - g.y(top)} fill="var(--info)" fillOpacity=".06" />
        {[l, r].map((v, i) => (
          <line key={i} x1={v} x2={v} y1={g.y(top)} y2={g.y(rows[0]!.lo)} stroke="var(--info)" strokeOpacity=".6" />
        ))}
        {rows.map((q, i) => {
          const y = g.y(q.hi) + 0.5;
          const h = Math.max(1, g.y(q.lo) - g.y(q.hi) - 1);
          const w = q.t * wide;
          const up = (w * q.up) / (q.up + q.dn || 1);
          return (
            <g key={i} opacity={q.va ? 0.6 : 0.3}>
              <rect x={l} width={up} y={y} height={h} fill="var(--chart-candle-up)" />
              <rect x={l + up} width={Math.max(0, w - up)} y={y} height={h} fill="var(--chart-candle-down)" />
            </g>
          );
        })}
        {level("VAH", area.at(-1)!.hi, "4 3")}
        {level("POC", (poc.lo + poc.hi) / 2)}
        {level("VAL", area[0]!.lo, "4 3")}
        {partial ? note("Data awal rentang sudah tidak dimuat", l + 6, g.y(top) - 6, "var(--info)") : null}
      </>
    );
  };
  const shape = (d: Shape): ReactNode => {
    if (d.tool === "measure") return rulerShape(d.a, d.b);
    if (d.tool === "frvp") return profileShape(d);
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
    if (d.tool === "fib") {
      const taken: number[] = [];
      return FIB.map((q) => {
        const p = d.b.p + (d.a.p - d.b.p) * q;
        const y = g.y(p);
        /* Level di luar layar muncul di harganya sendiri saat chart digeser atau diperkecil. */
        if (p <= 0 || y < g.top + 14 || y > g.height - 2) return null;
        const free = taken.every((v) => Math.abs(v - y) >= 12);
        if (free) taken.push(y);
        return (
          <g key={q} data-fib={q}>
            <line
              x1={l}
              x2={Math.max(r, l + 40)}
              y1={y}
              y2={y}
              stroke="var(--warn)"
              strokeWidth={q === 1 ? 2 : 1.2}
              strokeDasharray={q > 1 ? "5 3" : undefined}
              opacity=".85"
            />
            {free ? note(`${price(q, q % 1 ? 3 : 0)} · ${f(p)}`, l + 10, y - 3, "var(--warn)") : null}
          </g>
        );
      });
    }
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
    if (d.tool === "frvp") {
      const { l, r, rows } = profile(d);
      return { l, r, t: rows.length ? g.y(rows.at(-1)!.hi) : g.top, b: rows.length ? g.y(rows[0]!.lo) : g.height };
    }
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
    /* Hanya bagian batangnya, supaya chart di dalam rentang tetap bisa digeser. */
    if (d.tool === "frvp") q.r = q.l + Math.max(24, (q.r - q.l) * 0.6);
    return (
      <rect x={q.l} y={q.t - pad} width={Math.max(8, q.r - q.l)} height={q.b - q.t + pad * 2} fill="transparent" {...live} />
    );
  };
  const grips = (d: Drawing): [Grip, number, number, string][] => {
    if (d.tool === "hline") return [];
    const [xa, xb, ya, yb] = [x(d.a), x(d.b), g.y(d.a.p), g.y(d.b.p)];
    if (d.tool === "frvp") {
      const q = bounds(d);
      const y = (q.t + q.b) / 2;
      return [
        ["a", xa, y, "Awal rentang"],
        ["b", xb, y, "Akhir rentang"],
      ];
    }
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
  const cursor = (d: Drawing, k: Grip) => (d.tool === "frvp" ? "ew-resize" : (CURSOR[k] ?? "grab"));

  const live = (d: Drawing) => (drag?.from.id === d.id ? drag.now : d);
  /* Saat rencana order dibuka, kotaknya tidak ditumpuk dengan rekomendasi. */
  const box = signal && !g.focused ? signal : null;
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
        {box ? signalShape(box) : null}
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
                      style={{ pointerEvents: "all", cursor: cursor(d, k), touchAction: "none" }}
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
      {box && !tool ? signalShape(box, "close") : null}
      {status ? (
        <p className="nx-hintnote nx-num" style={{ top: g.top + 2 }}>
          {status.split(" · ").map((v) => (
            <span key={v}>{v}</span>
          ))}
        </p>
      ) : null}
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
