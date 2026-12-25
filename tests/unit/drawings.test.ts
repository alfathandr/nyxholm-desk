import { describe, expect, it } from "vitest";
import { screenOf } from "@/lib/desk/layout";
import { indexOfTime, snap, timeOfIndex } from "@/lib/desk/drawings";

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
