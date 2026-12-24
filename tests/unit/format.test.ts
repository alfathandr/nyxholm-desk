import { describe, expect, it } from "vitest";
import { clock, duration, lot, money, percent, price, rMultiple, tone, tradingDayStart } from "@/lib/format";

describe("format", () => {
  it("menulis angka dengan cara Indonesia", () => {
    expect(price("4482.15", 2)).toBe("4.482,15");
    expect(price(1.08425, 5)).toBe("1,08425");
    expect(lot("0.02")).toBe("0,02");
    expect(money("184.2", "USD", true)).toBe("+$184,20");
    expect(money("-12.8", "USD")).toBe("-$12,80");
    expect(money("1250", "USC", true)).toBe("+1.250,00 USC");
    expect(percent("-1.12")).toBe("-1,12%");
    expect(rMultiple(0.8)).toBe("+0,80R");
  });
  it("menulis - untuk nilai yang tidak dikirim backend", () => {
    for (const v of [null, undefined, "", "abc"])
      expect([price(v, 2), money(v, "USD"), percent(v), rMultiple(v), lot(v)]).toEqual(["-", "-", "-", "-", "-"]);
    expect([clock(null), clock("rusak"), duration(null)]).toEqual(["-", "-", "-"]);
  });
  it("tidak memberi tanda pada nilai yang dibulatkan ke nol", () => {
    expect(money("-0.004", "USD", true)).toBe("$0,00");
    expect(tone("-0.004")).toBe("flat");
    expect([tone(0.01), tone("-0.01")]).toEqual(["up", "down"]);
  });
  it("memakai jam WIB", () => {
    expect(clock("2026-12-24T08:21:04Z")).toBe("15:21");
    expect(clock("2026-12-24T17:00:04Z", true)).toBe("00:00:04");
    expect(tradingDayStart(Date.parse("2026-12-24T17:30:00Z"))).toBe(Date.parse("2026-12-24T17:00:00Z"));
    expect(tradingDayStart(Date.parse("2026-12-24T16:59:59Z"))).toBe(Date.parse("2026-12-23T17:00:00Z"));
  });
  it("menulis lama posisi", () => {
    expect([45, 720, 3600, 7500, 90000].map(duration)).toEqual(["45 dtk", "12 mnt", "1 jam", "2 jam 5 mnt", "1 hari 1 jam"]);
  });
});
