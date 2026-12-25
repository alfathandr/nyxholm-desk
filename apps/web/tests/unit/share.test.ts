import { describe, expect, it } from "vitest";
import type { BotTrade } from "@/lib/api/types/bots";
import type {
  TradingHistoryItem,
  TradingPosition,
} from "@/lib/api/types/trading";
import type { Desk } from "@/lib/desk/base";
import { positionView, tradeViews } from "@/lib/desk/orders";
import {
  closedOrder,
  moved,
  shareLine,
  sharePortfolio,
  sharePosition,
  shareTimeframe,
  shareTrade,
} from "@/lib/desk/share";
import * as mock from "../mock/data";

/* Kamis 24 Des 2026, 15:00 WIB. */
const NOW = Date.parse("2026-12-24T08:00:00Z");
const H = 3_600_000;
const iso = (hours: number) => new Date(NOW - hours * H).toISOString();
const desk: Desk = {
  specs: mock.specs(),
  account: { ...mock.account(), balance: "1000.00", equity: "1012.50" },
};
const deal = (
  id: string,
  net: string,
  hours: number,
  o: Partial<TradingHistoryItem> = {},
): TradingHistoryItem => ({
  id,
  mode: "real",
  kind: "close",
  positionId: `p${id}`,
  instrument: "XAUUSD",
  side: "sell",
  direction: "buy",
  volume: "0.02",
  entryPrice: "4400.00",
  exitPrice: "4411.00",
  commission: "0",
  swap: "0",
  netPnl: net,
  timestamp: iso(hours),
  botId: "mm_hunter",
  ...o,
});
const all = (items: TradingHistoryItem[], truncated = false) =>
  sharePortfolio(desk, { items, truncated }, "live", NOW);

describe("bagikan portfolio", () => {
  const items = [
    deal("1", "30.00", 1),
    deal("2", "-10.00", 2, { botId: null, positionOrigin: null }),
    deal("3", "80.00", 72),
  ];
  it("angka, persen dari saldo awal, dan bagian tiap pembuat", () => {
    const [today, week, month] = all(items).map((p) => p.data);
    expect(today).toMatchObject({
      mode: "live",
      pnl: "+$20,00",
      pct: "+2,04%",
      balance: "$1.012,50",
      tone: "up",
      curve: [0, -10, 20],
    });
    expect(today!.stats).toEqual([
      { label: "Trade", value: "2" },
      { label: "Win rate", value: "50%" },
      { label: "Profit factor", value: "3,0" },
    ]);
    expect(today!.bots).toEqual([
      { bot: "mm_hunter", pct: "+3,06%", pnl: "+$30,00", tone: "up" },
      { bot: "unknown", pct: "-1,02%", pnl: "-$10,00", tone: "down" },
    ]);
    expect(week).toMatchObject({
      pnl: "+$100,00",
      pct: "+11,11%",
      date: "18 sampai 24 Des 2026",
    });
    expect(month!.date).toBe("1 sampai 24 Des 2026");
  });
  it("setoran atau penarikan membuat persen kosong, bukan salah", () => {
    const [today, week] = all([
      ...items,
      deal("4", "500.00", 48, { kind: "balance" }),
    ]).map((p) => p.data);
    expect(today!.pct).toBe("+2,04%");
    expect(week).toMatchObject({ pct: "-", pnl: "+$100,00" });
    expect(week!.bots.every((b) => b.pct === "-")).toBe(true);
  });
  it("periode yang riwayatnya terpotong tidak ditawarkan", () => {
    expect(all(items, true).map((p) => p.label)).toEqual(["Hari ini"]);
  });
  it("tanpa trade tetap punya garis datar", () => {
    expect(all([])[0]!.data).toMatchObject({
      curve: [0, 0],
      pnl: "$0,00",
      tone: "flat",
      bots: [],
    });
  });
  it("minggu yang melewati pergantian tahun", () => {
    const jan = sharePortfolio(
      desk,
      { items: [], truncated: false },
      "live",
      Date.parse("2027-01-02T05:00:00Z"),
    );
    expect(jan[1]!.data.date).toBe("27 Des 2026 sampai 2 Jan 2027");
  });
});

const bars = Array.from({ length: 60 }, (_, i) => ({
  t: NOW / 1000 - (59 - i) * 60,
  o: i,
  h: i,
  l: i,
  c: i,
}));
describe("garis harga", () => {
  it("24 bar sebelum entry, entry, bar selama order, harga terakhir", () => {
    const { line, entryAt } = shareLine(
      bars,
      100,
      200,
      NOW - 10 * 60_000,
      NOW - 5 * 60_000,
    );
    expect(entryAt).toBe(24);
    expect(line.slice(0, 24)).toEqual(
      Array.from({ length: 24 }, (_, i) => 25 + i),
    );
    expect(line.slice(24)).toEqual([100, 49, 50, 51, 52, 53, 200]);
  });
  it("tanpa bar atau waktu buka hanya entry dan harga terakhir", () => {
    expect(shareLine([], 1, 2, NOW, NOW)).toEqual({ line: [1, 2], entryAt: 0 });
    expect(shareLine(bars, 1, 2, null, NOW)).toEqual({
      line: [1, 2],
      entryAt: 0,
    });
    expect(shareLine(bars, 1, 2, NOW - 90 * 60_000, NOW)).toEqual({
      line: [1, 2],
      entryAt: 0,
    });
  });
  it("timeframe mengikuti umur order", () => {
    expect(
      [1, 24, 100, 400, 2400].map((h) => shareTimeframe(NOW - h * H, NOW)),
    ).toEqual(["M1", "M5", "M15", "H1", "H4"]);
  });
  it("perubahan harga mengikuti arah", () => {
    expect([moved(100, 101, "buy"), moved(100, 101, "sell")]).toEqual([
      "+1,00%",
      "-1,00%",
    ]);
  });
});

describe("bagikan order", () => {
  const pos = (o: Partial<TradingPosition>): TradingPosition => ({
    ...mock.positions()[0]!,
    mode: "real",
    openedAt: iso(2),
    ...o,
  });
  const view = (o: Partial<TradingPosition> = {}) =>
    positionView(desk, pos(o), undefined, new Set(), NOW);
  it("posisi berjalan", () => {
    const d = sharePosition(desk, view(), [], NOW);
    expect(d).toMatchObject({
      symbol: "XAUUSD",
      side: "buy",
      bot: "mm_hunter",
      mode: "live",
      status: "Berjalan",
      date: "24 Des 2026, 15:00 WIB",
      duration: "2 jam",
      priceLabel: "Harga kini",
      r: "-",
      rr: "1 : 2,5",
    });
  });
  it("tanpa SL atau dengan SL di entry, R:R tidak dikarang", () => {
    expect(
      sharePosition(desk, view({ stopLoss: null }), [], NOW),
    ).toMatchObject({ sl: "-", rr: "-" });
    expect(
      sharePosition(desk, view({ stopLoss: pos({}).openPrice }), [], NOW).rr,
    ).toBe("-");
  });
  const trade = {
    ...mock.botTrades()[0]!,
    entryPrice: 4400,
    exitPrice: 4411,
    initialSl: 4390,
    initialTp: 4420,
    side: "buy" as const,
  };
  const order = (h: TradingHistoryItem, rest: TradingHistoryItem[] = []) =>
    closedOrder(tradeViews(desk, [h, ...rest])[0], [h, ...rest]);
  it("trade bot Python membawa SL awal, TP awal, dan R", () => {
    const h = deal("1", "22.00", 1, { kind: "tp", exitReason: "TP_HIT" });
    expect(
      shareTrade(
        desk,
        order(h)!,
        { ...trade, openedAt: iso(2.5) } as BotTrade,
        [],
      ),
    ).toMatchObject({
      status: "Ditutup di TP",
      date: "24 Des 2026, 14:00 WIB",
      duration: "1 jam 30 mnt",
      r: "+1,10R",
      pct: "+0,25%",
      sl: "4.390,00",
      tp: "4.420,00",
      rr: "1 : 2,0",
      priceLabel: "Harga tutup",
    });
  });
  it("trade manual: lama posisi dari deal pembuka, SL, TP, dan R kosong", () => {
    const open = deal("0", "0", 3, {
      kind: "open",
      positionId: "p1",
      side: "buy",
    });
    const h = deal("1", "22.00", 1, { entryPrice: null, botId: "manual" });
    expect(shareTrade(desk, order(h, [open])!, undefined, [])).toMatchObject({
      bot: "manual",
      entry: "4.400,00",
      duration: "2 jam",
      r: "-",
      sl: "-",
      tp: "-",
      rr: "-",
      line: [4400, 4411],
    });
  });
  it("tanpa arah atau harga entry tidak bisa dibagikan", () => {
    expect(order(deal("1", "1", 1, { direction: null }))).toBeNull();
    expect(order(deal("1", "1", 1, { entryPrice: null }))).toBeNull();
  });
});
