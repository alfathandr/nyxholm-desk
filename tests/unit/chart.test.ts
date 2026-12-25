import { describe, expect, it } from "vitest";
import { groupLevels, orderLevels, shortList, stack, volumeByPrice } from "@/components/ui/chart-math";
import type { ChartLevel } from "@/components/ui";

describe("chart", () => {
  it("menamai SL menurut keadaannya", () => {
    const o = {
      id: "a",
      bot: "manual",
      side: "buy",
      entry: 10,
      at: 0,
      lot: "0,01",
      pnl: "$0",
      tone: "flat",
      sl: 10,
      tp: 12,
    } as const;
    expect(orderLevels({ ...o, slKind: "sl_be" }).map((l) => l.head)).toEqual(["TP", "SL (BE)"]);
    expect(orderLevels({ ...o, plan: [{ kind: "be", price: 11, done: true }] }).at(-1)).toMatchObject({ head: "BE", done: true });
  });
  it("menggabungkan level yang berdekatan dan melepas yang di luar layar", () => {
    const L = (kind: ChartLevel["kind"], label: string, price: number): ChartLevel => ({ kind, label, price });
    const g = groupLevels(
      [L("pivot", "R2", 52), L("vah", "VAH", 50), L("poc", "POC", 80), L("liquidity", "PDH", -20)],
      (p) => p,
      0,
      100,
      20,
    );
    expect(g.map((x) => x.text)).toEqual(["VAH, R2", "POC"]);
  });
  it("beberapa EQH punya kunci sendiri, dan nama yang sama ditulis sekali", () => {
    const eqh = (price: number): ChartLevel => ({ kind: "liquidity", label: "EQH", price });
    const g = groupLevels([eqh(10), eqh(12), eqh(40), eqh(70), eqh(70), eqh(170)], (p) => p, 0, 100, 20);
    expect(g.map((x) => x.text)).toEqual(["EQH", "EQH", "EQH"]);
    expect(new Set(g.map((x) => x.key)).size).toBe(3);
  });
  it("menyingkat daftar yang tidak muat", () => expect(shortList(["Asia High", "PDH", "R1"], 14)).toBe("Asia High +2"));
  it("label tidak bertumpuk dan tetap di dalam batas", () => {
    const r = stack(
      [
        { y: 50, h: 18 },
        { y: 52, h: 18 },
        { y: 99, h: 18 },
      ],
      9,
      91,
      21,
    );
    expect(r[1]!.ty - r[0]!.ty).toBeGreaterThanOrEqual(19);
    expect(r[2]!.ty).toBeLessThanOrEqual(91);
  });
  it("VPVR kosong bila backend tidak mengirim volume", () => {
    const c = { o: 1, h: 2, l: 0, c: 1.5 };
    expect(volumeByPrice([c])).toEqual([]);
    const rows = volumeByPrice([{ ...c, v: 10 }]);
    expect(rows.reduce((s, r) => s + r.up + r.dn, 0)).toBeCloseTo(10);
  });
});
