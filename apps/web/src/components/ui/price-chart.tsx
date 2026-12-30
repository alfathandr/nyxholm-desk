"use client";

import { botOf, shortOf } from "./bot-id";
import {
  createChart,
  CrosshairMode,
  type IChartApi,
  type ISeriesApi,
  type LogicalRange,
  type UTCTimestamp,
} from "lightweight-charts";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent,
  type ReactNode,
} from "react";
import { cx, Icon, IconButton, useWidth } from "./base";
import {
  botVar,
  glyph,
  groupLevels,
  LEVEL,
  LINE,
  nf,
  orderLevels,
  priceTicks,
  stack,
  stamp,
  STOP,
  timeTicks,
  volumeByPrice,
} from "./chart-math";
import { CandleSeriesView, type CandleOptions, type CandlePoint } from "./chart-series";
import type { Candle, PriceChartProps } from "./types";

const SUB = 64;
const TIME = 20;
const HIT_LINE = 12;
const HIT_MARK = 16;
/** Lama candle terakhir bergerak ke harga baru. */
const GLIDE_MS = 150;

type View = { n: number; end: number };
type CandleSeries = Omit<ISeriesApi<"Custom", UTCTimestamp, CandlePoint>, "applyOptions"> & {
  applyOptions(o: Partial<CandleOptions>): void;
};

const timeOf = (c: Candle, i: number) => (c.t ?? i * 60) as UTCTimestamp;
const point = (c: Candle, i: number): CandlePoint => ({ time: timeOf(c, i), o: c.o, h: c.h, l: c.l, c: c.c, v: c.v ?? 0 });
const same = (a: Candle | undefined, b: Candle | undefined) =>
  a === b || (!!a && !!b && a.t === b.t && a.o === b.o && a.h === b.h && a.l === b.l && a.c === b.c && a.v === b.v);

/** lightweight-charts menggambar di kanvas, jadi token CSS dibaca dari elemen dan diperbarui saat tema berganti. */
function palette(el: HTMLElement) {
  const css = getComputedStyle(el);
  const v = (n: string) => css.getPropertyValue(n).trim();
  return {
    up: v("--chart-candle-up"),
    down: v("--chart-candle-down"),
    hollow: v("--surface-1"),
    accent: v("--accent"),
  };
}

/**
 * Chart harga. Geser untuk melihat ke belakang, cubit atau tombol + dan - untuk memperbesar.
 * Skala harga di kanan digeser naik turun, skala waktu di bawah digeser kiri kanan. Tekan dua kali untuk mengembalikannya.
 * Order tampil sebagai satu garis bernama. Menekannya membuka blok TP, blok SL, dan semua garis pemicu.
 * Semua label berada di ruang kosong di kanan candle terakhir. Saat melihat ke belakang, candle mengisi ruang itu di
 * depan volume per harga dan di belakang label.
 *
 * Candle, volume, geser, dan perbesaran ditangani lightweight-charts. Lapisan lain digambar SVG di bawah
 * dan di atas kanvasnya, memakai skala yang sama persis.
 */
export function PriceChart(props: PriceChartProps) {
  if (!props.candles.length) return <div className="nx-chartbox" style={{ height: props.height ?? 360 }} />;
  return <Chart {...props} />;
}

function Chart({
  candles,
  height = 360,
  digits = 2,
  ask,
  style: styleProp,
  series: mode = styleProp || "candles",
  emas = [],
  lines = [],
  zones = [],
  markers = [],
  orders = [],
  focus,
  onFocus,
  legend,
  controls = true,
  footer,
  wheelZoom,
  dense,
  volume = true,
  vpvr,
  levels = [],
  patterns = [],
  walls = [],
  events = [],
  smas = [],
  vwap,
  bands,
  rsi,
  macd,
  times = [],
  bars,
  fit = [],
  handles,
  axis = [],
  overlay,
}: PriceChartProps) {
  const [box, w] = useWidth(720);
  const host = useRef<HTMLDivElement>(null);
  const api = useRef<{ chart: IChartApi; series: CandleSeries } | null>(null);
  const [own, setOwn] = useState<string | null>(null);
  const sel = focus === undefined ? own : focus;
  const pick = (id: string | null) => {
    const n = id === sel ? null : id;
    setOwn(n);
    onFocus?.(n);
  };
  const [tip, setTip] = useState<string | null>(null);
  const [view, setView] = useState<View | null>(null);
  /* Rentang harga yang diatur pengguna. Kosong berarti otomatis, mengikuti candle yang terlihat. */
  const [manual, setManual] = useState<{ lo: number; hi: number } | null>(null);
  const [hover, setHover] = useState<{ i: number; x: number; y: number } | null>(null);

  /* Ukuran */
  const rsiH = (rsi ? SUB : 0) + (macd ? SUB : 0);
  const axisW = dense ? 56 : 66;
  const W = Math.max(120, w - axisW);
  const H = height - rsiH - TIME;
  const N = candles.length;
  const so = orders.find((o) => o.id === sel) || null;
  const lv = so ? orderLevels(so).filter((l) => !l.main || !handles?.has(so.id)) : [];
  const chars = Math.max(
    0,
    ...lines.map((l) => (l.label || "").length),
    ...(so
      ? [
          `${shortOf(so.bot)} ${so.pnl}`.length + 2,
          ...lv.map((l) => (l.done ? l.head.length + 2 : `${l.head} ${l.money || ""}`.length)),
        ]
      : orders.map((o) => `${shortOf(o.bot)} ${o.pnl}`.length + 2)),
  );
  const zone =
    chars || vpvr || levels.length ? Math.min(W * 0.38, Math.max(vpvr || levels.length ? 92 : 60, chars * 6.5 + 20)) : W * 0.02;
  const P = Math.round(W - zone);

  /* Jendela candle yang terlihat */
  const base = Math.min(N, bars || Math.max(1, Math.floor(P / 7)));
  const n = Math.min(N, view ? view.n : base);
  /* Boleh digeser melewati candle terbaru, supaya ada ruang kosong untuk rencana. */
  const ahead = (k: number) => N + Math.floor(k / 2);
  const end = view ? Math.min(ahead(n), Math.max(n, view.end)) : N;
  const off = Math.max(0, Math.round(end - n));
  const step = P / n;
  /* `end` jatuh di P. Candle sesudahnya mengisi ruang label sampai tepi kanan. */
  const last1 = Math.min(N, Math.round(end + (W - P) / step));
  const shown = candles.slice(off, last1);
  const zoom = (k: number, at = 1) => {
    setTip(null);
    const nn = Math.min(N, Math.max(Math.min(12, N), n * k));
    const e = end - (n - nn) * (1 - at);
    setView({ n: nn, end: Math.min(ahead(nn), Math.max(nn, e)) });
  };

  /* Skala harga */
  const all = [
    ...shown.flatMap((c) => [c.h, c.l]),
    ...lines.map((l) => l.price),
    ...lv.map((l) => l.price),
    ...(so ? [so.entry] : []),
    ...fit,
  ];
  let lo = Math.min(...all);
  let hi = Math.max(...all);
  const pad = (hi - lo) * 0.09 || Math.abs(hi) * 0.0005 || 1;
  lo -= pad;
  hi += pad;
  const auto = hi - lo;
  if (manual) ({ lo, hi } = manual);
  const top = legend ? 44 : 0;
  const X = (i: number) => P - (end - i - 0.5) * step;
  const Y = (v: number) => H - ((v - lo) / (hi - lo)) * (H - top);
  const bw = Math.max(1.5, step * 0.64);

  /* Mesin chart */
  const latest = useRef({ applying: false, view: { n, end }, share: 1, width: W });
  /* Mesin chart mengabarkan rentang di frame berikutnya. Sesudah lebar berubah, kabar itu bisa berisi rentang lama, jadi hanya
     rentang dari sentuhan atau mouse yang dianggap zoom pengguna. */
  const byHand = useRef(false);
  const glide = useRef(0);
  useLayoutEffect(() => {
    const el = host.current!;
    const chart = createChart(el, {
      width: el.clientWidth || 100,
      height: el.clientHeight || 100,
      layout: { background: { color: "transparent" }, attributionLogo: false },
      grid: { vertLines: { visible: false }, horzLines: { visible: false } },
      leftPriceScale: { visible: false },
      rightPriceScale: { visible: false, borderVisible: false },
      timeScale: {
        visible: false,
        borderVisible: false,
        fixLeftEdge: true,
        minBarSpacing: 0.1,
        shiftVisibleRangeOnNewBar: false,
        lockVisibleTimeRangeOnResize: true,
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { visible: false, labelVisible: false },
        horzLine: { visible: false, labelVisible: false },
      },
      handleScroll: { mouseWheel: false, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
      handleScale: { mouseWheel: false, pinch: true, axisPressedMouseMove: false, axisDoubleClickReset: false },
    });
    const s = chart.addCustomSeries<CandlePoint, CandleOptions>(
      new CandleSeriesView() as never,
      palette(el) as never,
    ) as unknown as CandleSeries;
    api.current = { chart, series: s };
    const onRange = (r: LogicalRange | null) => {
      if (!r || latest.current.applying || !byHand.current) return;
      const span = (r.to - r.from + 1) * latest.current.share;
      const next = { n: span, end: r.from + span };
      const cur = latest.current.view;
      if (Math.abs(next.n - cur.n) < 0.01 && Math.abs(next.end - cur.end) < 0.01) return;
      setTip(null);
      setView(next);
    };
    const grab = () => {
      byHand.current = true;
    };
    el.addEventListener("pointerdown", grab, true);
    chart.timeScale().subscribeVisibleLogicalRangeChange(onRange);
    let hoverFrame = 0;
    let pendingHover: { i: number; x: number; y: number } | null = null;
    chart.subscribeCrosshairMove((m) => {
      pendingHover = m.point && m.logical != null ? { i: Math.round(m.logical), x: m.point.x, y: m.point.y } : null;
      if (!hoverFrame) {
        hoverFrame = requestAnimationFrame(() => {
          hoverFrame = 0;
          const next = pendingHover;
          setHover((cur) => {
            if (!next && !cur) return cur;
            if (next && cur && cur.i === next.i && cur.x === next.x && cur.y === next.y) return cur;
            return next;
          });
        });
      }
    });
    const theme = new MutationObserver(() => s.applyOptions(palette(el)));
    theme.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => {
      cancelAnimationFrame(hoverFrame);
      cancelAnimationFrame(glide.current);
      theme.disconnect();
      el.removeEventListener("pointerdown", grab, true);
      api.current = null;
      chart.remove();
    };
  }, []);

  const fed = useRef<{ owner: CandleSeries; list: Candle[] } | null>(null);
  useLayoutEffect(() => {
    const a = api.current;
    if (!a) return;
    const old = fed.current?.owner === a.series ? fed.current.list : null;
    fed.current = { owner: a.series, list: candles };
    latest.current.applying = true;
    const grew = old ? candles.length - old.length : -1;
    const lastIdx = candles.length - 1;
    const fastTail =
      old &&
      grew === 0 &&
      old.length >= 2 &&
      old[0] === candles[0] &&
      old[old.length - 2] === candles[lastIdx - 1] &&
      timeOf(old[old.length - 1]!, old.length - 1) === timeOf(candles[lastIdx]!, lastIdx);
    if (fastTail) {
      const from = old[lastIdx]!;
      if (!same(from, candles[lastIdx])) {
        cancelAnimationFrame(glide.current);
        const end = point(candles[lastIdx]!, lastIdx);
        if (from.c === end.o && from.c === end.c) a.series.update(end);
        else if (dense || matchMedia("(prefers-reduced-motion: reduce)").matches) a.series.update(end);
        else {
          /* Hanya gambarnya yang bergerak bertahap, angka tetap harga asli. Tidak di ponsel: menggambar ulang tiap frame membuatnya tersendat. */
          const start = performance.now();
          const step = (now: number) => {
            const k = Math.min(1, (now - start) / GLIDE_MS);
            if (k >= 1) return a.series.update(end);
            const c = from.c + (end.c - from.c) * k;
            a.series.update({ ...end, c, h: Math.max(from.h, c), l: Math.min(from.l, c) });
            glide.current = requestAnimationFrame(step);
          };
          glide.current = requestAnimationFrame(step);
        }
      }
      latest.current.applying = false;
      return;
    }
    cancelAnimationFrame(glide.current);
    const tail = old && (grew === 0 || grew === 1) && old.every((c, i) => i === old.length - 1 || same(c, candles[i]));
    if (
      old &&
      tail &&
      old.length &&
      timeOf(old[old.length - 1]!, old.length - 1) === timeOf(candles[old.length - 1]!, old.length - 1)
    ) {
      for (let i = old.length - 1; i < candles.length; i++) if (!same(old[i], candles[i])) a.series.update(point(candles[i]!, i));
    } else a.series.setData(candles.map(point));
    latest.current.applying = false;
    /* Data bertambah: tetap di candle terbaru, atau tetap di candle yang sedang dilihat. */
    if (!old?.length || !candles.length) return;
    const lastT = timeOf(old[old.length - 1]!, old.length - 1);
    const at = candles.findIndex((c, i) => timeOf(c, i) === lastT);
    if (at < 0) setView(null);
    else if (at !== old.length - 1 || candles.length !== old.length)
      setView(
        (v) =>
          v && { ...v, end: v.end >= old.length - 0.01 ? candles.length + v.end - old.length : v.end + at - (old.length - 1) },
      );
  }, [candles, dense]);

  useLayoutEffect(() => {
    api.current?.series.applyOptions({ mode, volume });
  }, [mode, volume]);

  useLayoutEffect(() => {
    const a = api.current;
    if (!a || W <= 0 || H <= 0) return;
    /* Skala lightweight-charts berakhir satu piksel sebelum tepi. Kanvasnya dibuat satu piksel lebih tinggi
       dan digeser satu piksel ke kanan supaya posisinya sama persis dengan X dan Y di atas. */
    a.chart.resize(W, H + 1);
  }, [W, H]);

  useLayoutEffect(() => {
    const a = api.current;
    if (!a || H <= 0) return;
    /* Rentang harga diberikan lewat skala otomatis. Skala manual membuat candle ikut tergeser naik turun. */
    a.series.applyOptions({ autoscaleInfoProvider: () => ({ priceRange: { minValue: lo, maxValue: hi } }) });
    a.series.priceScale().applyOptions({ autoScale: true, scaleMargins: { top: top / (H + 1), bottom: 0 } });
  }, [lo, hi, top, H]);

  useLayoutEffect(() => {
    const a = api.current;
    if (!a || P <= 0 || H <= 0) return;
    if (latest.current.width !== W) byHand.current = false;
    latest.current = { applying: true, view: { n, end }, share: P / W, width: W };
    a.chart.timeScale().setVisibleLogicalRange({ from: end - n, to: end - n + (n * W) / P - 1 });
    latest.current.applying = false;
    /* `view` ikut supaya geseran melewati tepi dikembalikan walaupun n dan end tidak berubah. */
  }, [P, W, H, n, end, N, view]);

  /** Mengubah rentang harga. Harga terakhir yang terlihat tetap di tempatnya, jadi candle tidak lari dari layar. */
  const stretch = (from: { lo: number; hi: number }, k: number) => {
    const size = from.hi - from.lo;
    const to = Math.min(auto * 20, Math.max(auto * 0.05, size * k)) / size;
    const c = shown[shown.length - 1]!.c;
    const pivot = c > from.lo && c < from.hi ? c : (from.lo + from.hi) / 2;
    setTip(null);
    setManual({ lo: pivot - (pivot - from.lo) * to, hi: pivot + (from.hi - pivot) * to });
  };
  /* Skala digeser: harga naik turun, waktu kiri kanan. Dua ketukan mengembalikan ke otomatis. */
  const pull = useRef<{ at: number; lo: number; hi: number; n: number; end: number; moved: boolean } | null>(null);
  const tapped = useRef(0);
  const scaler = (axis: "price" | "time") => ({
    onPointerDown: (e: PointerEvent<HTMLDivElement>) => {
      if (!e.isPrimary || e.button) return;
      e.currentTarget.setPointerCapture(e.pointerId);
      pull.current = { at: axis === "price" ? e.clientY : e.clientX, lo, hi, n, end, moved: false };
    },
    onPointerMove: (e: PointerEvent<HTMLDivElement>) => {
      const s = pull.current;
      if (!s || !e.isPrimary) return;
      const d = (axis === "price" ? e.clientY : e.clientX) - s.at;
      if (!s.moved && Math.abs(d) < 3) return;
      s.moved = true;
      if (axis === "price") return stretch(s, Math.exp((d / H) * 2));
      setTip(null);
      const nn = Math.min(N, Math.max(Math.min(12, N), s.n * Math.exp((-d / W) * 2)));
      setView({ n: nn, end: Math.min(ahead(nn), Math.max(nn, s.end)) });
    },
    onPointerUp: (e: PointerEvent<HTMLDivElement>) => {
      const s = pull.current;
      pull.current = null;
      if (!s || s.moved) return void (tapped.current = 0);
      if (e.timeStamp - tapped.current > 400) return void (tapped.current = e.timeStamp);
      tapped.current = 0;
      if (axis === "price") setManual(null);
      else setView(null);
    },
    onPointerCancel: () => {
      pull.current = null;
    },
  });
  /* Dengan rentang harga manual, chart bisa digeser ke segala arah. Geseran mendatarnya tetap ditangani mesin chart. */
  const lift = (e: PointerEvent<HTMLDivElement>) => {
    if (!manual || !e.isPrimary || e.button || !(e.target instanceof HTMLCanvasElement)) return;
    const from = { y: e.clientY, ...manual };
    const unit = (hi - lo) / (H - top);
    const move = (m: globalThis.PointerEvent) => {
      if (!m.isPrimary) return stop();
      const d = (m.clientY - from.y) * unit;
      setManual({ lo: from.lo + d, hi: from.hi + d });
    };
    const stop = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", stop);
      window.removeEventListener("pointercancel", stop);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop);
    window.addEventListener("pointercancel", stop);
  };
  const free = !!manual;
  useEffect(() => {
    api.current?.chart.applyOptions({ handleScroll: { vertTouchDrag: free } });
  }, [free]);

  /* Roda mouse: selalu di layar penuh, dengan Ctrl di tempat lain supaya halaman tetap bisa digulir. */
  const roll = (e: WheelEvent) => {
    const px = e.deltaMode === 1 ? 32 : 1;
    const side = e.shiftKey && !e.deltaX ? e.deltaY : e.deltaX;
    if (e.shiftKey || Math.abs(side) > Math.abs(e.deltaY)) {
      setTip(null);
      return setView({ n, end: Math.min(ahead(n), Math.max(n, end + (side * px) / step)) });
    }
    const x = e.clientX - box.current!.getBoundingClientRect().left;
    const k = Math.exp(Math.max(-120, Math.min(120, e.deltaY * px)) * 0.0012);
    if (x > W) return stretch({ lo, hi }, k);
    /* Di candle terbaru, tepi kanan yang tetap. Saat melihat ke belakang, titik di bawah kursor. */
    zoom(k, Math.abs(end - N) < 0.5 ? 1 : Math.min(1, x / P));
  };
  const wheel = useRef(roll);
  useEffect(() => {
    wheel.current = roll;
  });
  useEffect(() => {
    const el = box.current;
    if (!el) return;
    const on = (e: WheelEvent) => {
      if ((!wheelZoom && !e.ctrlKey) || (e.target as Element).closest(".nx-guide")) return;
      e.preventDefault();
      wheel.current(e);
    };
    el.addEventListener("wheel", on, { passive: false });
    return () => el.removeEventListener("wheel", on);
  }, [box, wheelZoom]);

  /* Pilih order: penanda dulu, lalu garis entry terdekat. Tekan ruang kosong atau Esc untuk menutup. */
  const markY = (m: (typeof markers)[number]) => {
    const c = candles[m.at]!;
    return (m.side === "buy") !== (m.kind === "exit") ? Y(c.l) + 13 : Y(c.h) - 13;
  };
  const hit = (x: number, y: number): string | null => {
    for (const m of markers)
      if (m.orderId && m.at >= off && m.at < last1 && Math.hypot(X(m.at) - x, markY(m) - y) <= HIT_MARK) return m.orderId;
    let best: string | null = null;
    let d = HIT_LINE;
    for (const o of orders) {
      const q = Math.abs(Y(o.entry) - y);
      if (q <= d) {
        d = q;
        best = o.id;
      }
    }
    return best;
  };
  const press = (x: number, y: number) => {
    setTip(null);
    const id = hit(x, y);
    if (id) pick(id);
    else if (so) pick(sel);
  };
  const pressRef = useRef(press);
  useEffect(() => {
    pressRef.current = press;
  });
  useEffect(() => {
    const chart = api.current?.chart;
    if (!chart) return;
    const on = (m: { point?: { x: number; y: number } | undefined }) => {
      if (m.point) pressRef.current(m.point.x, m.point.y);
    };
    chart.subscribeClick(on);
    return () => chart.unsubscribeClick(on);
  }, []);
  const close = useCallback(() => {
    setOwn(null);
    onFocus?.(null);
  }, [onFocus]);
  useEffect(() => {
    if (!sel) return;
    const k = (e: KeyboardEvent) => {
      if (e.key === "Escape") close();
    };
    window.addEventListener("keydown", k);
    return () => window.removeEventListener("keydown", k);
  }, [sel, close]);

  /* Turunan untuk lapisan */
  const last = candles[N - 1]!;
  const lastCol = last.c >= last.o ? "var(--chart-candle-up)" : "var(--chart-candle-down)";
  const ticks = priceTicks(lo, hi, Math.max(4, Math.round((H - top) / 56)));
  const dates = timeTicks(candles, step, off, last1).map((q) => ({ ...q, x: X(q.at) }));
  /* Satu candle di luar tepi ikut digambar supaya garis tidak terputus saat digeser setengah candle. */
  const seen = (i: number) => i >= off - 1 && i <= last1;
  const pathBy = (a: (number | null)[], y: (v: number) => number) => {
    let d = "";
    a.forEach((v, i) => {
      if (v != null && seen(i)) d += `${d ? "L" : "M"}${X(i).toFixed(1)} ${y(v).toFixed(1)}`;
    });
    return d;
  };
  const lineP = (a: (number | null)[]) => pathBy(a, Y);
  const right = stack(
    [
      ...lines.map((l) => ({ price: l.price, col: `var(${LINE[l.kind][0]})`, soft: false })),
      ...axis.map((l) => ({ price: l.price, col: `var(${l.v})`, soft: false })),
      ...(so
        ? [
            { price: so.entry, col: botVar(so.bot), soft: false },
            ...lv.filter((l) => !l.done).map((l) => ({ price: l.price, col: `var(${l.v})`, soft: !l.main })),
          ]
        : orders.map((o) => ({ price: o.entry, col: botVar(o.bot), soft: false }))),
      { price: last.c, col: lastCol, soft: false },
      ...(ask ? [{ price: ask, col: "var(--warn)", soft: false }] : []),
    ]
      .map((t) => ({ ...t, y: Y(t.price) }))
      .filter((t) => t.y > top - 4 && t.y < H + 4),
    top + 9,
    H - 9,
    19,
  );
  const x0 = so ? Math.max(0, Math.min(X(so.at) - step / 2, P - 20)) : 0;
  /* Label rencana berada di kiri kotaknya, supaya nama level di kanan tetap terbaca. Bila tidak ada tempat, tetap di kanan. */
  const beside = !!so && x0 >= chars * (dense ? 5.6 : 6.6) + 34;
  const groups = so && !beside ? [] : groupLevels(levels, Y, top, H, Math.floor((zone - 24) / 6.1));
  const vp = vpvr ? volumeByPrice(shown) : [];
  const vw = (zone - 4) * 0.95;
  const wallMax = Math.max(1, ...walls.map((q) => q.size));
  const inside = (y: number) => y >= top - 2 && y <= H;
  const hc = hover ? candles[Math.min(N - 1, Math.max(0, hover.i))] : undefined;
  const lc = hc || last;
  const chg = lc.c - lc.o;
  const block = (price: number, v: string) => (
    <rect
      x={x0}
      width={W - x0}
      y={Math.min(Y(price), Y(so!.entry))}
      height={Math.abs(Y(price) - Y(so!.entry))}
      fill={`var(${v})`}
      fillOpacity=".16"
      stroke={`var(${v})`}
      strokeOpacity=".55"
    />
  );

  /* Label di ruang kosong kanan */
  type Tag = { key: string; y: number; h: number; node: (st: CSSProperties) => ReactNode };
  const orderTag = (o: (typeof orders)[number]): Tag => ({
    key: "o" + o.id,
    y: Y(o.entry),
    h: 24,
    node: (st) => {
      const on = o.id === sel;
      return (
        <button
          key={"o" + o.id}
          type="button"
          className={cx("nx-otag nx-num", on && "is-on")}
          style={{ ...st, "--bot": botVar(o.bot) }}
          aria-pressed={on}
          aria-label={`${shortOf(o.bot)} ${o.pnl}, ${on ? "tutup" : "buka"} rencana order ${botOf(o.bot).name}`}
          onClick={(e) => {
            e.stopPropagation();
            pick(o.id);
          }}
        >
          <svg width="11" height="11" viewBox="-8 -8 16 16" aria-hidden>
            <path d={glyph(o.bot, 6, o.side === "sell")} fill="var(--bot)" />
          </svg>
          <span>{shortOf(o.bot)}</span>
          <b className={`nx-${o.tone}`}>{o.pnl}</b>
        </button>
      );
    },
  });
  const tags: Tag[] = [
    ...lines
      .filter((l) => l.label)
      .map((l, i) => ({
        key: "l" + i,
        h: 18,
        y: Y(l.price),
        node: (st: CSSProperties) => (
          <span key={"l" + i} className="nx-ltag nx-num" style={{ ...st, color: `var(${LINE[l.kind][0]})` }}>
            {l.label}
          </span>
        ),
      })),
    ...(so
      ? [
          orderTag(so),
          ...lv.map((l) => ({
            key: l.key,
            h: 20,
            y: Y(l.price),
            node: (st: CSSProperties) => (
              <span key={l.key} className={cx("nx-ltag nx-num", l.done ? "is-done" : `nx-${l.tone}`)} style={st}>
                {l.done ? <Icon name="check" size={12} label="Sudah terlewati" /> : null}
                <span>{l.head}</span>
                {l.money && !l.done ? <b>{l.money}</b> : null}
              </span>
            ),
          })),
        ]
      : orders.map(orderTag)),
    ...(so && !beside
      ? []
      : [
          ...walls.map((l, i) => ({
            key: "w" + i,
            h: 16,
            y: Y(l.price),
            node: (st: CSSProperties) => (
              <span
                key={"w" + i}
                className={`nx-ltag nx-num nx-${l.side === "buy" ? "up" : "down"}`}
                style={{ ...st, height: 16 }}
              >
                Wall {l.label}
              </span>
            ),
          })),
          ...groups.map((g) => ({
            key: "g" + g.key,
            h: 16,
            y: g.y,
            node: (st: CSSProperties) => {
              const on = tip === g.key;
              return (
                <button
                  key={"g" + g.key}
                  type="button"
                  className={cx("nx-lv nx-num", on && "is-on", g.swept && "is-swept")}
                  style={{ ...st, color: `var(${g.v})`, maxWidth: on ? undefined : zone - 2 }}
                  aria-expanded={on}
                  aria-label={`${on ? "" : `${g.text}: `}${g.items
                    .map((q) => `${q.label} ${nf(q.price, digits)}${q.swept ? " swept" : ""}`)
                    .join(" ")}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    setTip(on ? null : g.key);
                  }}
                >
                  {on ? (
                    g.items.map((q, i) => (
                      <span key={i}>
                        <b>{q.label}</b> {nf(q.price, digits)}
                        {q.swept ? " swept" : ""}
                      </span>
                    ))
                  ) : (
                    <span>{g.text}</span>
                  )}
                </button>
              );
            },
          })),
        ]),
  ];
  /* Chart pendek tidak memuat semua label. Label order tetap, label level terjauh dari harga dilepas lebih dulu. */
  const shownTags = tags.filter((t) => inside(t.y));
  const must = new Set(orders.map((o) => "o" + o.id));
  while (shownTags.reduce((n, t) => n + (t.h || (dense ? 17 : 20)) + 1, 0) > H - top - 4) {
    const spare = shownTags.filter((t) => !must.has(t.key) && !lv.some((l) => l.key === t.key));
    if (!spare.length) break;
    const far = spare.reduce((p, q) => (Math.abs(q.y - Y(last.c)) > Math.abs(p.y - Y(last.c)) ? q : p));
    shownTags.splice(shownTags.indexOf(far), 1);
  }
  const mine = (t: { key: string }) => beside && lv.some((l) => l.key === t.key);
  const column = (of: typeof tags) => stack(of, top + 9, H - 9, dense ? 18 : 21);
  const plan = column(shownTags.filter(mine));
  const left = column(shownTags.filter((t) => !mine(t)));

  /* Nama di dekat penanda. Bila beberapa order masuk di candle yang berdekatan, namanya disusun menjauh.
     Nama yang tetap tidak punya tempat tidak ditulis: penandanya sudah berwarna sesuai pembuatnya. */
  const named: { x: number; y: number; half: number }[] = [];
  /* Label order di kanan bisa menjorok ke dalam chart. Lebarnya diperkirakan dari jumlah hurufnya. */
  const pills = new Map(orders.map((o) => ["o" + o.id, W - (`${shortOf(o.bot)} ${o.pnl}`.length * 6.6 + 40)]));
  const marks = markers
    .filter((m) => m.at >= off && m.at < last1 && markY(m) > top + 6)
    .map((m) => {
      const ex = m.kind === "exit";
      const away = (m.side === "buy") !== ex ? 1 : -1;
      const side = !ex && step > 11 ? (m.side === "buy" ? " Buy" : " Sell") : "";
      let label = step > 4.5 && !so && (!ex || step > 11) ? `${ex ? m.pnl : shortOf(m.bot)}${side}` : null;
      const [x, y] = [X(m.at), markY(m)];
      let dy = away > 0 ? 19 : -11;
      if (label) {
        const half = label.length * 3.4;
        const taken = () =>
          named.some((q) => Math.abs(q.x - x) < q.half + half && Math.abs(q.y - y - dy) < 13) ||
          left.some((q) => x + half > (pills.get(q.key) ?? W) && Math.abs(q.ty - y - dy + 4) < 20);
        for (let k = 0; k < 4 && taken(); k++) dy += away * 13;
        if (taken()) label = null;
        else named.push({ x, y: y + dy, half });
      }
      return { m, ex, label, x, y, dy };
    });
  /* Pola candle, yang terkonfirmasi ditempatkan lebih dulu. Tanda yang berhimpit bergeser menjauh, yang gagal dilepas. */
  const rank = { ok: 0, wait: 1, fail: 2 };
  const placed: { x: number; y: number }[] = marks.map((m) => ({ x: m.x, y: m.y }));
  const shapes = patterns
    .filter((q) => q.at >= off && q.at < last1)
    .sort((p, q) => rank[p.done ? "fail" : (p.state ?? "wait")] - rank[q.done ? "fail" : (q.state ?? "wait")])
    .flatMap((q) => {
      const c = candles[q.at]!;
      const away = q.side === "buy" ? 1 : -1;
      const x = X(q.at);
      let y = away > 0 ? Y(c.l) + 12 : Y(c.h) - 12;
      const busy = () =>
        placed.some((m) => Math.hypot(m.x - x, m.y - y) < 15) ||
        named.some((m) => Math.abs(m.x - x) < m.half + 8 && Math.abs(m.y - 4 - y) < 13);
      if (q.state === "fail" && busy()) return [];
      for (let k = 0; k < 4 && busy(); k++) y += away * 16;
      if (y < top + 8 || y > H - 8) return [];
      placed.push({ x, y });
      return [{ q, x, y, dy: away > 0 ? 19 : -11, text: null as string | null }];
    });
  for (const s of shapes) {
    if (s.q.state !== "ok" || s.q.done || !s.q.text || so || step <= 4.5) continue;
    const shownText = s.q.grade ? `${s.q.text} · ${s.q.grade}` : s.q.text;
    const half = shownText.length * 3.4;
    const y = s.y + s.dy;
    if (
      y > top + 10 &&
      y < H - 4 &&
      !named.some((k) => Math.abs(k.x - s.x) < k.half + half && Math.abs(k.y - y) < 13) &&
      !placed.some((k) => Math.abs(k.x - s.x) < half + 8 && Math.abs(k.y - y + 4) < 12) &&
      !left.some((k) => s.x + half > (pills.get(k.key) ?? W) && Math.abs(k.ty - y + 4) < 20)
    ) {
      s.text = shownText;
      named.push({ x: s.x, y, half });
    }
  }
  /* Nama zona mengalah pada penanda, namanya, dan label order. Isi zonanya tetap digambar. */
  const zoneFree = (x: number, y: number, label = "") => {
    const end = x + label.length * 6.4;
    /* Kiri atas dipakai keterangan rekomendasi. */
    if (overlay && y < top + 40 && x < W * 0.6) return false;
    return (
      !named.some((q) => q.x + q.half > x && q.x - q.half < end && Math.abs(q.y - y) < 13) &&
      !marks.some((q) => q.x + 8 > x && q.x - 8 < end && Math.abs(q.y - y + 4) < 13) &&
      !left.some((q) => end > (pills.get(q.key) ?? W) && Math.abs(q.ty - y + 4) < 18)
    );
  };
  const layer: CSSProperties = { position: "absolute", inset: 0, pointerEvents: "none" };
  const clip: CSSProperties = { overflow: "hidden" };
  const macdMax = macd ? Math.max(...[...macd.line, ...macd.signal, ...macd.hist].map((v) => Math.abs(v ?? 0))) || 1 : 1;
  const macdY = (q: number) => H + TIME + (rsi ? SUB : 0) + SUB / 2 - (q / macdMax) * (SUB / 2 - 5);
  const rsiY = (v: number) => H + TIME + 4 + (1 - v / 100) * (SUB - 8);

  return (
    <div className={cx("nx-chartbox", dense && "is-dense")}>
      <div
        ref={box}
        className="nx-chart"
        style={{
          height,
          touchAction: wheelZoom || manual ? "none" : "pan-y",
          cursor: hover && hit(hover.x, hover.y) ? "pointer" : "crosshair",
        }}
        onPointerDown={lift}
      >
        <svg width={w} height={height} style={layer} aria-hidden>
          {ticks.map((t, i) => (
            <line key={i} x1="0" x2={W} y1={Y(t)} y2={Y(t)} stroke="var(--chart-grid)" />
          ))}
          {dates.map((q) => (
            <line key={q.at} x1={q.x} x2={q.x} y1={top} y2={H} stroke="var(--chart-grid)" />
          ))}
          <svg width={W} height={H} style={clip}>
            {so && so.tp != null ? block(so.tp, "--chart-tp") : null}
            {so && so.sl != null ? block(so.sl, STOP[so.slKind || "sl"][2]) : null}
            {zones.map((z, i) => {
              const zx = Math.max(0, X(Math.max(off, z.from)));
              return (
                <g key={i} opacity={so ? 0.4 : 1}>
                  <rect
                    x={zx}
                    width={Math.max(0, W - zx)}
                    y={Y(z.top)}
                    height={Math.max(2, Y(z.bottom) - Y(z.top))}
                    fill="var(--chart-zone)"
                  />
                  {zoneFree(zx + 6, Y(z.bottom) - 4, z.label) ? (
                    <text x={zx + 6} y={Y(z.bottom) - 4} className="nx-axis">
                      {z.label}
                    </text>
                  ) : null}
                </g>
              );
            })}
            {vp.map((q, i) => {
              const y = Y(q.hi) + 0.5;
              const hh = Math.max(1, Y(q.lo) - Y(q.hi) - 1);
              const ww = q.t * vw;
              const uw = (ww * q.up) / (q.up + q.dn || 1);
              return (
                <g key={i} opacity={(q.va ? 0.42 : 0.2) * (so ? 0.35 : 1)}>
                  <rect x={W - ww} width={Math.max(0, ww - uw)} y={y} height={hh} fill="var(--chart-candle-down)" />
                  <rect x={W - uw} width={uw} y={y} height={hh} fill="var(--chart-candle-up)" />
                </g>
              );
            })}
            {walls
              .filter((q) => inside(Y(q.price)))
              .map((q, i) => {
                const ww = zone * (0.35 + 0.6 * (q.size / wallMax));
                return (
                  <rect
                    key={i}
                    x={W - ww}
                    width={ww}
                    y={Y(q.price) - 4}
                    height="8"
                    rx="2"
                    fill={`var(--${q.side === "buy" ? "up" : "down"}-fill)`}
                    opacity={so ? 0.2 : 0.5}
                  />
                );
              })}
            {levels
              .filter((l) => inside(Y(l.price)))
              .map((l, i) => {
                const [v, d, sw] = LEVEL[l.kind];
                return (
                  <line
                    key={i}
                    x1="0"
                    x2={W}
                    y1={Y(l.price)}
                    y2={Y(l.price)}
                    stroke={`var(${v})`}
                    strokeDasharray={d}
                    strokeWidth={sw}
                    opacity={so && !beside ? 0.12 : so ? 0.2 : l.swept ? 0.2 : l.kind === "poc" ? 0.65 : 0.4}
                  />
                );
              })}
            {bands ? (
              <g>
                <path
                  d={`${lineP(bands.upper)}${lineP(bands.lower)
                    .split(/(?=[ML])/)
                    .reverse()
                    .map((q) => "L" + q.slice(1))
                    .join("")}Z`}
                  fill="var(--chart-ema-mid)"
                  opacity=".07"
                />
                {[bands.upper, bands.mid, bands.lower].map((q, i) => (
                  <path
                    key={i}
                    d={lineP(q)}
                    fill="none"
                    stroke="var(--chart-ema-mid)"
                    strokeWidth="1"
                    strokeDasharray={i === 1 ? "3 3" : undefined}
                    opacity=".8"
                  />
                ))}
              </g>
            ) : null}
          </svg>
        </svg>

        <div style={{ position: "absolute", left: 0, top: 0, width: W, height: H, overflow: "hidden", zIndex: 0 }}>
          <div ref={host} style={{ position: "absolute", left: 1, top: 0, width: W, height: H + 1 }} />
        </div>

        <svg
          width={w}
          height={height}
          viewBox={`0 0 ${w} ${height}`}
          role="img"
          aria-label={`Chart harga, terakhir ${nf(last.c, digits)}`}
          style={layer}
        >
          {ticks.map((t, i) =>
            right.every((q) => Math.abs(q.ty - Y(t)) > 16) ? (
              <text key={i} x={W + 8} y={Y(t) + 4} className="nx-axis">
                {nf(t, digits)}
              </text>
            ) : null,
          )}
          <svg width={W} height={H} style={clip}>
            {smas.map((d, i) => (
              <path key={i} d={lineP(d)} fill="none" stroke="var(--text)" strokeWidth="1.3" strokeDasharray="6 3" opacity=".7" />
            ))}
            {vwap ? <path d={lineP(vwap)} fill="none" stroke="var(--chart-vwap)" strokeWidth="1.6" /> : null}
            {emas.map((e, i) => (
              <path key={i} d={lineP(e.data)} fill="none" stroke={`var(--chart-ema-${e.speed})`} strokeWidth="1.5" />
            ))}
            <line x1="0" x2={W} y1={Y(last.c)} y2={Y(last.c)} stroke={lastCol} strokeDasharray="1 3" />
            {ask && inside(Y(ask)) ? (
              <g className="nx-ask">
                <line x1="0" x2={W} y1={Y(ask)} y2={Y(ask)} stroke="var(--warn)" strokeDasharray="4 3" />
                <text x={W - 4} y={Y(ask) - 4} textAnchor="end" className="nx-axis" style={{ fill: "var(--warn)", fontWeight: 700 }}>
                  Ask
                </text>
              </g>
            ) : null}
            {lines
              .filter((l) => inside(Y(l.price)))
              .map((l, i) => (
                <line
                  key={i}
                  x1="0"
                  x2={W}
                  y1={Y(l.price)}
                  y2={Y(l.price)}
                  stroke={`var(${LINE[l.kind][0]})`}
                  strokeDasharray={LINE[l.kind][1]}
                  strokeWidth="1.3"
                />
              ))}
            {lv.map((l) => (
              <line
                key={l.key}
                x1={x0}
                x2={W}
                y1={Y(l.price)}
                y2={Y(l.price)}
                stroke={`var(${l.v})`}
                strokeWidth={l.main ? 1.8 : 1.3}
                strokeDasharray={l.main ? "6 4" : "2 4"}
                opacity={l.done ? 0.55 : 1}
              />
            ))}
            {orders
              .filter((o) => inside(Y(o.entry)))
              .map((o) => (
                <line
                  key={o.id}
                  x1={Math.max(0, X(o.at))}
                  x2={W}
                  y1={Y(o.entry)}
                  y2={Y(o.entry)}
                  opacity={so && o.id !== sel ? 0.25 : 1}
                  stroke={botVar(o.bot)}
                  strokeWidth={o.id === sel ? 2.2 : 1.4}
                />
              ))}
            {marks.map(({ m, ex, label, x, y, dy }, i) => (
              <g key={i} transform={`translate(${x} ${y})`} opacity={so && m.orderId !== sel ? 0.3 : 1}>
                <path
                  d={glyph(m.bot, 6, m.side === "sell")}
                  fill={ex ? "var(--surface-1)" : botVar(m.bot)}
                  stroke={ex ? botVar(m.bot) : "var(--surface-1)"}
                  strokeWidth={ex ? 2 : 1}
                  strokeLinejoin="round"
                />
                {label ? (
                  <text y={dy} textAnchor="middle" className="nx-axis nx-mklabel" style={{ fill: botVar(m.bot) }}>
                    {label}
                  </text>
                ) : null}
              </g>
            ))}
            {shapes.map(({ q, x, y, dy, text }) => {
              const col = `var(--chart-candle-${q.side === "buy" ? "up" : "down"})`;
              return (
                <g
                  key={`${q.at}${q.side}`}
                  data-pattern={q.state}
                  data-grade={q.grade}
                  data-done={q.done || undefined}
                  opacity={so ? 0.2 : q.state === "fail" || q.done ? 0.35 : 1}
                >
                  {q.state === "ok" && !q.done && q.grade === "A+" ? (
                    <circle cx={x} cy={y} r="10" fill="none" stroke={col} strokeWidth="1.2" opacity="0.55" />
                  ) : null}
                  <circle cx={x} cy={y} r="7" fill={q.state === "ok" ? col : "var(--surface-3)"} stroke={col} />
                  <text
                    x={x}
                    y={y + 3.5}
                    textAnchor="middle"
                    className="nx-axis"
                    style={{ fontSize: 10, fontWeight: 700, fill: q.state === "ok" ? "var(--canvas)" : col }}
                  >
                    {q.label[0]}
                  </text>
                  {text ? (
                    <text x={x} y={y + dy} textAnchor="middle" className="nx-axis nx-mklabel" style={{ fill: col }}>
                      {text}
                    </text>
                  ) : null}
                </g>
              );
            })}
            {hc && hover && !so ? (
              <g stroke="var(--text-muted)" strokeDasharray="3 3">
                <line x1={X(hover.i)} x2={X(hover.i)} y1={top} y2={H} />
                <line x1="0" x2={W} y1={hover.y} y2={hover.y} />
              </g>
            ) : null}
          </svg>
          {right.map((t, i) => (
            <g key={i}>
              {t.soft ? null : <rect x={W + 2} y={t.ty - 9} width={axisW - 4} height="18" rx="6" fill={t.col} />}
              <text
                x={W + axisW / 2}
                y={t.ty + 4}
                textAnchor="middle"
                className="nx-axis"
                style={{ fill: t.soft ? t.col : "var(--canvas)", fontWeight: 700 }}
              >
                {nf(t.price, digits)}
              </text>
            </g>
          ))}
          {dates.map((q) => (
            <text
              key={q.at}
              x={Math.min(W - 18, Math.max(18, q.x))}
              y={H + 15}
              textAnchor="middle"
              className="nx-axis"
              style={q.day ? { fill: "var(--text)", fontWeight: 700 } : undefined}
            >
              {q.text}
            </text>
          ))}
          {(dates.length ? [] : times).map((t, i) => {
            const at = Math.round(((i + 0.5) / times.length) * N);
            return at >= off && at < last1 ? (
              <text key={i} x={Math.min(W - 18, Math.max(18, X(at)))} y={H + 15} textAnchor="middle" className="nx-axis">
                {t}
              </text>
            ) : null;
          })}
          {events.map((q, i) => {
            const x = Math.min(W - 10, Math.max(10, X(q.at)));
            return (
              <g key={i}>
                <line x1={x} x2={x} y1={top} y2={H} stroke="var(--warn)" strokeDasharray="1 5" opacity=".6" />
                <circle cx={x} cy={H} r="6" fill="var(--warn)" />
                <text
                  x={x}
                  y={H + 3.5}
                  textAnchor="middle"
                  className="nx-axis"
                  style={{ fontSize: 10, fontWeight: 700, fill: "var(--canvas)" }}
                >
                  !
                </text>
              </g>
            );
          })}
          {hc && hover && hover.y >= top && hover.y <= H ? (
            <g>
              <rect
                x={W + 2}
                y={hover.y - 9}
                width={axisW - 4}
                height="18"
                rx="6"
                fill="var(--surface-3)"
                stroke="var(--line-strong)"
              />
              <text x={W + axisW / 2} y={hover.y + 4} textAnchor="middle" className="nx-axis" style={{ fill: "var(--text)" }}>
                {nf(lo + ((H - hover.y) / (H - top)) * (hi - lo), digits)}
              </text>
              {stamp(hc) && hover.i < N ? (
                <g transform={`translate(${Math.min(W - 46, Math.max(46, X(hover.i)))} ${H})`}>
                  <rect x="-46" y="1" width="92" height="18" rx="6" fill="var(--surface-3)" stroke="var(--line-strong)" />
                  <text y="14" textAnchor="middle" className="nx-axis" style={{ fill: "var(--text)" }}>
                    {stamp(hc)}
                  </text>
                </g>
              ) : null}
            </g>
          ) : null}
          {macd ? (
            <g>
              {macd.hist.map((q, i) =>
                q === null || i < off || i >= last1 ? null : (
                  <rect
                    key={i}
                    x={X(i) - bw / 2}
                    width={bw}
                    y={Math.min(macdY(0), macdY(q))}
                    height={Math.max(0.5, Math.abs(macdY(q) - macdY(0)))}
                    fill={q >= 0 ? "var(--chart-candle-up)" : "var(--chart-candle-down)"}
                    opacity=".45"
                  />
                ),
              )}
              <path d={pathBy(macd.line, macdY)} fill="none" stroke="var(--info)" strokeWidth="1.5" />
              <path d={pathBy(macd.signal, macdY)} fill="none" stroke="var(--warn)" strokeWidth="1.3" />
              <text x={W + 8} y={macdY(0) + 4} className="nx-axis">
                MACD
              </text>
            </g>
          ) : null}
          {rsi ? (
            <g>
              {[70, 30].map((v) => (
                <line key={v} x1="0" x2={W} y1={rsiY(v)} y2={rsiY(v)} stroke="var(--line-strong)" strokeDasharray="2 4" />
              ))}
              <path d={pathBy(rsi, rsiY)} fill="none" stroke="var(--chart-ema-slow)" strokeWidth="1.5" />
              <text x={W + 8} y={rsiY(50) + 4} className="nx-axis">
                RSI {Math.round(rsi[last1 - 1] ?? 0)}
              </text>
            </g>
          ) : null}
        </svg>

        {legend ? (
          <div className="nx-legend caption nx-num">
            <span>
              <b>{legend.symbol}</b> · {legend.timeframe}
              {legend.spread ? <span className="nx-muted"> · Spread {legend.spread}</span> : null}
              {legend.trend ? <span className={`nx-trend nx-${legend.trend.tone}`}>{legend.trend.label}</span> : null}
            </span>
            <span className="nx-legend-ohlc">
              {(
                [
                  ["O", lc.o],
                  ["H", lc.h],
                  ["L", lc.l],
                  ["C", lc.c],
                ] as const
              ).map(([k, v]) => (
                <span key={k}>
                  <span className="nx-muted">{k}</span> {nf(v, digits)}
                </span>
              ))}
              <span className={chg >= 0 ? "nx-up" : "nx-down"}>
                {chg >= 0 ? "+" : "-"}
                {nf(Math.abs(chg), digits)}
              </span>
            </span>
          </div>
        ) : null}
        <div className="nx-scale is-price" style={{ left: W, width: axisW, height: H }} {...scaler("price")} />
        <div className="nx-scale is-time" style={{ top: H, width: W, height: TIME }} {...scaler("time")} />
        {manual ? (
          <button
            type="button"
            className="nx-scale-auto"
            style={{ left: W + 2, top: H + 1, width: axisW - 4 }}
            aria-label="Skala harga otomatis"
            onClick={() => setManual(null)}
          >
            Auto
          </button>
        ) : null}
        {left.map((t) => t.node({ top: t.ty, right: axisW + 4 }))}
        {plan.map((t) => t.node({ top: t.ty, right: w - x0 + 6 }))}
        {overlay?.({
          x: X,
          y: Y,
          at: (x) => end - 0.5 - (P - x) / step,
          price: (y) => lo + ((H - y) / (H - top)) * (hi - lo),
          width: W,
          plot: P,
          height: H,
          top,
          patterns: so ? [] : shapes,
          focused: !!so,
        })}
      </div>
      {controls || footer ? (
        <div className="nx-chartfoot">
          <div className="nx-grow">
            {footer || (
              <span className="caption nx-muted nx-num">
                {so ? (
                  <>
                    <b className="nx-text">{botOf(so.bot).name}</b> {so.side === "buy" ? "Buy" : "Sell"} {so.lot}
                    {so.r ? ` · ${so.r}` : ""}
                  </>
                ) : orders.length ? (
                  `${orders.length} order terbuka. Tekan untuk melihat SL dan TP.`
                ) : null}
              </span>
            )}
          </div>
          {controls ? (
            <div className="nx-zoom" role="group" aria-label="Perbesaran chart">
              {Math.abs(end - N) > 0.5 ? (
                <IconButton
                  variant="ghost"
                  icon="latest"
                  label="Ke harga terbaru"
                  onClick={() => setView((v) => v && { ...v, end: N })}
                />
              ) : null}
              <IconButton variant="ghost" icon="minus" label="Perkecil" disabled={n >= N} onClick={() => zoom(1.35)} />
              <IconButton
                variant="ghost"
                icon="fit"
                label="Tampilkan grafik utuh"
                active={n >= N}
                onClick={() => {
                  setTip(null);
                  setManual(null);
                  setView(n >= N ? null : { n: N, end: N });
                }}
              />
              <IconButton variant="ghost" icon="plus" label="Perbesar" disabled={n <= 12} onClick={() => zoom(0.74)} />
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
