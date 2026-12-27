import { describe, expect, it } from "vitest";
import { contractSize, moneyAt, riskReward } from "@/lib/pnl";
import { specs } from "../mock/data";

const spec = (s: string) => specs().find((x) => x.instrument === s)!;

describe("contractSize", () => {
  it("memakai kontrak akun hanya bila cocok dengan instrumennya", () => {
    expect(contractSize(spec("XAUUSD"), { contractSize: "100", currency: "USD" })).toBe(100);
    /* Akun mengirim kontrak XAUUSD, tetapi yang dihitung BTCUSD. */
    expect(contractSize(spec("BTCUSD"), { contractSize: "100", currency: "USD" })).toBe(1);
    /* Akun USD dengan instrumen aktif BTCUSD (kontrak 1): melihat XAUUSD tetap memakai 100, bukan kontrak sen 1. */
    expect(contractSize(spec("XAUUSD"), { contractSize: "1", currency: "USD" })).toBe(100);
  });
  it("memakai kontrak sen untuk akun sen", () => {
    expect(contractSize(spec("EURUSD"), { contractSize: "1", currency: "USC" })).toBe(1000);
    expect(contractSize(spec("XAUUSD"), { contractSize: "1", currency: "USC" })).toBe(1);
    /* Akun sen dengan instrumen aktif XAUUSD (kontrak 1): melihat BTCUSD tetap memakai kontrak sen 0.01, bukan standar 1. */
    expect(contractSize(spec("BTCUSD"), { contractSize: "1", currency: "USC" })).toBe(0.01);
  });
  it("mengubah gerak yen menjadi dolar dengan harga keluar", () => {
    const usd = { contractSize: "625", currency: "USD" };
    expect(contractSize(spec("USDJPY"), usd, "160")).toBe(625);
    expect(contractSize(spec("USDJPY"), { ...usd, currency: "USC" }, "160")).toBe(6.25);
    /* Di harga 100, nilai USD dari akun sama dengan kontrak sen. Itu tidak boleh dianggap cocok. */
    expect(contractSize(spec("USDJPY"), { contractSize: "1000", currency: "USD" }, "100")).toBe(1000);
    expect(contractSize(spec("USDJPY"), usd)).toBeNull();
    expect(contractSize(spec("XAGUSD"), { contractSize: "5000", currency: "USD" }, "42")).toBe(5000);
  });
});

describe("moneyAt", () => {
  const base = { entry: "4478.95", volume: "0.02", contract: 100, unitsPerUsd: "1" };
  it("menghitung untung dan rugi menurut arah", () => {
    expect(moneyAt({ ...base, side: "buy", price: "4471.20" })).toBeCloseTo(-15.5);
    expect(moneyAt({ ...base, side: "sell", price: "4471.20" })).toBeCloseTo(15.5);
  });
  it("mengubah ke mata uang akun sen", () => {
    expect(moneyAt({ ...base, side: "buy", price: "4498", contract: 1, unitsPerUsd: "100" })).toBeCloseTo(38.1);
  });
  it("tidak menebak bila data kurang", () => {
    expect(moneyAt({ ...base, side: "buy", price: null })).toBeNull();
    expect(moneyAt({ ...base, side: "buy", price: "1", unitsPerUsd: undefined })).toBeNull();
    expect(moneyAt({ ...base, side: "buy", price: "1", contract: null })).toBeNull();
  });
});

it("riskReward hanya untuk SL dan TP di sisi yang benar", () => {
  expect(riskReward("buy", 100, 90, 120)).toBe(2);
  expect(riskReward("sell", 100, 110, 80)).toBe(2);
  expect(riskReward("buy", 100, 110, 120)).toBeNull();
  expect(riskReward("buy", 100, null, 120)).toBeNull();
});
