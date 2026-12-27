import { describe, expect, it } from "vitest";
import type { PriceAlarm } from "@/lib/api/types/trading";
import { highMargin, lotFor, rung, waiting } from "@/lib/desk/alarms";

describe("lot dari risiko", () => {
  const spec = { min: "0.01", max: "200", step: "0.01" };
  it("dibulatkan ke bawah, jadi risikonya tidak pernah melebihi pilihan", () => {
    /* XAUUSD jarak 8,00: satu lot berisiko 800 USD. */
    expect(lotFor(50, 800, spec)?.lot).toBe(0.06);
    expect(lotFor(8, 800, spec)?.lot).toBe(0.01);
    expect(lotFor(0.3, 1, spec)?.lot).toBe(0.3);
    for (const risk of [5, 7.77, 100, 3333]) expect(lotFor(risk, 123.4, spec)!.lot * 123.4).toBeLessThanOrEqual(risk);
  });
  it("lot minimum yang sudah terlalu berisiko tidak dipakai diam-diam", () => {
    expect(lotFor(5, 800, spec)).toEqual({ lot: 0, least: 8 });
  });
  it("mengikuti kelipatan dan batas instrumen", () => {
    expect(lotFor(100, 10, { min: 0.1, max: 5, step: 0.1 })?.lot).toBe(5);
    expect(lotFor(1.99, 10, { min: 0.1, max: 5, step: 0.1 })?.lot).toBe(0.1);
  });
  it("tanpa jarak yang benar tidak ada lot", () => {
    for (const per of [null, 0, -5]) expect(lotFor(5, per, spec)).toBeNull();
  });
});

describe("margin tinggi", () => {
  const now = Date.parse("2026-01-07T06:00:00Z");
  const p = (startsAt: string, endsAt: string, leverage: number | null = 200) => ({ startsAt, endsAt, leverage });
  const of = (...higherMarginPeriods: ReturnType<typeof p>[]) => highMargin({ higherMarginNow: null, higherMarginPeriods }, now);
  it("yang sedang berjalan menyebut akhirnya dalam WIB dan leverage-nya", () => {
    expect(of(p("2026-01-07T05:00:00Z", "2026-01-07T08:30:00Z"))).toEqual({ now: true, text: "Margin tinggi sampai Rab 15.30 WIB, leverage 1:200" });
  });
  it("yang mulai dalam 24 jam disebut lebih dulu, yang lebih jauh tidak", () => {
    expect(of(p("2026-01-07T12:15:00Z", "2026-01-07T13:35:00Z", null))).toEqual({
      now: false,
      text: "Margin tinggi Rab 19.15 WIB sampai Rab 20.35 WIB",
    });
    expect(of(p("2026-01-09T12:15:00Z", "2026-01-09T13:35:00Z"))).toBeNull();
    expect(of(p("2026-01-07T01:00:00Z", "2026-01-07T05:00:00Z"))).toBeNull();
  });
  it("tanpa jadwal, hanya kabar dari Exness yang ditulis", () => {
    expect(highMargin({ higherMarginNow: true, higherMarginPeriods: [] }, now)?.text).toBe("Margin sedang dinaikkan Exness");
    expect(highMargin(undefined, now)).toBeNull();
  });
});

it("alarm yang sudah berbunyi dipisah, terbaru dulu", () => {
  const a = (id: string, triggeredAt: string | null): PriceAlarm => ({ id, instrument: "XAUUSD", price: "1", direction: "above", createdAt: "", triggeredAt, triggeredPrice: null });
  const list = [a("a", "2026-01-01T00:00:00Z"), a("b", null), a("c", "2026-01-02T00:00:00Z")];
  expect(waiting(list).map((x) => x.id)).toEqual(["b"]);
  expect(rung(list).map((x) => x.id)).toEqual(["c", "a"]);
  expect(waiting(undefined)).toEqual([]);
});
