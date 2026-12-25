import React, { useEffect, useId, useRef, useState } from "react";
import { Icon, IconButton, Segmented, Switch, BOTS, useWidth, cx } from "./base.jsx";

const nf = (n, d) => n.toLocaleString("id-ID", { minimumFractionDigits: d, maximumFractionDigits: d });
const LINE = { entry: ["--chart-entry", "0"], sl: ["--chart-sl", "4 3"], tp: ["--chart-tp", "4 3"], ai: ["--bot-ai", "2 3"], pending: ["--info", "6 3"], level: ["--warn", "0"] };
const SHORT = { ai_autopilot: "AI", mm_hunter: "MM", hyper_scalper: "Scalper", trend_runner: "Runner", manual: "Manual" };
const botVar = (b) => `var(--bot-${BOTS[b].v})`;

/* Bentuk penanda tiap bot, sama dengan Nyxholm: AI panah, MM belah ketupat, Scalper bintang, Runner segi enam, Manual lingkaran. */
function glyph(bot, r, flip) {
  const f = flip ? -1 : 1;
  if (bot === "mm_hunter") return `M0 ${-r * 1.15}L${r} 0L0 ${r * 1.15}L${-r} 0Z`;
  if (bot === "hyper_scalper") { const k = r * 0.38; return `M0 ${-r * 1.2}L${k} ${-k}L${r * 1.2} 0L${k} ${k}L0 ${r * 1.2}L${-k} ${k}L${-r * 1.2} 0L${-k} ${-k}Z`; }
  if (bot === "trend_runner") return "M" + Array.from({ length: 6 }, (_, i) => `${(Math.cos((Math.PI / 3) * i) * r * 1.1).toFixed(2)} ${(Math.sin((Math.PI / 3) * i) * r * 1.1).toFixed(2)}`).join("L") + "Z";
  if (bot === "ai_autopilot") return `M0 ${-r * 1.2 * f}L${r} ${r * 0.9 * f}L0 ${r * 0.35 * f}L${-r} ${r * 0.9 * f}Z`;
  return `M${-r} 0a${r} ${r} 0 1 0 ${r * 2} 0a${r} ${r} 0 1 0 ${-r * 2} 0Z`;
}
const STOP = { sl: ["SL", "down", "--chart-sl"], sl_be: ["SL (BE)", "warn", "--warn"], sl_plus: ["SL+", "info", "--info"] };
const PLAN = { be: ["BE", "warn", "--warn"], sl_plus: ["SL+", "info", "--info"], trail: ["Trailing", "info", "--info"], runner: ["Runner", "info", "--info"], partial: ["TP sebagian", "up", "--chart-tp"] };

/** Semua titik satu order: TP, SL sekarang, dan pemicu BE, SL+, Trailing, TP sebagian. */
function orderLevels(o) {
  const out = [];
  if (o.tp != null) out.push({ key: "tp", price: o.tp, head: "TP", tone: "up", v: "--chart-tp", money: o.tpMoney, main: true });
  if (o.sl != null) { const [head, tone, v] = STOP[o.slKind || "sl"]; out.push({ key: "sl", price: o.sl, head, tone, v, money: o.slMoney, main: true }); }
  (o.plan || []).forEach((p, i) => { const [head, tone, v] = PLAN[p.kind]; out.push({ key: "p" + i, price: p.price, head: p.label || head, tone, v, money: p.locks || p.money, locks: !!p.locks, done: p.done, est: p.estimated }); });
  return out;
}
/* Analisa otomatis: kelompok menentukan warna dan garis. Urutan = prioritas saat label digabung. */
const LEVEL = { poc: ["--warn", "0", 1.6], vah: ["--warn", "4 3", 1], val: ["--warn", "4 3", 1], ppoc: ["--warn", "1 4", 1.4], liquidity: ["--info", "2 3", 1.2], session: ["--info", "1 5", 1.2], pivot: ["--text-muted", "6 4", 1], sr: ["--text-muted", "0", 1] };
const RANK = Object.keys(LEVEL);
/** Level yang berjarak kurang dari satu baris digabung dalam satu label. Yang di luar layar dikumpulkan di tepi dengan panah. */
function groupLevels(levels, Y, top, H, fit) {
  const seen = levels.map((l) => ({ ...l, y: Y(l.price) })).sort((a, b) => a.y - b.y), out = [];
  const up = seen.filter((l) => l.y < top), dn = seen.filter((l) => l.y > H);
  for (const l of seen.filter((q) => q.y >= top && q.y <= H)) { const g = out[out.length - 1]; if (g && l.y - g.items[0].y < 15) g.items.push(l); else out.push({ items: [l] }); }
  out.forEach((g) => { g.y = g.items.reduce((s, l) => s + l.y, 0) / g.items.length; });
  if (up.length) out.unshift({ items: up.reverse(), y: top + 8, arrow: "\u2191" });
  if (dn.length) out.push({ items: dn, y: H - 8, arrow: "\u2193" });
  return out.map((g) => { const s = [...g.items].sort((a, b) => RANK.indexOf(a.kind) - RANK.indexOf(b.kind)); return { ...g, key: g.items.map((l) => l.label).join(), v: LEVEL[s[0].kind][0], swept: s.every((l) => l.swept), text: shortList(s.map((l) => l.label), g.arrow ? fit - 3 : fit) }; });
}
/** Sebanyak mungkin nama yang muat, sisanya menjadi +n. */
function shortList(a, fit) {
  for (let k = a.length; k > 1; k--) { const t = a.slice(0, k).join(", ") + (k < a.length ? ` +${a.length - k}` : ""); if (t.length <= fit) return t; }
  return a[0] + (a.length > 1 ? ` +${a.length - 1}` : "");
}
/** VPVR: volume per harga dari candle yang sedang terlihat, 24 baris, value area 70%. */
function volumeByPrice(bars, rows = 24) {
  const lo = Math.min(...bars.map((b) => b.l)), hi = Math.max(...bars.map((b) => b.h)), st = (hi - lo) / rows || 1, r = Array.from({ length: rows }, (_, i) => ({ lo: lo + i * st, hi: lo + (i + 1) * st, up: 0, dn: 0 }));
  for (const b of bars) for (const q of r) { const ov = Math.min(b.h, q.hi) - Math.max(b.l, q.lo); if (ov > 0) q[b.c >= b.o ? "up" : "dn"] += ((b.v || 0) * ov) / (b.h - b.l || 1); }
  const t = r.map((q) => q.up + q.dn), sum = t.reduce((a, b) => a + b, 0), max = Math.max(...t) || 1, poc = t.indexOf(max); let a = poc, z = poc, acc = max;
  while (acc < sum * 0.7 && (a > 0 || z < rows - 1)) { if ((t[a - 1] ?? -1) >= (t[z + 1] ?? -1)) acc += t[--a]; else acc += t[++z]; }
  return r.map((q, i) => ({ ...q, t: t[i] / max, va: i >= a && i <= z, poc: i === poc }));
}
function stack(items, min, max, gapOf) {
  const a = [...items].sort((x, y) => x.y - y.y), half = (t) => (t.h || gapOf) / 2, gap0 = (p, q) => (typeof p.h === "number" ? half(p) + half(q) + 1 : gapOf);
  a.forEach((t, i) => { t.ty = Math.max(min, t.y, i ? a[i - 1].ty + gap0(a[i - 1], t) : min); });
  for (let i = a.length - 1; i >= 0; i--) a[i].ty = Math.min(a[i].ty, i === a.length - 1 ? max : a[i + 1].ty - gap0(a[i], a[i + 1]));
  return a;
}

/**
 * Chart harga. Geser untuk melihat ke belakang, cubit atau tombol + dan - untuk memperbesar.
 * Order tampil sebagai satu garis bernama. Menekannya membuka blok TP, blok SL, dan semua garis pemicu.
 * Semua label berada di ruang kosong di kanan candle terakhir, jadi tidak pernah menutupi candle.
 * Rendisi SVG untuk mockup. Terminal produksi memakai lightweight-charts dengan token dan aturan yang sama.
 */
export function PriceChart({ candles, height = 360, digits = 2, style: styleProp, series = styleProp || "candles", emas = [], lines = [], zones = [], markers = [], orders = [], focus, onFocus, legend, controls = true, footer, wheelZoom, volume = true, vpvr, levels = [], patterns = [], walls = [], events = [], smas = [], vwap, bands, rsi, macd, times = [], bars }) {
  const [ref, w] = useWidth(720), clip = "c" + useId().replace(/:/g, "");
  const [own, setOwn] = useState(null), sel = focus === undefined ? own : focus;
  const pick = (id) => { const n = id === sel ? null : id; setOwn(n); onFocus && onFocus(n); };
  const [tip, setTip] = useState(null), [view, setView] = useState(null), [hover, setHover] = useState(null);
  const axis = 66, subH = 64, rsiH = (rsi ? subH : 0) + (macd ? subH : 0), tH = 20, W = Math.max(120, w - axis), H = height - rsiH - tH, N = candles.length;
  const so = orders.find((o) => o.id === sel) || null, lv = so ? orderLevels(so) : [];
  const chars = Math.max(0, ...lines.map((l) => (l.label || "").length), ...(so ? [`${SHORT[so.bot]} ${so.pnl}`.length + 2, ...lv.map((l) => l.done ? l.head.length + 2 : `${l.head} ${l.money || ""}`.length)] : orders.map((o) => `${SHORT[o.bot]} ${o.pnl}`.length + 2)));
  const zone = chars || vpvr || levels.length ? Math.min(W * 0.38, Math.max(vpvr || levels.length ? 92 : 60, chars * 6.5 + 20)) : W * 0.02, P = W - zone;
  const base = Math.min(N, bars || Math.floor(P / 7)), n = Math.round(view ? view.n : base), end = Math.round(view ? view.end : N);
  const off = Math.max(0, end - n), shown = candles.slice(off, end);
  const zoom = (k, at = 1) => { setTip(null); return setView((v) => { const c = v || { n: base, end: N }, nn = Math.min(N, Math.max(12, c.n * k)), e = c.end - (c.n - nn) * (1 - at); return { n: nn, end: Math.min(N, Math.max(nn, e)) }; }); };
  const ptr = useRef(new Map()), g = useRef({});
  const down = (e) => { ptr.current.set(e.pointerId, e.clientX); g.current = { x: e.clientX, moved: false, end, n }; };
  const move = (e) => {
    const r = e.currentTarget.getBoundingClientRect(), x = e.clientX - r.left;
    if (!ptr.current.has(e.pointerId)) { if (e.pointerType === "mouse") setHover(x < P ? { i: off + Math.floor((x / P) * shown.length), y: e.clientY - r.top } : null); return; }
    ptr.current.set(e.pointerId, e.clientX);
    const xs = [...ptr.current.values()];
    if (xs.length === 2) { const d = Math.abs(xs[0] - xs[1]); if (g.current.d) zoom(g.current.d / Math.max(20, d), ((xs[0] + xs[1]) / 2 - r.left) / W); g.current.d = d; g.current.moved = true; return; }
    const dx = e.clientX - g.current.x;
    if (Math.abs(dx) > 5) { if (!g.current.moved && e.currentTarget.setPointerCapture) e.currentTarget.setPointerCapture(e.pointerId); g.current.moved = true; }
    if (g.current.moved && !g.current.d) setView({ n: g.current.n, end: Math.min(N, Math.max(g.current.n, g.current.end - (dx / W) * g.current.n)) });
  };
  const upP = (e) => { ptr.current.delete(e.pointerId); if (ptr.current.size < 2) g.current.d = 0; if (ptr.current.size === 1) g.current = { x: [...ptr.current.values()][0], moved: true, end, n }; };
  const plot = useRef(null), zr = useRef(zoom); zr.current = zoom;
  useEffect(() => {
    const el = plot.current; if (!el) return;
    const wheel = (e) => { if (!wheelZoom && !e.ctrlKey) return; e.preventDefault(); zr.current(e.deltaY > 0 ? 1.12 : 0.89, 0.9); };
    el.addEventListener("wheel", wheel, { passive: false });
    return () => el.removeEventListener("wheel", wheel);
  }, [wheelZoom]);
  useEffect(() => { if (!sel) return; const k = (e) => e.key === "Escape" && pick(sel); window.addEventListener("keydown", k); return () => window.removeEventListener("keydown", k); });

  const all = [...shown.flatMap((c) => [c.h, c.l]), ...lines.map((l) => l.price), ...lv.map((l) => l.price), ...(so ? [so.entry] : [])];
  let lo = Math.min(...all), hi = Math.max(...all); const p = (hi - lo) * 0.09; lo -= p; hi += p;
  const X = (i) => ((i - off + 0.5) / shown.length) * P, top = legend ? 44 : 0, Y = (v) => top + (1 - (v - lo) / (hi - lo)) * (H - top), step = P / shown.length, bw = Math.max(1.5, step * 0.64);
  const last = candles[N - 1], up = last.c >= last.o, maxV = Math.max(...shown.map((c) => c.v || 0)) || 1;
  const ticks = Array.from({ length: Math.max(5, Math.round(H / 70)) }, (_, i, a = Math.max(5, Math.round(H / 70))) => lo + ((hi - lo) * (i + 0.5)) / a);
  const lineP = (a) => a.map((v, i) => (i < off || i >= end || v == null ? "" : `${X(i).toFixed(1)} ${Y(v).toFixed(1)}`)).filter(Boolean).map((q, i) => (i ? "L" : "M") + q).join("");
  const lastCol = up ? "var(--chart-candle-up)" : "var(--chart-candle-down)";
  const right = stack([...lines.map((l) => ({ price: l.price, col: `var(${LINE[l.kind][0]})` })), ...(so ? [{ price: so.entry, col: botVar(so.bot) }, ...lv.filter((l) => !l.done).map((l) => ({ price: l.price, col: `var(${l.v})`, soft: !l.main }))] : orders.map((o) => ({ price: o.entry, col: botVar(o.bot) }))), { price: last.c, col: lastCol }].map((t) => ({ ...t, y: Y(t.price) })).filter((t) => t.y > -4 && t.y < H + 4), top + 9, H - 9, 19);
  const groups = so ? [] : groupLevels(levels, Y, top, H, Math.floor((zone - 24) / 6.1)), vp = vpvr ? volumeByPrice(shown) : [], vw = (zone - 4) * 0.95, wallMax = Math.max(1, ...walls.map((q) => q.size));
  const inside = (y) => y >= top - 2 && y <= H;
  const left = stack([...lines.filter((l) => l.label).map((l) => ({ t: "line", l, h: 18, y: Y(l.price) })), ...(so ? [{ t: "order", o: so, h: 24, y: Y(so.entry) }, ...lv.map((l) => ({ t: "lv", l, h: 20, y: Y(l.price) }))] : [...orders.map((o) => ({ t: "order", o, h: 24, y: Y(o.entry) })), ...walls.map((l) => ({ t: "wall", l, h: 16, y: Y(l.price) })), ...groups.map((l) => ({ t: "grp", l, h: 16, y: l.y }))])].filter((t) => inside(t.y)), top + 9, H - 9, 21);
  const x0 = so ? Math.max(0, Math.min(X(so.at) - step / 2, P - 20)) : 0, hc = hover && candles[Math.min(N - 1, Math.max(0, hover.i))], lc = hc || last, chg = lc.c - lc.o;
  const block = (price, v) => <rect x={x0} width={W - x0} y={Math.min(Y(price), Y(so.entry))} height={Math.abs(Y(price) - Y(so.entry))} fill={`var(${v})`} fillOpacity=".16" stroke={`var(${v})`} strokeOpacity=".55" strokeDasharray={so.mode === "shadow" ? "4 3" : undefined} />;
  return (
    <div className="nx-chartbox"><div ref={ref} className="nx-chart" style={{ height }}>
      <svg ref={plot} width={w} height={height} viewBox={`0 0 ${w} ${height}`} role="img" aria-label={`Chart harga, terakhir ${nf(last.c, digits)}`} style={{ touchAction: wheelZoom ? "none" : "pan-y" }} onPointerDown={down} onPointerMove={move} onPointerUp={upP} onPointerCancel={upP} onPointerLeave={() => setHover(null)} onClick={() => { setTip(null); if (!g.current.moved && so) pick(sel); }}>
        <clipPath id={clip}><rect width={W} height={H} /></clipPath>
        {ticks.map((t) => <g key={t}><line x1="0" x2={W} y1={Y(t)} y2={Y(t)} stroke="var(--chart-grid)" />{right.every((q) => Math.abs(q.ty - Y(t)) > 16) ? <text x={W + 8} y={Y(t) + 4} className="nx-axis">{nf(t, digits)}</text> : null}</g>)}
        <g clipPath={`url(#${clip})`}>
          {so && so.tp != null ? block(so.tp, "--chart-tp") : null}
          {so && so.sl != null ? block(so.sl, STOP[so.slKind || "sl"][2]) : null}
          {zones.map((z, i) => { const zx = Math.max(0, X(Math.max(off, z.from))); return <g key={i} opacity={so ? 0.4 : 1}><rect x={zx} width={W - zx} y={Y(z.top)} height={Math.max(2, Y(z.bottom) - Y(z.top))} fill="var(--chart-zone)" /><text x={zx + 6} y={Y(z.bottom) - 4} className="nx-axis">{z.label}</text></g>; })}
          {vp.map((q, i) => { const y = Y(q.hi) + 0.5, hh = Math.max(1, Y(q.lo) - Y(q.hi) - 1), s = q.up + q.dn || 1, ww = q.t * vw, uw = (ww * q.up) / s; return <g key={i} opacity={(q.va ? 0.42 : 0.2) * (so ? 0.35 : 1)}><rect x={W - ww} width={Math.max(0, ww - uw)} y={y} height={hh} fill="var(--chart-candle-down)" /><rect x={W - uw} width={uw} y={y} height={hh} fill="var(--chart-candle-up)" /></g>; })}
          {walls.filter((q) => inside(Y(q.price))).map((q, i) => { const ww = zone * (0.35 + 0.6 * (q.size / wallMax)); return <rect key={i} x={W - ww} width={ww} y={Y(q.price) - 4} height="8" rx="2" fill={`var(--${q.side === "buy" ? "up" : "down"}-fill)`} opacity={so ? 0.2 : 0.5} />; })}
          {levels.filter((l) => inside(Y(l.price))).map((l, i) => { const [v, d, sw] = LEVEL[l.kind]; return <line key={i} x1="0" x2={W} y1={Y(l.price)} y2={Y(l.price)} stroke={`var(${v})`} strokeDasharray={d} strokeWidth={sw} opacity={so ? 0.12 : l.swept ? 0.2 : l.kind === "poc" ? 0.65 : 0.4} />; })}
          {bands ? <g><path d={`${lineP(bands.upper)}${lineP(bands.lower.map((v, i) => (i >= off && i < end ? v : null))).split(/(?=[ML])/).reverse().map((q) => "L" + q.slice(1)).join("")}Z`} fill="var(--chart-ema-mid)" opacity=".07" />{[bands.upper, bands.mid, bands.lower].map((q, i) => <path key={i} d={lineP(q)} fill="none" stroke="var(--chart-ema-mid)" strokeWidth="1" strokeDasharray={i === 1 ? "3 3" : undefined} opacity=".8" />)}</g> : null}
          {volume ? shown.map((c, i) => <rect key={i} x={X(i + off) - bw / 2} width={bw} y={H - ((c.v || 0) / maxV) * H * 0.12} height={((c.v || 0) / maxV) * H * 0.12} fill={c.c >= c.o ? "var(--chart-candle-up)" : "var(--chart-candle-down)"} opacity=".28" />) : null}
          {series === "area" ? <path d={`${lineP(candles.map((c) => c.c))}L${X(end - 1)} ${H}L${X(off)} ${H}Z`} fill="var(--accent)" opacity=".1" /> : null}
          {series === "line" || series === "area" ? <path d={lineP(candles.map((c) => c.c))} fill="none" stroke="var(--accent)" strokeWidth="2" /> : shown.map((c, i) => { const u = c.c >= c.o, col = u ? "var(--chart-candle-up)" : "var(--chart-candle-down)", x = X(i + off); return series === "bars" ? <path key={i} d={`M${x} ${Y(c.h)}V${Y(c.l)}M${x - bw / 2} ${Y(c.o)}H${x}M${x} ${Y(c.c)}h${bw / 2}`} stroke={col} strokeWidth="1.5" fill="none" /> : (
            <g key={i} stroke={col}><line x1={x} x2={x} y1={Y(c.h)} y2={Y(c.l)} strokeWidth="1.2" /><rect x={x - bw / 2} width={bw} y={Y(Math.max(c.o, c.c))} height={Math.max(1.2, Math.abs(Y(c.o) - Y(c.c)))} fill={series === "hollow" && u ? "var(--surface-1)" : col} rx={bw > 5 ? 1 : 0} /></g>); })}
          {smas.map((d, i) => <path key={i} d={lineP(d)} fill="none" stroke="var(--text)" strokeWidth="1.3" strokeDasharray="6 3" opacity=".7" />)}
          {vwap ? <path d={lineP(vwap)} fill="none" stroke="var(--bot-scalper)" strokeWidth="1.6" /> : null}
          {emas.map((e, i) => <path key={i} d={lineP(e.data)} fill="none" stroke={`var(--chart-ema-${e.speed})`} strokeWidth="1.5" />)}
          <line x1="0" x2={W} y1={Y(last.c)} y2={Y(last.c)} stroke={lastCol} strokeDasharray="1 3" />
          {lines.map((l, i) => <line key={i} x1="0" x2={W} y1={Y(l.price)} y2={Y(l.price)} stroke={`var(${LINE[l.kind][0]})`} strokeDasharray={LINE[l.kind][1]} strokeWidth="1.3" />)}
          {lv.map((l) => <line key={l.key} x1={x0} x2={W} y1={Y(l.price)} y2={Y(l.price)} stroke={`var(${l.v})`} strokeWidth={l.main ? 1.8 : 1.3} strokeDasharray={l.main ? "6 4" : "2 4"} opacity={l.done ? 0.55 : 1} />)}
          {orders.map((o) => <g key={o.id} opacity={so && o.id !== sel ? 0.25 : 1} style={{ cursor: "pointer" }} onClick={(e) => { e.stopPropagation(); if (!g.current.moved) pick(o.id); }}><line x1={Math.max(0, X(o.at))} x2={W} y1={Y(o.entry)} y2={Y(o.entry)} stroke={botVar(o.bot)} strokeWidth={o.id === sel ? 2.2 : 1.4} strokeDasharray={o.mode === "shadow" ? "4 3" : undefined} /><line x1="0" x2={W} y1={Y(o.entry)} y2={Y(o.entry)} stroke="transparent" strokeWidth="24" /></g>)}
          {markers.filter((m) => m.at >= off && m.at < end).map((m, i) => { const c = candles[m.at], ex = m.kind === "exit", below = (m.side === "buy") !== ex, r = 6, y = below ? Y(c.l) + 13 : Y(c.h) - 13, x = X(m.at), dim = so && m.orderId !== sel; return (
            <g key={i} transform={`translate(${x} ${y})`} opacity={dim ? 0.3 : 1} style={{ cursor: m.orderId ? "pointer" : "default" }} onClick={(e) => { if (!m.orderId) return; e.stopPropagation(); pick(m.orderId); }}>
              <circle r="16" fill="transparent" /><path d={glyph(m.bot, r, m.side === "sell")} fill={ex ? "var(--surface-1)" : botVar(m.bot)} stroke={ex ? botVar(m.bot) : "var(--surface-1)"} strokeWidth={ex ? 2 : 1} strokeLinejoin="round" />
              {step > 4.5 && !so && (!ex || step > 11) ? <text y={below ? 19 : -11} textAnchor="middle" className="nx-axis nx-mklabel" style={{ fill: botVar(m.bot) }}>{ex ? m.pnl : SHORT[m.bot]}{!ex && step > 11 ? (m.side === "buy" ? " Buy" : " Sell") : ""}</text> : null}</g>); })}
          {patterns.filter((q) => q.at >= off && q.at < end).map((q, i) => { const c = candles[q.at], b = q.side === "buy", y = b ? Y(c.l) + 12 : Y(c.h) - 12; return <g key={i} opacity={so ? 0.2 : 1}><title>{q.label}</title><circle cx={X(q.at)} cy={y} r="7" fill="var(--surface-3)" stroke={`var(--${b ? "up" : "down"})`} /><text x={X(q.at)} y={y + 3.5} textAnchor="middle" className="nx-axis" style={{ fontSize: 10, fontWeight: 700, fill: `var(--${b ? "up" : "down"})` }}>{q.label[0]}</text></g>; })}
          {hc && !so ? <g stroke="var(--text-muted)" strokeDasharray="3 3"><line x1={X(hover.i)} x2={X(hover.i)} y1={top} y2={H} /><line x1="0" x2={W} y1={hover.y} y2={hover.y} /></g> : null}
        </g>
        {right.map((t, i) => <g key={i}>{t.soft ? null : <rect x={W + 2} y={t.ty - 9} width={axis - 4} height="18" rx="6" fill={t.col} />}<text x={W + axis / 2} y={t.ty + 4} textAnchor="middle" className="nx-axis" style={{ fill: t.soft ? t.col : "var(--canvas)", fontWeight: 700 }}>{nf(t.price, digits)}</text></g>)}
        {times.length ? times.map((t, i) => { const at = Math.round(((i + 0.5) / times.length) * N); return at >= off && at < end ? <text key={i} x={Math.min(W - 18, Math.max(18, X(at)))} y={H + 15} textAnchor="middle" className="nx-axis">{t}</text> : null; }) : null}
        {events.map((q, i) => { const x = Math.min(W - 10, Math.max(10, X(q.at))); return <g key={i}><title>{q.label}</title><line x1={x} x2={x} y1={top} y2={H} stroke="var(--warn)" strokeDasharray="1 5" opacity=".6" /><circle cx={x} cy={H} r="6" fill="var(--warn)" /><text x={x} y={H + 3.5} textAnchor="middle" className="nx-axis" style={{ fontSize: 10, fontWeight: 700, fill: "var(--canvas)" }}>!</text></g>; })}
        {macd ? (() => { const y0 = H + tH + (rsi ? subH : 0), v = [...macd.line, ...macd.signal, ...macd.hist].filter((q) => q != null), m = Math.max(...v.map(Math.abs)) || 1, y = (q) => y0 + subH / 2 - (q / m) * (subH / 2 - 5), ln = (a) => a.map((q, i) => (i < off || i >= end ? "" : `${i === off ? "M" : "L"}${X(i)} ${y(q)}`)).join(""); return <g>{macd.hist.map((q, i) => (i < off || i >= end ? null : <rect key={i} x={X(i) - bw / 2} width={bw} y={Math.min(y(0), y(q))} height={Math.max(0.5, Math.abs(y(q) - y(0)))} fill={q >= 0 ? "var(--chart-candle-up)" : "var(--chart-candle-down)"} opacity=".45" />))}<path d={ln(macd.line)} fill="none" stroke="var(--info)" strokeWidth="1.5" /><path d={ln(macd.signal)} fill="none" stroke="var(--warn)" strokeWidth="1.3" /><text x={W + 8} y={y(0) + 4} className="nx-axis">MACD</text></g>; })() : null}
        {rsi ? (() => { const y = (v) => H + tH + 4 + (1 - v / 100) * (subH - 8); return <g><line x1="0" x2={W} y1={y(70)} y2={y(70)} stroke="var(--line-strong)" strokeDasharray="2 4" /><line x1="0" x2={W} y1={y(30)} y2={y(30)} stroke="var(--line-strong)" strokeDasharray="2 4" /><path d={rsi.map((v, i) => (i < off || i >= end ? "" : `${i === off ? "M" : "L"}${X(i)} ${y(v)}`)).join("")} fill="none" stroke="var(--chart-ema-slow)" strokeWidth="1.5" /><text x={W + 8} y={y(50) + 4} className="nx-axis">RSI {Math.round(rsi[end - 1])}</text></g>; })() : null}
      </svg>
      {legend ? <div className="nx-legend caption nx-num"><span><b>{legend.symbol}</b> · {legend.timeframe}{legend.spread ? <span className="nx-muted"> · Spread {legend.spread}</span> : null}{legend.trend ? <span className={`nx-trend nx-${legend.trend.tone}`}>{legend.trend.label}</span> : null}</span><span className="nx-legend-ohlc">{[["O", lc.o], ["H", lc.h], ["L", lc.l], ["C", lc.c]].map(([k, v]) => <span key={k}><span className="nx-muted">{k}</span> {nf(v, digits)}</span>)}<span className={chg >= 0 ? "nx-up" : "nx-down"}>{chg >= 0 ? "+" : "-"}{nf(Math.abs(chg), digits)}</span></span></div> : null}
      {left.map((t, i) => { const st = { top: t.ty, right: axis + 4 };
        if (t.t === "order") { const o = t.o, on = o.id === sel; return <button key={o.id} type="button" className={cx("nx-otag nx-num", on && "is-on")} style={{ ...st, "--bot": botVar(o.bot) }} aria-pressed={on} aria-label={`${on ? "Tutup" : "Buka"} rencana order ${BOTS[o.bot].name}`} onClick={() => pick(o.id)}>
          <svg width="11" height="11" viewBox="-8 -8 16 16" aria-hidden><path d={glyph(o.bot, 6, o.side === "sell")} fill="var(--bot)" /></svg><span>{SHORT[o.bot]}</span><b className={`nx-${o.tone}`}>{o.pnl}</b></button>; }
        if (t.t === "grp") { const g = t.l, on = tip === g.key; return <button key={"g" + i} type="button" className={cx("nx-lv nx-num", on && "is-on", g.swept && "is-swept")} style={{ ...st, color: `var(${g.v})`, maxWidth: on ? undefined : zone - 2 }} aria-expanded={on} aria-label={g.items.map((q) => `${q.label} ${nf(q.price, digits)}`).join(", ")} onClick={() => setTip(on ? null : g.key)}>{on ? g.items.map((q) => <span key={q.label}><b>{q.label}</b> {nf(q.price, digits)}{q.swept ? " swept" : ""}</span>) : <span>{g.arrow ? g.arrow + " " : ""}{g.text}</span>}</button>; }
        if (t.t === "wall") return <span key={"w" + i} className={`nx-ltag nx-num nx-${t.l.side === "buy" ? "up" : "down"}`} style={{ ...st, height: 16 }}>Wall {t.l.label}</span>;
        if (t.t === "line") return <span key={"l" + i} className="nx-ltag nx-num" style={{ ...st, color: `var(${LINE[t.l.kind][0]})` }}>{t.l.label}</span>;
        return <span key={t.l.key} className={cx("nx-ltag nx-num", t.l.done ? "is-done" : `nx-${t.l.tone}`)} style={st}>{t.l.done ? <Icon name="check" size={12} label="Sudah terlewati" /> : null}<span>{t.l.head}</span>{t.l.money && !t.l.done ? <b>{t.l.money}</b> : null}</span>; })}
    </div>
    {controls || footer ? <div className="nx-chartfoot"><div className="nx-grow">{footer || <span className="caption nx-muted nx-num">{so ? <><b className="nx-text">{BOTS[so.bot].name}</b> {so.side === "buy" ? "Buy" : "Sell"} {so.lot} · {so.r}</> : orders.length ? `${orders.length} order terbuka. Tekan untuk melihat SL dan TP.` : null}</span>}</div>
      {controls ? <div className="nx-zoom" role="group" aria-label="Perbesaran chart">
        {end < N ? <IconButton variant="ghost" icon="latest" label="Ke harga terbaru" onClick={() => setView((v) => ({ ...v, end: N }))} /> : null}
        <IconButton variant="ghost" icon="minus" label="Perkecil" disabled={n >= N} onClick={() => zoom(1.35)} /><IconButton variant="ghost" icon="fit" label="Tampilkan grafik utuh" active={n >= N} onClick={() => { setTip(null); setView(n >= N ? null : { n: N, end: N }); }} /><IconButton variant="ghost" icon="plus" label="Perbesar" disabled={n <= 12} onClick={() => zoom(0.74)} /></div> : null}</div> : null}
    </div>
  );
}

/** Rincian semua titik satu order, untuk panel di bawah chart. */
export function OrderLevels({ order, digits = 2 }) {
  const rows = [...orderLevels(order), { key: "entry", price: order.entry, head: "Entry", tone: "flat" }].sort((a, b) => b.price - a.price);
  return (
    <dl className="nx-levels">{rows.map((l) => <div key={l.key} className={cx(l.done && "is-done")}><dt className={cx("label", l.key !== "entry" && `nx-${l.tone}`)}>{l.done ? <Icon name="check" size={14} label="Sudah terlewati" /> : null}{l.head}</dt><dd className="num-sm nx-num">{l.est ? "≈ " : ""}{nf(l.price, digits)}</dd><dd className="num-sm nx-num nx-levels-m">{l.locks ? <span className="nx-muted">kunci </span> : null}{l.money || ""}</dd></div>)}</dl>
  );
}

const ORDER = ["ai_autopilot", "mm_hunter", "hyper_scalper", "trend_runner", "manual"];
/** Pilih order milik siapa yang tampil di chart. Sekaligus legenda bentuk penanda. */
export function ChartBotFilter({ value = ORDER, onChange = () => {}, counts = {}, history, onHistory, compact }) {
  return (
    <div className={cx("nx-botfilter", compact && "is-compact")} role="group" aria-label="Tampilkan order di chart">
      {ORDER.map((b) => { const on = value.includes(b); return <button key={b} type="button" aria-pressed={on} title={BOTS[b].name} aria-label={compact ? BOTS[b].name : undefined} className={cx("nx-chip nx-bfchip", on && "is-on", compact && "is-compact")} onClick={() => onChange(on ? value.filter((x) => x !== b) : [...value, b])}><svg width="14" height="14" viewBox="-8 -8 16 16" aria-hidden><path d={glyph(b, 6)} fill={on ? botVar(b) : "none"} stroke={botVar(b)} strokeWidth="1.5" /></svg>{compact ? null : BOTS[b].name}{counts[b] ? <span className="nx-count">{counts[b]}</span> : null}</button>; })}
      {onHistory ? <button type="button" aria-pressed={!!history} aria-label="Riwayat order" className={cx("nx-chip nx-bfchip", history && "is-on", compact && "is-compact")} onClick={() => onHistory(!history)}><Icon name="history" size={16} />{compact ? null : "Riwayat"}</button> : null}
    </div>
  );
}

export function ChartToolbar({ timeframe, onTimeframe, active = [], onTool = () => {}, indicatorCount, readOnly, aiPanel }) {
  const T = [["indicator", "Indikator"], ["style", "Tipe chart"], ["draw", "Alat gambar"], ["plan", "Rencana AI"], ["calendar", "Kalender ekonomi"], ["save", "Simpan layout"], ["camera", "Simpan gambar"], ["settings", "Pengaturan chart"]].filter(([k]) => !readOnly || !["save", "draw", "camera"].includes(k));
  return (
    <div className="nx-toolbar" role="toolbar" aria-label="Alat chart">
      <Segmented variant="quiet" size="s" label="Timeframe" options={["M1", "M5", "M15", "H1", "H4"].map((t) => ({ value: t, label: t }))} value={timeframe} onChange={onTimeframe} />
      <span className="nx-toolfull nx-row">{aiPanel ? <IconButton variant="ghost" icon="chat" label="Panel AI" active={active.includes("ai")} onClick={() => onTool("ai")} /> : null}<IconButton variant="ghost" icon="fullscreen" label="Layar penuh" active={active.includes("fullscreen")} onClick={() => onTool("fullscreen")} /></span>
      <div className="nx-tools">{T.map(([k, l]) => <span key={k} className="nx-toolwrap"><IconButton variant="ghost" icon={k === "plan" ? "ai" : k} label={l} active={active.includes(k)} onClick={() => onTool(k)} />{k === "indicator" && indicatorCount ? <span className="nx-toolcount" aria-hidden>{indicatorCount}</span> : null}</span>)}</div>
    </div>
  );
}

const TOOLS = [["cursor", "Crosshair"], ["hline", "Garis horizontal (S/R)"], ["trendline", "Garis tren"], ["rect", "Kotak atau zona"], ["fib", "Fibonacci retracement"], ["ob-bull", "Order block bullish"], ["ob-bear", "Order block bearish"], ["measure", "Pengukur jarak"]];
export function DrawingTools({ tool = "cursor", onTool = () => {}, magnet, onMagnet, onUndo, onRedo, onClear, layout = "horizontal" }) {
  return (
    <div className={cx("nx-draw", `nx-draw-${layout}`)} role="toolbar" aria-label="Alat gambar">
      {TOOLS.map(([k, l]) => <IconButton key={k} variant="ghost" icon={k} label={l} active={k === tool} onClick={() => onTool(k)} />)}
      <span className="nx-sep" aria-hidden />
      <IconButton variant="ghost" icon="magnet" label="Mode magnet ke OHLC" active={!!magnet} onClick={onMagnet} />
      <IconButton variant="ghost" icon="undo" label="Urungkan gambar" onClick={onUndo} /><IconButton variant="ghost" icon="redo" label="Ulangi gambar" onClick={onRedo} /><IconButton variant="ghost" icon="trash" label="Hapus semua gambar" onClick={onClear} />
    </div>
  );
}

export function IndicatorList({ items, onToggle = () => {}, onEdit }) {
  const g = [...new Set(items.map((i) => i.group))];
  return (
    <section className="nx-card">
      {g.map((x) => <div key={x} className="nx-indgroup"><h4 className="caption nx-muted">{x}</h4>{items.filter((i) => i.group === x).map((i) => (
        <div key={i.id} className="nx-indrow"><div className="nx-grow"><Switch label={i.name} hint={i.detail} checked={i.on} onChange={() => onToggle(i.id)} /></div>{onEdit ? <IconButton variant="ghost" icon="settings" label={`Atur ${i.name}`} onClick={() => onEdit(i.id)} /> : null}</div>))}</div>)}
    </section>
  );
}

export function EventRow({ time, currency, title, impact, forecast, previous, eta }) {
  return (
    <div className="nx-event"><span className="num-md nx-num">{time}</span><span className="nx-event-main"><span className="label">{title}</span><span className="caption nx-muted nx-num">{currency} · Perkiraan {forecast} · Sebelumnya {previous}</span></span>
      <span className="nx-event-side"><span className={cx("nx-pill", impact === "Tinggi" ? "nx-pill-down" : impact === "Sedang" ? "nx-pill-warn" : "nx-pill-idle")}>{impact}</span>{eta ? <span className="caption nx-muted nx-num">{eta}</span> : null}</span></div>
  );
}
