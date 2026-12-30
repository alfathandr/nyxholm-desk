/** Pola candle dan konfirmasi multi-faktor ketat (Grade A / A+ saja). */
import type { Candle, ChartLevel, ChartPattern, PatternFactor, PatternGrade } from "@/components/ui/types";
import type { TradingChartMarketContext, TradingChartVolumeProfile } from "@/lib/api/types/autopilot";
import type { TradingCalendarEvent } from "@/lib/api/types/trading";
import { adxSeries, atrSeries, bollinger, ema, macd, rsi, rvolSeries, vwap, type Series } from "./indicators";

export type PatternKind = "sweep" | "engulfing" | "tweezer" | "hammer";
/** Yang terkuat dulu. Satu candle hanya menampilkan satu pola. */
const ORDER: PatternKind[] = ["sweep", "engulfing", "tweezer", "hammer"];
export interface Found {
  at: number;
  side: "buy" | "sell";
  kind: PatternKind;
  trendContext?: "trend_aligned" | "counter_trend" | null;
  muted?: boolean;
}
export interface Place {
  /** Harga level penting. */
  levels: number[];
  zones: { from: number; top: number; bottom: number }[];
}
export interface ConfirmContext {
  levels?: ChartLevel[];
  zones?: { from: number; top: number; bottom: number }[];
  market?: TradingChartMarketContext | null;
  volumeProfile?: TradingChartVolumeProfile | null;
  events?: TradingCalendarEvent[];
  walls?: { side: "buy" | "sell"; price: number; size?: number }[];
  spread?: number;
  isCrypto?: boolean;
}
export interface ConfirmationReport {
  passed: boolean;
  grade: PatternGrade;
  score: number;
  hardFail: string | null;
  factors: PatternFactor[];
}
export interface PrecomputedIndicators {
  ema20: Series;
  ema50: Series;
  atr14: Series;
  adx14: Series;
  rvol20: Series;
  rsi14: Series;
  macd12: { line: Series; signal: Series; hist: Series };
  vwapLine: Series | null;
  bb: { upper: Series; mid: Series; lower: Series };
}

/** Jumlah candle terakhir yang diperiksa. */
export const LOOKBACK = 60;
/** Ambang ketat: hanya Grade A (70–84) dan A+ (≥85) yang lolos konfirmasi. */
export const STRICT_MIN_SCORE = 70;
const SWING = 20;
const NEAR = 0.3;
const STRONG_LEVEL = new Set<ChartLevel["kind"]>(["liquidity", "session", "vah", "val", "poc"]);
const isStrongLevel = (l: ChartLevel) => !l.swept && (STRONG_LEVEL.has(l.kind) || l.label === "R3" || l.label === "S3");

const atr = (c: Candle[], i: number, n = 14) => {
  let sum = 0;
  for (let k = i - n + 1; k <= i; k++)
    sum += Math.max(c[k]!.h - c[k]!.l, Math.abs(c[k]!.h - c[k - 1]!.c), Math.abs(c[k]!.l - c[k - 1]!.c));
  return sum / n;
};

const median = (vals: number[]) => {
  if (!vals.length) return 0;
  const s = [...vals].sort((a, b) => a - b);
  const mid = Math.floor(s.length / 2);
  return s.length % 2 ? s[mid]! : (s[mid - 1]! + s[mid]!) / 2;
};

function precomputeIndicators(c: Candle[]): PrecomputedIndicators {
  return {
    ema20: ema(c, 20),
    ema50: ema(c, 50),
    atr14: atrSeries(c, 14),
    adx14: adxSeries(c, 14),
    rvol20: rvolSeries(c, 20),
    rsi14: rsi(c, 14),
    macd12: macd(c, 12, 26, 9),
    vwapLine: vwap(c),
    bb: bollinger(c, 20, 2),
  };
}

/** Fallback ATR untuk array candle pendek (misal < 15 bar pada pengujian unit). */
function atrAt(c: Candle[], ind: PrecomputedIndicators, i: number): number {
  const v = ind.atr14[i];
  if (v !== null && v !== undefined && v > 0) return v;
  let sum = 0;
  let count = 0;
  for (let k = Math.max(0, i - 13); k <= i; k++) {
    const b = c[k]!;
    const pc = k > 0 ? c[k - 1]!.c : b.o;
    sum += Math.max(b.h - b.l, Math.abs(b.h - pc), Math.abs(b.l - pc));
    count++;
  }
  return count ? sum / count : 0;
}

/** Hammer, Shooting Star, dan Engulfing di dekat level penting. Bentuknya sama dengan definisi di server. */
export function shapesOf(c: Candle[], place: Place, back = LOOKBACK): Found[] {
  const out: Found[] = [];
  /* Candle terakhir masih berjalan. */
  for (let i = Math.max(SWING, c.length - 1 - back); i < c.length - 1; i++) {
    const [p, q] = [c[i - 1]!, c[i]!];
    const range = q.h - q.l;
    const unit = atr(c, i);
    if (!(range >= unit * 0.8)) continue;
    const [low, high] = [Math.min(q.o, q.c), Math.max(q.o, q.c)];
    const body = high - low;
    /* `far` ujung penolakan, `edge` badan candle di sisi yang sama. */
    const near = (side: "buy" | "sell", far: number) => {
      const d = side === "buy" ? 1 : -1;
      const edge = side === "buy" ? low : high;
      const before = c.slice(i - SWING, i - 1);
      const swing = side === "buy" ? Math.min(...before.map((b) => b.l)) : Math.max(...before.map((b) => b.h));
      const hit = (v: number) => (v - far) * d >= -NEAR * unit && (edge - v) * d >= 0;
      return (
        (far - swing) * d <= NEAR * unit ||
        place.levels.some(hit) ||
        place.zones.some((z) => z.from < i && z.top >= Math.min(far, edge) && z.bottom <= Math.max(far, edge))
      );
    };
    const add = (kind: PatternKind, side: "buy" | "sell", far: number) => near(side, far) && out.push({ at: i, side, kind });
    /* Badan yang biasa saja menelan candle kecil belum berarti apa-apa. */
    const strong = body >= unit * 0.6;
    if (strong && p.c < p.o && q.c > q.o && q.o <= p.c && q.c >= p.o) add("engulfing", "buy", Math.min(p.l, q.l));
    if (strong && p.c > p.o && q.c < q.o && q.o >= p.c && q.c <= p.o) add("engulfing", "sell", Math.max(p.h, q.h));
    if (low - q.l >= body * 2 && q.h - high <= range * 0.25) add("hammer", "buy", q.l);
    if (q.h - high >= body * 2 && low - q.l <= range * 0.25) add("hammer", "sell", q.h);
  }
  return out;
}

/**
 * Konfirmasi struktur candle murni.
 * Sweep memakai aturan bot: tutup melewati badan candle sweep tanpa melewati ujungnya. Pola lain harus tutup melewati ujung
 * candle polanya.
 */
export function stateOf(c: Candle[], f: Found): ChartPattern["state"] {
  const [p, n] = [c[f.at]!, c[f.at + 1]];
  if (!n || f.at + 1 >= c.length - 1) return "wait";
  const buy = f.side === "buy";
  if (f.kind !== "sweep") return (buy ? n.c > p.h : n.c < p.l) ? "ok" : "fail";
  return (buy ? n.c > Math.max(p.o, p.c) && n.l >= p.l : n.c < Math.min(p.o, p.c) && n.h <= p.h) ? "ok" : "fail";
}

function hasRegularRsiDivergence(c: Candle[], rsiVals: Series, idx: number, buy: boolean): boolean {
  const currRsi = rsiVals[idx];
  if (currRsi === null || currRsi === undefined || idx < 6) return false;
  const from = Math.max(1, idx - 20);
  const to = idx - 5;
  if (to < from) return false;
  let extIdx = -1;
  let extPrice = buy ? Infinity : -Infinity;
  for (let k = from; k <= to; k++) {
    const b = c[k]!;
    if (buy ? b.l < extPrice : b.h > extPrice) {
      extPrice = buy ? b.l : b.h;
      extIdx = k;
    }
  }
  if (extIdx < 0) return false;
  const prevRsi = rsiVals[extIdx];
  if (prevRsi === null || prevRsi === undefined) return false;
  const curBar = c[idx]!;
  return buy ? curBar.l < extPrice && currRsi > prevRsi + 2 : curBar.h > extPrice && currRsi < prevRsi - 2;
}

const gradeOf = (score: number): PatternGrade => (score >= 85 ? "A+" : score >= 70 ? "A" : score >= 55 ? "B" : "C");

/**
 * Evaluasi konfirmasi multi-faktor (5 hard gate + 8 pilar berbobot, dinormalisasi ke 0–100).
 * Hanya membaca data sampai indeks candle konfirmasi `n = f.at + 1` (tanpa lookahead).
 */
export function evaluateConfirmation(
  c: Candle[],
  f: Found,
  ctx: ConfirmContext = {},
  precomputed?: PrecomputedIndicators,
): ConfirmationReport {
  const ind = precomputed ?? precomputeIndicators(c);
  const nIdx = f.at + 1;
  const p = c[f.at];
  const n = c[nIdx];
  if (!p || !n) {
    return { passed: false, grade: "C", score: 0, hardFail: "Candle konfirmasi belum tersedia", factors: [] };
  }

  const buy = f.side === "buy";
  const d = buy ? 1 : -1;
  const nRange = Math.max(0, n.h - n.l);
  const nBody = Math.abs(n.c - n.o);
  const oppWick = buy ? n.h - Math.max(n.o, n.c) : Math.min(n.o, n.c) - n.l;
  const atrVal = atrAt(c, ind, nIdx);
  const adxVal = ind.adx14[nIdx] ?? null;
  const rsiVal = ind.rsi14[nIdx] ?? null;
  const divergence = hasRegularRsiDivergence(c, ind.rsi14, f.at, buy);
  const spread = ctx.spread ?? 0;

  const isRecent = c.length - 1 - nIdx <= 24;
  const h1Trend = isRecent ? (ctx.market?.h1Trend ?? null) : null;
  const m15Trend = isRecent ? (ctx.market?.m15Trend ?? null) : null;
  const wantTrend = buy ? "bullish" : "bearish";
  const oppTrend = buy ? "bearish" : "bullish";
  const htfOpposes =
    (isRecent && f.trendContext === "counter_trend") ||
    h1Trend === oppTrend ||
    (m15Trend === oppTrend && h1Trend !== wantTrend);
  const htfAligned = (isRecent && f.trendContext === "trend_aligned") || h1Trend === wantTrend || (m15Trend === wantTrend && h1Trend !== oppTrend);

  const e20 = ind.ema20[nIdx] ?? null;
  const e50 = ind.ema50[nIdx] ?? null;
  const e20Prev = nIdx >= 3 ? (ind.ema20[nIdx - 3] ?? null) : null;
  const localTrendOpposes =
    e20 !== null && e50 !== null && e20Prev !== null
      ? buy
        ? n.c < e50 && e20 < e50 && e20 < e20Prev
        : n.c > e50 && e20 > e50 && e20 > e20Prev
      : false;
  const stronglyOpposing = htfOpposes || (h1Trend === null && m15Trend === null && localTrendOpposes);

  const nearNews = (windowSec: number) =>
    Boolean(n.t && n.t > 1e9 && ctx.events?.some((e) => Math.abs(e.time - n.t!) <= windowSec));

  // --- A. Hard Gates ---
  let hardFail: string | null = null;
  const structOk = stateOf(c, f) === "ok";
  const dirOk = buy ? n.c > n.o : n.c < n.o;
  const wickRatio = nRange > 0 ? oppWick / nRange : 0;
  const rsiExtremeRev = rsiVal !== null && (buy ? rsiVal <= 35 : rsiVal >= 65);

  if (!structOk) {
    hardFail = "Penutupan candle tidak menembus struktur pola";
  } else if (!dirOk) {
    hardFail = "Candle konfirmasi tidak searah sinyal";
  } else if (nRange > 0 && wickRatio > 0.5) {
    hardFail = "Sumbu penolakan lawan terlalu panjang";
  } else if (atrVal > 0 && nRange > 3 * atrVal) {
    hardFail = "Candle terlalu melebar (overextended)";
  } else if (nearNews(900)) {
    hardFail = "Dekat rilis berita penting";
  } else if (spread > 0 && atrVal > 0 && spread > 0.45 * atrVal) {
    hardFail = "Spread terlalu lebar dibanding ATR";
  } else if (stronglyOpposing && adxVal !== null && adxVal >= 32 && !(f.kind === "sweep" && (divergence || rsiExtremeRev))) {
    hardFail = "Melawan tren kuat (ADX tinggi)";
  }

  // --- B. 8 Weighted Pillars ---
  const factors: PatternFactor[] = [];
  let earned = 0;
  let availableMax = 0;
  const push = (id: string, label: string, maxPts: number, pts: number, status: PatternFactor["status"], detail: string) => {
    availableMax += maxPts;
    earned += pts;
    factors.push({ id, label, status, detail });
  };

  // 1. Kualitas Candle (15)
  const bodyRatio = nRange > 0 ? nBody / nRange : 0;
  if (!dirOk || (nRange > 0 && wickRatio > 0.5) || (atrVal > 0 && nRange > 3 * atrVal)) {
    push("candle", "Kualitas Candle", 15, 0, "fail", !dirOk ? "Close melawan arah pola" : wickRatio > 0.5 ? "Sumbu lawan > 50%" : "Candle overextended (>3× ATR)");
  } else if (bodyRatio >= 0.55 && wickRatio <= 0.25) {
    push("candle", "Kualitas Candle", 15, 15, "pass", "Body konfirmasi kuat, penolakan lawan minim");
  } else if (bodyRatio >= 0.35 && wickRatio <= 0.4) {
    push("candle", "Kualitas Candle", 15, 11, "pass", "Penutupan konfirmasi sehat");
  } else {
    push("candle", "Kualitas Candle", 15, 5, "warn", "Body konfirmasi tipis / ada sumbu lawan");
  }

  // 2. Tren & Struktur MTF (20) — aktif bila bar >= 20
  const levels = ctx.levels ?? [];
  const zones = ctx.zones ?? [];
  const far = buy ? p.l : p.h;
  const edge = buy ? Math.min(p.o, p.c) : Math.max(p.o, p.c);
  const keyLevelHit =
    f.kind === "sweep" ||
    levels.some((l) => isStrongLevel(l) && (l.price - far) * d >= -NEAR * atrVal && (edge - l.price) * d >= -0.1 * atrVal) ||
    zones.some((z) => z.from < f.at && z.top >= Math.min(far, edge) && z.bottom <= Math.max(far, edge));

  if (nIdx >= 20 && e20 !== null) {
    const emaAligned =
      e50 !== null
        ? buy
          ? n.c > e20 && e20 >= e50 - 0.1 * atrVal
          : n.c < e20 && e20 <= e50 + 0.1 * atrVal
        : buy
          ? n.c > e20
          : n.c < e20;
    const prevClose = p.c;
    const breakoutCross =
      e50 !== null
        ? buy
          ? n.c > e20 && n.c > e50 && prevClose <= Math.max(e20, e50)
          : n.c < e20 && n.c < e50 && prevClose >= Math.min(e20, e50)
        : false;
    if (!htfOpposes && emaAligned) {
      push("trend", "Tren & MTF", 20, 20, "pass", htfAligned ? "Searah tren HTF & EMA 20/50" : "Searah EMA 20/50 lokal");
    } else if ((!htfAligned && !htfOpposes) || breakoutCross) {
      push("trend", "Tren & MTF", 20, 15, "pass", "Breakout / transisi searah EMA");
    } else if (keyLevelHit) {
      push("trend", "Tren & MTF", 20, 8, "warn", "Counter-trend di area likuiditas");
    } else {
      push("trend", "Tren & MTF", 20, 0, "fail", "Melawan arah tren utama");
    }
  }

  // 3. Regime & Volatilitas (12) — aktif bila ADX & ATR tersedia
  if (adxVal !== null && atrVal > 0) {
    const recentAtrs: number[] = [];
    for (let k = Math.max(0, nIdx - 19); k <= nIdx; k++) {
      const av = ind.atr14[k];
      if (av !== null && av !== undefined && av > 0) recentAtrs.push(av);
    }
    const medAtr = median(recentAtrs) || atrVal;
    const atrRatio = atrVal / medAtr;
    const activeOk = atrRatio >= 0.75 && ((!stronglyOpposing && adxVal >= 16) || adxVal < 26);
    const deadOrHostile = atrRatio < 0.55 || (stronglyOpposing && adxVal >= 32);
    if (deadOrHostile) {
      push("regime", "Regime & ADX", 12, 0, "fail", atrRatio < 0.55 ? "Volatilitas mati (sideways sempit)" : `ADX ${adxVal.toFixed(0)} melawan arah`);
    } else if (activeOk) {
      push("regime", "Regime & ADX", 12, 12, "pass", `ADX ${adxVal.toFixed(0)} & volatilitas kondusif`);
    } else {
      push("regime", "Regime & ADX", 12, 6, "warn", `Volatilitas/ADX kurang ideal (${adxVal.toFixed(0)})`);
    }
  }

  // 4. Partisipasi Volume / RVOL (13) — aktif hanya bila ada data volume
  const rvPat = ind.rvol20[f.at];
  const rvConf = ind.rvol20[nIdx];
  if (rvPat !== null || rvConf !== null) {
    const rv = Math.max(rvPat ?? 0, rvConf ?? 0);
    if (rv >= 1.25) {
      push("volume", "Volume (RVOL)", 13, 13, "pass", `Volume tinggi (${rv.toFixed(1)}× rata-rata)`);
    } else if (rv >= 0.9) {
      push("volume", "Volume (RVOL)", 13, 9, "pass", `Volume normal (${rv.toFixed(1)}× rata-rata)`);
    } else if (rv >= 0.7) {
      push("volume", "Volume (RVOL)", 13, 4, "warn", `Volume di bawah rata-rata (${rv.toFixed(1)}×)`);
    } else {
      push("volume", "Volume (RVOL)", 13, 0, "fail", `Volume terlalu tipis (${rv.toFixed(1)}×)`);
    }
  }

  // 5. Momentum: RSI, Divergence & MACD (15)
  const histNow = ind.macd12.hist[nIdx] ?? null;
  const histPrev = nIdx > 0 ? (ind.macd12.hist[nIdx - 1] ?? null) : null;
  if (rsiVal !== null && histNow !== null && histPrev !== null) {
    const overextended = buy ? rsiVal > 72 : rsiVal < 28;
    const macdRising = buy ? histNow > histPrev : histNow < histPrev;
    const macdOk = macdRising || (buy ? histNow > 0 : histNow < 0);
    if (!overextended && divergence && macdOk) {
      push("momentum", "Momentum", 15, 15, "pass", "RSI divergence + MACD searah");
    } else if (!overextended && macdOk && macdRising) {
      push("momentum", "Momentum", 15, 12, "pass", `RSI sehat (${Math.round(rsiVal)}) & MACD searah`);
    } else if (!overextended && (macdOk || divergence)) {
      push("momentum", "Momentum", 15, 7, "warn", `Momentum campuran (RSI ${Math.round(rsiVal)})`);
    } else {
      push(
        "momentum",
        "Momentum",
        15,
        0,
        "fail",
        overextended ? `RSI jenuh (${Math.round(rsiVal)}), rawan telat entry` : "Momentum MACD berlawanan",
      );
    }
  }

  // 6. Lokasi Nilai & Likuiditas (12)
  const swingFrom = Math.max(0, f.at - SWING);
  const swingBefore = c.slice(swingFrom, Math.max(swingFrom, f.at - 1));
  const swingHit =
    swingBefore.length > 0 &&
    (buy
      ? far - Math.min(...swingBefore.map((b) => b.l)) <= NEAR * atrVal
      : Math.max(...swingBefore.map((b) => b.h)) - far <= NEAR * atrVal);
  const bbLow = ind.bb.lower[f.at];
  const bbHigh = ind.bb.upper[f.at];
  const vwapAt = ind.vwapLine?.[nIdx] ?? null;
  const vp = ctx.volumeProfile;
  const valueExtreme =
    (buy
      ? (bbLow !== null && bbLow !== undefined && p.l <= bbLow + 0.1 * atrVal) ||
        (vp ? p.l <= vp.val + 0.3 * atrVal : false) ||
        (vwapAt !== null && n.c >= vwapAt)
      : (bbHigh !== null && bbHigh !== undefined && p.h >= bbHigh - 0.1 * atrVal) ||
        (vp ? p.h >= vp.vah - 0.3 * atrVal : false) ||
        (vwapAt !== null && n.c <= vwapAt));
  if (keyLevelHit && (valueExtreme || f.kind === "sweep")) {
    push("location", "Lokasi & Likuiditas", 12, 12, "pass", "Rejeksi di zona likuiditas / nilai ekstrem");
  } else if (keyLevelHit || swingHit) {
    push("location", "Lokasi & Likuiditas", 12, 9, "pass", keyLevelHit ? "Tepat di level penting / FVG" : "Rejeksi di ujung ayunan");
  } else {
    push("location", "Lokasi & Likuiditas", 12, 3, "warn", "Posisi di tengah range");
  }

  // 7. Ruang Target & Halangan (8)
  const entry = n.c + (buy ? spread : 0);
  const tip = buy ? Math.min(p.l, n.l) : Math.max(p.h, n.h);
  const rawRisk = Math.abs(entry - (tip - d * 0.35 * atrVal));
  const risk = Math.max(rawRisk, 0.8 * atrVal, 0.000001);
  const obstacles = [
    ...levels.filter(isStrongLevel).map((l) => ({ label: l.label, price: l.price })),
    ...(ctx.walls ?? []).filter((w) => w.side !== f.side).map((w) => ({ label: "Whale Wall", price: w.price })),
  ]
    .map((o) => ({ label: o.label, gap: (o.price - entry) * d }))
    .filter((o) => o.gap > 0.1 * atrVal)
    .sort((a, b) => a.gap - b.gap);
  const nearest = obstacles[0];
  if (nearest && nearest.gap < 0.35 * risk) {
    push("room", "Ruang Target", 8, 0, "fail", `Terhalang langsung oleh ${nearest.label}`);
  } else if (nearest && nearest.gap < 0.8 * risk && nearest.gap > 0.25 * atrVal) {
    push("room", "Ruang Target", 8, 3, "warn", `Ada ${nearest.label} sebelum BE`);
  } else {
    push("room", "Ruang Target", 8, 8, "pass", "Ruang ke target bersih");
  }

  // 8. Sesi & Eksekusi (5) — aktif hanya bila timestamp Unix riil tersedia
  if (n.t !== undefined && n.t > 1e9) {
    const h = new Date(n.t * 1000).getUTCHours();
    const wideSpread = spread > 0 && atrVal > 0 && spread > 0.25 * atrVal;
    const newsSoon = nearNews(2700);
    if (ctx.isCrypto) {
      if (newsSoon || wideSpread) {
        push("session", "Sesi & Spread", 5, 3, "warn", newsSoon ? "Berita penting dalam 45 menit" : "Spread agak lebar");
      } else {
        push("session", "Sesi & Spread", 5, 5, "pass", "Pasar kripto 24/7 & spread normal");
      }
    } else if (h >= 21) {
      push("session", "Sesi & Spread", 5, 0, "fail", "Jam rollover / likuiditas tipis");
    } else if (h < 7 || newsSoon || wideSpread) {
      push(
        "session",
        "Sesi & Spread",
        5,
        3,
        "warn",
        newsSoon ? "Berita penting dalam 45 menit" : wideSpread ? "Spread agak lebar" : "Sesi Asia (likuiditas sedang)",
      );
    } else {
      push("session", "Sesi & Spread", 5, 5, "pass", h >= 12 && h < 16 ? "Overlap London–NY aktif" : "Sesi likuid aktif");
    }
  }

  const score = availableMax > 0 ? Math.round((earned / availableMax) * 100) : 0;
  const grade = gradeOf(score);
  const passed = !hardFail && score >= STRICT_MIN_SCORE;
  return { passed, grade, score, hardFail, factors };
}

const NAME: Record<PatternKind, string> = { sweep: "Sweep", engulfing: "Engulfing", tweezer: "Tweezer", hammer: "Hammer" };
export function patternsOf(c: Candle[], found: Found[], ctx?: ConfirmContext): ChartPattern[] {
  const best = new Map<number, Found>();
  for (const f of found) {
    const old = best.get(f.at);
    if (!old || ORDER.indexOf(f.kind) < ORDER.indexOf(old.kind)) best.set(f.at, f);
  }
  const pre = best.size ? precomputeIndicators(c) : undefined;
  return [...best.values()].map((f) => {
    const text = `${f.kind === "hammer" && f.side === "sell" ? "Star" : NAME[f.kind]} ${f.side === "buy" ? "Buy" : "Sell"}`;
    const base = { at: f.at, side: f.side, label: NAME[f.kind], text };
    if (!c[f.at + 1] || f.at + 1 >= c.length - 1) return { ...base, state: "wait" as const };
    const report = evaluateConfirmation(c, f, ctx, pre);
    return {
      ...base,
      state: report.passed ? ("ok" as const) : ("fail" as const),
      grade: report.grade,
      score: report.score,
      factors: report.factors,
      hardFail: report.hardFail,
    };
  });
}
