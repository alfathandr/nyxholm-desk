import { describe, expect, it } from "vitest";
import type { Candle } from "@/components/ui/types";
import { patternsOf, shapesOf, stateOf, type Found } from "@/lib/desk/patterns";

const flat = (n: number): Candle[] =>
  Array.from({ length: n }, (_, i) => ({ t: i * 300, o: 100, c: i % 2 ? 100.5 : 99.5, h: 102, l: 98 }));
const bar = (o: number, h: number, l: number, c: number): Candle => ({ o, h, l, c });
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
    expect(list).toEqual([{ at: 0, side: "buy", label: "Sweep", state: "ok", text: "Sweep Buy" }]);
    expect(patternsOf([p, bar(100, 100, 96, 96.5), live], [f("hammer", "sell")])[0]!.text).toBe("Star Sell");
  });
});
