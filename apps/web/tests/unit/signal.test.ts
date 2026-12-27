import { describe, expect, it } from "vitest";
import type { BacktestTrade } from "@/lib/api/types/bots";
import { basisOf, nextCheck, settle, signalBody, signalNote, signalOf, type Signal } from "@/lib/desk/signal";
import { guestMoney, signalFrom } from "@/lib/tamu";

const trade = (over: Partial<BacktestTrade> = {}): BacktestTrade => ({
  side: "buy",
  entry: 100,
  stopLoss: 95,
  takeProfit: 110,
  exitPrice: 101,
  outcome: "timeout",
  heldMinutes: 30,
  openedAt: "2026-12-25T10:00:00+00:00",
  ...over,
});
const of = (...sample: BacktestTrade[]) => signalOf({ botId: "x", instrument: "XAUUSD", trades: sample.length, sample });
const open = of(trade())!;
const bar = (t: number, l: number, h: number) => ({ t: open.at + t, o: l, c: h, l, h });

describe("sinyal dari server", () => {
  it("memakai trade terakhir, dan timeout sebelum 4 jam berarti masih berjalan", () => {
    expect(of()).toBeNull();
    expect(of(trade({ outcome: "tp" }), trade({ side: "sell" }))).toMatchObject({ side: "sell", state: "open" });
    expect(of(trade({ heldMinutes: 240 }))!.state).toBe("expired");
    expect(of(trade({ outcome: "sl" }))!.state).toBe("sl");
    expect(of(trade({ takeProfit: null }))!.tp).toBeNull();
  });
  it("hanya menimpa ukuran lot, tidak ada angka strategi yang dikirim", () => {
    const body = signalBody("BTCUSD", { from: 0, spread: 12 });
    expect(body).toMatchObject({ instrument: "BTCUSD", assumedSpread: 12, maxHoldMinutes: 240 });
    expect(body.config).toEqual({ instrumentOverrides: { BTCUSD: { riskPerTradeUsd: 100, adaptiveLot: true } } });
    expect(signalBody("BTCUSD", { from: 0, spread: null })).not.toHaveProperty("assumedSpread");
  });
  it("dasar hitungan tetap selama sinyal berjalan, dan baru setelah selesai", () => {
    const basis = { from: 900, spread: 0.2 };
    expect(basisOf({ basis, signal: open }, 0.5, 100_000)).toBe(basis);
    expect(basisOf({ basis, signal: { ...open, state: "tp" } }, 0.5, 100_000)).toEqual({ from: 99_900 - 28_800, spread: 0.5 });
  });
  it("diperiksa 10 detik setelah candle M5 berikutnya tutup, tidak pernah terlewat", () => {
    expect(nextCheck(0)).toBe(10_000);
    expect(nextCheck(10_000)).toBe(310_000);
    expect(nextCheck(305_000)).toBe(310_000);
    expect(nextCheck(310_001)).toBe(610_000);
  });
});

describe("SL dan TP yang sudah tersentuh", () => {
  it("Buy dibaca dari Bid, SL didahulukan bila keduanya di satu candle", () => {
    expect(settle(open, [bar(0, 96, 109)], null).state).toBe("open");
    expect(settle(open, [bar(0, 96, 110)], null).state).toBe("tp");
    expect(settle(open, [bar(0, 95, 111)], null).state).toBe("sl");
    expect(settle(open, [bar(-300, 90, 120)], null).state).toBe("open");
    expect(settle(open, [], { bid: 95, ask: 95.2 }).state).toBe("sl");
  });
  it("Sell ditutup di Ask", () => {
    const sell: Signal = { ...open, side: "sell", sl: 105, tp: 90 };
    const quote = { bid: 100, ask: 101 };
    expect(settle(sell, [bar(0, 95, 103.9)], quote).state).toBe("open");
    expect(settle(sell, [bar(0, 95, 104)], quote).state).toBe("sl");
    expect(settle(sell, [bar(0, 89.5, 100)], quote).state).toBe("open");
    expect(settle(sell, [bar(0, 89, 100)], quote).state).toBe("tp");
  });
});

it("keterangan saat tidak ada kotak", () => {
  expect(signalNote(open, false)).toBeNull();
  expect(signalNote(undefined, false)).toContain("memeriksa");
  expect(signalNote(undefined, true)).toContain("belum bisa menghitung");
  expect(signalNote(null, false)).toBe("Rekomendasi Entry: menunggu setup");
  expect(signalNote({ ...open, state: "tp" }, false)).toMatch(/Terakhir Buy 17[.:]00, kena TP/);
});

it("tamu: field yang belum dikirim server dibedakan dari belum ada sinyal", () => {
  const base = { instrument: "XAUUSD", timeframe: "M5", items: [] } as unknown as Parameters<typeof signalFrom>[0];
  expect(signalFrom(base)).toBeUndefined();
  expect(signalFrom({ ...base!, recommendation: null })).toBeNull();
  expect(guestMoney("XAUUSD", "buy", 4000, 4010)).toBe("+$10,00");
  expect(guestMoney("EURUSD", "sell", 1.1, 1.101)).toBe("-$1,00");
  expect(guestMoney("XAGUSD", "buy", 42, 42.2)).toBe("+$10,00");
  expect(guestMoney("USDJPY", "buy", 159.68, 160)).toBe("+$2,00");
});
