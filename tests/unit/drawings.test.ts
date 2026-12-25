import { describe, expect, it } from "vitest";
import { screenOf } from "@/lib/desk/layout";
import { priceTicks, timeTicks } from "@/components/ui/chart-math";
import { indexOfTime, planOf, pull, shift, snap, timeOfIndex, type Drawing } from "@/lib/desk/drawings";

const at = (t: number) => ({ t, o: 10, h: 12, l: 9, c: 11 });
/* Ada celah akhir pekan antara candle ketiga dan keempat. */
const candles = [at(0), at(300), at(600), at(6000), at(6300)];

describe("letak gambar", () => {
  it("waktu dan indeks saling membalik, di dalam dan di luar data", () => {
    for (const i of [-3, 0, 2, 3, 4, 7]) expect(indexOfTime(candles, timeOfIndex(candles, i, 300), 300)).toBeCloseTo(i);
  });
  it("candle M5 di tengah candle H1 tetap di dalam candle itu", () => {
    const h1 = [at(0), at(3600), at(7200)];
    expect(indexOfTime(h1, 5400, 3600)).toBeCloseTo(1.5);
  });
  it("waktu di celah pasar tidak melompati candle berikutnya", () => {
    const i = indexOfTime(candles, 5900, 300);
    expect(i).toBeGreaterThan(2);
    expect(i).toBeLessThan(3);
  });
  it("tanpa candle tidak menghasilkan NaN", () => {
    expect([indexOfTime([], 5, 300), timeOfIndex([], 5, 300)]).toEqual([0, 0]);
  });
  it("magnet hanya menempel bila cukup dekat", () => {
    expect(snap(candles[0], 11.8, 0.5)).toBe(12);
    expect(snap(candles[0], 14, 0.5)).toBe(14);
    expect(snap(undefined, 14, 5)).toBe(14);
  });
});

it("layout mengikuti lebar, dan ponsel miring tetap memakai layout mobile", () => {
  const l = (w: number, h: number) => screenOf(w, h).layout;
  expect([l(390, 844), l(767, 1000), l(768, 1024), l(1194, 834), l(1200, 800), l(844, 390)]).toEqual([
    "mobile",
    "mobile",
    "tablet",
    "tablet",
    "desktop",
    "mobile",
  ]);
});

describe("order block sebagai rencana entry", () => {
  const [a, b] = [
    { t: 100, p: 50 },
    { t: 200, p: 40 },
  ];
  it("tarikan ke arah rugi menetapkan SL, ke arah untung menetapkan TP", () => {
    expect(planOf("ob-bull", a, b, 1)).toMatchObject({ sl: 40, tp: 70, a: { p: 50 } });
    expect(planOf("ob-bear", a, b, 1)).toMatchObject({ sl: 55, tp: 40 });
    expect(planOf("ob-bear", a, { t: 200, p: 50 }, 3)).toMatchObject({ sl: 53, tp: 44 });
  });
  it("SL dan TP tidak bisa ditarik melewati entry, dan entry tetap di antaranya", () => {
    const d: Drawing = { id: "x", ...planOf("ob-bull", a, b, 1) };
    expect(pull(d, "sl", { t: 0, p: 60 }, 0.5).sl).toBe(49.5);
    expect(pull(d, "tp", { t: 0, p: 10 }, 0.5).tp).toBe(50.5);
    expect(pull(d, "a", { t: 150, p: 90 }, 0.5)).toMatchObject({ a: { t: 150, p: 69.5 }, sl: 40, tp: 70 });
    expect(pull(d, "right", { t: 50, p: 0 }, 0.5).b.t).toBe(100);
    expect(shift(d, (t) => t + 10, 5)).toMatchObject({ a: { t: 110, p: 55 }, sl: 45, tp: 75 });
  });
});

describe("skala chart", () => {
  it("harga bulat dan jam bulat", () => {
    expect(priceTicks(4461.3, 4482.9, 5)).toEqual([4465, 4470, 4475, 4480]);
    /* 25 Desember 2026 00:00 WIB = 24 Desember 17:00 UTC. */
    const t0 = Date.parse("2026-12-24T16:00:00Z") / 1000;
    const m5 = Array.from({ length: 36 }, (_, i) => ({ t: t0 + i * 300, o: 1, h: 1, l: 1, c: 1 }));
    expect(timeTicks(m5, 7, 0, 36).map((q) => [q.text, q.day])).toEqual([
      ["25 Des", true],
      ["01:00", false],
    ]);
  });
});
