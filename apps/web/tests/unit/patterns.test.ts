import { describe, expect, it } from "vitest";
import type { Candle, ChartLevel } from "@/components/ui/types";
import {
  evaluateConfirmation,
  patternsOf,
  shapesOf,
  stateOf,
  STRICT_MIN_SCORE,
  type ConfirmContext,
  type Found,
} from "@/lib/desk/patterns";

const flat = (n: number): Candle[] =>
  Array.from({ length: n }, (_, i) => ({ t: i * 300, o: 100, c: i % 2 ? 100.5 : 99.5, h: 102, l: 98 }));
const bar = (o: number, h: number, l: number, c: number, extra: Partial<Candle> = {}): Candle => ({ o, h, l, c, ...extra });
const none = { levels: [], zones: [] };
const live = bar(100, 101, 99, 100);

describe("Hammer dan Engulfing", () => {
  const hammer = bar(99, 99.6, 95, 99.5);
  it("hanya di dekat level penting atau ujung ayunan", () => {
    expect(shapesOf([...flat(30), hammer, live], none)).toEqual([{ at: 30, side: "buy", kind: "hammer" }]);
    const mid = bar(105, 105.6, 101, 105.5);
    expect(shapesOf([...flat(30), mid, live], none)).toEqual([]);
    expect(shapesOf([...flat(30), mid, live], { levels: [101.5], zones: [] })).toHaveLength(1);
    expect(shapesOf([...flat(30), mid, live], { levels: [], zones: [{ from: 3, top: 103, bottom: 102 }] })).toHaveLength(1);
    /* FVG yang terbentuk setelah candle itu belum ada saat itu. */
    expect(shapesOf([...flat(30), mid, live], { levels: [], zones: [{ from: 31, top: 103, bottom: 102 }] })).toEqual([]);
  });
  it("candle yang masih berjalan dan candle yang terlalu kecil tidak dihitung", () => {
    expect(shapesOf([...flat(30), hammer], none)).toEqual([]);
    expect(shapesOf([...flat(30), bar(97.9, 98.02, 97.6, 98), live], none)).toEqual([]);
  });
  it("Shooting Star dan Engulfing", () => {
    expect(shapesOf([...flat(30), bar(101, 105, 100.4, 100.5), live], none)).toEqual([{ at: 30, side: "sell", kind: "hammer" }]);
    expect(shapesOf([...flat(30), bar(99, 99.5, 96, 96.5), bar(96.4, 100, 96, 99.5), live], none)).toEqual([
      { at: 31, side: "buy", kind: "engulfing" },
    ]);
  });
});

describe("konfirmasi", () => {
  const p = bar(100, 101, 97, 100.5);
  const f = (kind: Found["kind"], side: Found["side"] = "buy"): Found => ({ at: 0, side, kind });
  it("menunggu sampai candle berikutnya tutup", () => {
    expect(stateOf([p], f("sweep"))).toBe("wait");
    expect(stateOf([p, bar(100, 105, 100, 105)], f("sweep"))).toBe("wait");
  });
  it("Sweep: tutup melewati badan tanpa melewati ujung sweep", () => {
    expect(stateOf([p, bar(100.5, 101, 99, 100.8), live], f("sweep"))).toBe("ok");
    expect(stateOf([p, bar(100.5, 101, 96, 100.8), live], f("sweep"))).toBe("fail");
    expect(stateOf([p, bar(100.5, 101, 99, 99.5), live], f("sweep", "sell"))).toBe("ok");
    expect(stateOf([p, bar(100.5, 101.5, 99, 99.5), live], f("sweep", "sell"))).toBe("fail");
  });
  it("pola lain harus tutup melewati ujung candle polanya", () => {
    expect(stateOf([p, bar(100.5, 101, 99, 100.8), live], f("hammer"))).toBe("fail");
    expect(stateOf([p, bar(100.5, 102, 99, 101.5), live], f("hammer"))).toBe("ok");
    expect(stateOf([p, bar(100, 100, 96, 96.5), live], f("tweezer", "sell"))).toBe("ok");
  });
  it("satu candle hanya satu pola, yang terkuat", () => {
    const list = patternsOf([p, bar(100.5, 102, 99, 101.5), live], [f("hammer"), f("tweezer"), f("sweep")]);
    expect(list).toHaveLength(1);
    expect(list[0]).toMatchObject({ at: 0, side: "buy", label: "Sweep", state: "ok", text: "Sweep Buy" });
    expect(list[0]!.score).toBeGreaterThanOrEqual(STRICT_MIN_SCORE);
    expect(list[0]!.grade === "A" || list[0]!.grade === "A+").toBe(true);
    expect(patternsOf([p, bar(100, 100, 96, 96.5), live], [f("hammer", "sell")])[0]!.text).toBe("Star Sell");
  });
});

describe("konfirmasi multi-faktor ketat", () => {
  /* 13:00 UTC (London–NY overlap). */
  const overlapStart = Date.UTC(2026, 5, 10, 8, 0, 0) / 1000;
  const rolloverStart = Date.UTC(2026, 5, 10, 17, 0, 0) / 1000;

  function seriesFlat(n: number, startTs = overlapStart, vol = 100): Candle[] {
    return Array.from({ length: n }, (_, i) => ({
      t: startTs + i * 300,
      o: 100,
      h: 101,
      l: 99,
      c: 100,
      v: vol,
    }));
  }

  function strongBuySetup(startTs = overlapStart, vol = 100): { candles: Candle[]; found: Found } {
    const base = seriesFlat(60, startTs, vol);
    const pat = bar(100, 100.4, 97, 100.3, { t: startTs + 60 * 300, v: vol * 1.6 });
    const conf = bar(100.3, 102, 100.2, 102, { t: startTs + 61 * 300, v: vol * 1.8 });
    const next = bar(102, 102.2, 101.9, 102, { t: startTs + 62 * 300, v: vol });
    return { candles: [...base, pat, conf, next], found: { at: 60, side: "buy", kind: "sweep", trendContext: "trend_aligned" } };
  }

  it("setup penuh konfluensi lolos sebagai A+", () => {
    const { candles, found } = strongBuySetup();
    const ctx: ConfirmContext = {
      levels: [{ kind: "liquidity", label: "EQL", price: 97.5 }],
      market: {
        h1Trend: "bullish",
        m15Trend: "bullish",
        ownTrend: "bullish",
        adx: 22,
        rvol: 1.6,
        volumeState: "high",
        session: "LONDON_NY_OVERLAP",
        regime: "ranging",
      },
      spread: 0.1,
    };
    const r = evaluateConfirmation(candles, found, ctx);
    expect(r.hardFail).toBeNull();
    expect(r.passed).toBe(true);
    expect(r.score).toBeGreaterThanOrEqual(85);
    expect(r.grade).toBe("A+");
  });

  it("setup baik ala e2e notif.spec.ts tetap lolos Grade A walau di jam rollover", () => {
    const base = seriesFlat(60, rolloverStart, 10);
    const pat = bar(100, 100.4, 97, 100.3, { t: rolloverStart + 60 * 300, v: 10 });
    const conf = bar(100.3, 102, 100.2, 102, { t: rolloverStart + 61 * 300, v: 10 });
    const next = bar(102, 102.1, 100, 100, { t: rolloverStart + 62 * 300, v: 10 });
    const r = evaluateConfirmation([...base, pat, conf, next], { at: 60, side: "buy", kind: "hammer" }, {});
    expect(r.hardFail).toBeNull();
    expect(r.passed).toBe(true);
    expect(r.score).toBeGreaterThanOrEqual(STRICT_MIN_SCORE);
  });

  it("menolak hard gate: wick penolakan lawan > 50%, reverse/doji, overextended, berita, dan spread lebar", () => {
    const base = seriesFlat(60);
    const pat = bar(100, 100.4, 97, 100.3, { t: overlapStart + 60 * 300, v: 150 });
    const tail = bar(102, 102.2, 101.9, 102, { t: overlapStart + 62 * 300, v: 100 });
    const f: Found = { at: 60, side: "buy", kind: "hammer" };

    // Wick atas > 50%
    const badWick = bar(100.3, 105, 100.2, 101, { t: overlapStart + 61 * 300, v: 150 });
    expect(evaluateConfirmation([...base, pat, badWick, tail], f).passed).toBe(false);
    expect(evaluateConfirmation([...base, pat, badWick, tail], f).hardFail).toContain("Sumbu penolakan");

    // Reverse / doji
    const doji = bar(101, 102, 100, 101, { t: overlapStart + 61 * 300, v: 150 });
    expect(evaluateConfirmation([...base, pat, doji, tail], f).passed).toBe(false);
    expect(evaluateConfirmation([...base, pat, doji, tail], f).hardFail).toContain("tidak searah");

    // Overextended > 3x ATR
    const huge = bar(100.3, 110, 100.2, 109.8, { t: overlapStart + 61 * 300, v: 150 });
    expect(evaluateConfirmation([...base, pat, huge, tail], f).passed).toBe(false);
    expect(evaluateConfirmation([...base, pat, huge, tail], f).hardFail).toContain("overextended");

    // Berita high-impact ±15 menit
    const good = strongBuySetup();
    const newsR = evaluateConfirmation(good.candles, good.found, {
      events: [{ source: "Fed", name: "FOMC", time: good.candles[61]!.t! + 300 }],
    });
    expect(newsR.passed).toBe(false);
    expect(newsR.hardFail).toContain("berita");

    // Spread lebar > 0.45x ATR
    const spreadR = evaluateConfirmation(good.candles, good.found, { spread: 1.5 });
    expect(spreadR.passed).toBe(false);
    expect(spreadR.hardFail).toContain("Spread");
  });

  it("menolak hard gate counter-trend saat ADX tinggi (>= 32)", () => {
    const base: Candle[] = Array.from({ length: 60 }, (_, i) => ({
      t: overlapStart + i * 300,
      o: 200 - i * 1.5,
      h: 201 - i * 1.5,
      l: 199 - i * 1.5,
      c: 199.5 - i * 1.5,
      v: 100,
    }));
    const lastC = base[59]!.c;
    const pat = bar(lastC, lastC + 0.3, lastC - 3, lastC + 0.2, { t: overlapStart + 60 * 300, v: 120 });
    const conf = bar(lastC + 0.2, lastC + 2, lastC + 0.1, lastC + 1.9, { t: overlapStart + 61 * 300, v: 120 });
    const next = bar(lastC + 1.9, lastC + 2, lastC + 1.8, lastC + 1.9, { t: overlapStart + 62 * 300, v: 100 });
    const r = evaluateConfirmation([...base, pat, conf, next], { at: 60, side: "buy", kind: "hammer" });
    expect(r.passed).toBe(false);
    expect(r.hardFail).toContain("ADX");
  });

  it("menolak sinyal lemah (volume tipis + RSI jenuh + halangan dekat) di bawah ambang ketat 70", () => {
    const base: Candle[] = Array.from({ length: 60 }, (_, i) => ({
      t: rolloverStart + i * 300,
      o: 100 + i * 0.4,
      h: 101 + i * 0.4,
      l: 99 + i * 0.4,
      c: 100.3 + i * 0.4,
      v: 200,
    }));
    const lastC = base[59]!.c;
    const pat = bar(lastC, lastC + 0.5, lastC - 2.5, lastC + 0.2, { t: rolloverStart + 60 * 300, v: 40 });
    const conf = bar(lastC + 0.2, lastC + 1.5, lastC + 0.1, lastC + 0.85, { t: rolloverStart + 61 * 300, v: 40 });
    const next = bar(lastC + 0.85, lastC + 1, lastC + 0.7, lastC + 0.9, { t: rolloverStart + 62 * 300, v: 40 });
    const levels: ChartLevel[] = [{ kind: "liquidity", label: "PDH", price: lastC + 1.2 }];
    const r = evaluateConfirmation([...base, pat, conf, next], { at: 60, side: "buy", kind: "hammer" }, {
      levels,
      market: {
        h1Trend: "bearish",
        m15Trend: "bearish",
        ownTrend: "bullish",
        adx: 20,
        session: "OFF_HOURS",
        regime: "ranging",
      },
    });
    expect(r.passed).toBe(false);
    expect(r.score).toBeLessThan(STRICT_MIN_SCORE);
  });

  it("tetap bekerja mulus tanpa data volume (graceful degradation)", () => {
    const base = seriesFlat(60, overlapStart, 0);
    const pat = bar(100, 100.4, 97, 100.3, { t: overlapStart + 60 * 300 });
    const conf = bar(100.3, 102, 100.2, 102, { t: overlapStart + 61 * 300 });
    const next = bar(102, 102.2, 101.9, 102, { t: overlapStart + 62 * 300 });
    const r = evaluateConfirmation([...base, pat, conf, next], { at: 60, side: "buy", kind: "hammer" });
    expect(r.factors.some((x) => x.id === "volume")).toBe(false);
    expect(r.passed).toBe(true);
  });

  it("memberi skor penuh momentum saat ada regular bullish RSI divergence", () => {
    const base = seriesFlat(60, overlapStart, 100);
    // Buat penurunan awal yang dalam di bar 45..49 agar RSI jatuh rendah, lalu rebound, lalu lower-low di bar 60 dengan RSI lebih tinggi
    for (let i = 44; i <= 49; i++) {
      base[i] = bar(100 - (i - 44) * 1.2, 100.5 - (i - 44) * 1.2, 98.5 - (i - 44) * 1.2, 99 - (i - 44) * 1.2, {
        t: overlapStart + i * 300,
        v: 100,
      });
    }
    base[49] = bar(94, 94.5, 92.2, 93.2, { t: overlapStart + 49 * 300, v: 100 });
    for (let i = 50; i <= 59; i++) {
      const c = 94.5 + (i - 50) * 0.4;
      base[i] = bar(c - 0.2, c + 0.6, c - 0.6, c, { t: overlapStart + i * 300, v: 100 });
    }
    const pat = bar(98, 98.4, 91.5, 98.2, { t: overlapStart + 60 * 300, v: 150 });
    const conf = bar(98.2, 100, 98.1, 99.9, { t: overlapStart + 61 * 300, v: 160 });
    const next = bar(99.9, 100.2, 99.7, 100, { t: overlapStart + 62 * 300, v: 100 });
    const r = evaluateConfirmation([...base, pat, conf, next], { at: 60, side: "buy", kind: "sweep" });
    const mom = r.factors.find((x) => x.id === "momentum");
    expect(mom?.status).toBe("pass");
    expect(mom?.detail).toContain("divergence");
  });
});
