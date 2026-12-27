import { describe, expect, it } from "vitest";
import { levelItems, levelProblem } from "@/components/layar/level-layer";
import type { TradingOrder, TradingPosition } from "@/lib/api/types/trading";

const position = (id: string, over: object = {}) =>
  ({ id, instrument: "XAUUSD", side: "buy", volume: "0.01", openPrice: "4480.00", origin: "MANUAL", botId: "manual", ...over }) as unknown as TradingPosition;
const order = (id: string, over: object = {}) =>
  ({ id, instrument: "XAUUSD", orderType: "limit", state: "placed", side: "sell", volume: "0.02", price: "4490.00", ...over }) as unknown as TradingOrder;

describe("sisi Stop Loss dan Take Profit", () => {
  it.each([
    ["sl", "buy", "4479", null],
    ["sl", "buy", "4481", "Stop Loss Buy harus di bawah 4.480,00."],
    ["tp", "buy", "4479", "Take Profit Buy harus di atas 4.480,00."],
    ["tp", "sell", "4479", null],
    ["sl", "sell", "4479", "Stop Loss Sell harus di atas 4.480,00."],
    ["sl", "sell", "4480", "Stop Loss Sell harus di atas 4.480,00."],
  ] as const)("%s %s di %s", (grip, side, value, want) => {
    expect(levelProblem(grip, side, value, "4480", 2)).toBe(want);
  });
});

describe("yang bisa digeser di chart", () => {
  const list = [position("a"), position("b", { origin: "PYTHON_BOT", botId: "mm_hunter" }), position("c", { instrument: "BTCUSD" })];
  const shown = new Set(["a", "b", "c"]);
  it("posisi manual dan pending order di instrumen yang dilihat", () => {
    const orders = [order("o"), order("x", { orderType: "sltp" }), order("y", { state: "cancelled" }), order("z", { instrument: "BTCUSD" })];
    expect(levelItems("XAUUSD", list, orders, shown, null).map((i) => i.id)).toEqual(["a", "o"]);
  });
  it("posisi bot hanya saat dipilih, dan bukan milik sendiri", () => {
    expect(levelItems("XAUUSD", list, [order("o")], shown, "b").map((i) => [i.id, i.own])).toEqual([["b", false]]);
  });
});
