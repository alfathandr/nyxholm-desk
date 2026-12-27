import { afterEach, expect, test, vi } from "vitest";
import type { GuestBoard, PublicChartResponse } from "@/lib/api/public";
import { boardFromChart, chartOf, decisionsOf, liveOf, loadBoard, marketCards, positionRows, tradeRows } from "@/lib/tamu";
import { candles, positions, publicActivity, publicBoard, quote } from "../mock/data";

const board = (): GuestBoard => publicBoard("XAUUSD", positions());
const chart = (): PublicChartResponse => ({
  ...candles("XAUUSD", "H1", 48),
  quote: quote("XAUUSD", 4482.15, Date.now(), 5000),
  activity: publicActivity("XAUUSD", positions(), true),
});
const reply = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

test("kartu instrumen: jumlah posisi, pemantauan, dan keputusan terakhir", () => {
  const b = board();
  const cards = marketCards(b, (s) => `/tamu/${s}`);
  expect(cards.map((c) => [c.symbol, c.status])).toEqual([
    ["XAUUSD", "1 posisi"],
    ["BTCUSD", "1 posisi"],
    ["ETHUSD", "Memantau"],
    ["EURUSD", "Memantau"],
    ["XAGUSD", "Memantau"],
    ["GBPUSD", "Memantau"],
    ["USDJPY", "Memantau"],
  ]);
  expect(cards[0]!.note).toContain("Tunggu uji ulang");
  b.instruments[2]!.marketOpen = false;
  b.instruments[3]!.watched = false;
  expect(marketCards(b, String).map((c) => c.status).slice(0, 4)).toEqual(["1 posisi", "1 posisi", "Pasar tutup", "Tidak ada posisi"]);
});

test("nilai yang tidak dikirim tampil kosong, bukan nol", () => {
  const b = board();
  Object.assign(b.positions[0]!, { volume: null, pnlUsd: null, rMultiple: null, openedAt: null, takeProfit: null, botId: null });
  Object.assign(b.trades[0]!, { volume: null, pnlUsd: null, exitReason: null });
  const [p] = positionRows(b, Date.now());
  expect(p).toMatchObject({ bot: "unknown", lot: "-", pnl: "-", r: "-", age: "-", tp: "-" });
  expect(p).not.toHaveProperty("progress");
  expect(tradeRows(b).find((t) => t.id === "h1")).toMatchObject({ lot: "-", pnl: "-", exit: "UNKNOWN" });
  expect(chartOf(b, "XAUUSD", []).markers).toEqual([]);
});

test("dari chart publik yang ada: hanya instrumen aktif, tanpa lot dan PnL", () => {
  const b = boardFromChart(chart());
  expect(b).toMatchObject({ activeInstrument: "XAUUSD", chat: false, trades: [] });
  expect(b.instruments).toHaveLength(1);
  expect(b.positions).toHaveLength(1);
  expect(b.positions[0]).toMatchObject({ botId: null, volume: null, pnlUsd: null, entryPrice: "4478.95" });
  expect(decisionsOf(b, "XAUUSD")).toHaveLength(1);
  /* Log yang tidak menyebut instrumen tidak ditebak milik instrumen lain. */
  expect(decisionsOf(b, "BTCUSD")).toEqual([]);
});

test("keadaan AI dari server, tanpa langkah karangan", () => {
  const b = board();
  const now = Date.parse(b.autopilot.nextCycleAt!) - 13_000;
  expect(liveOf(b, now)).toMatchObject({ state: "monitoring", countdown: "00:13" });
  b.autopilot.nextCycleAt = null;
  expect(liveOf(b, now)).not.toHaveProperty("countdown");
  b.autopilot.running = true;
  expect(liveOf(b, now)).toMatchObject({ state: "analyzing", task: "" });
  b.autopilot.phase = "off";
  expect(liveOf(b, now).state).toBe("standby");
});

test("board yang belum ada diganti chart publik, lalu dicoba lagi setelah lima menit", async () => {
  vi.useFakeTimers({ now: 1_800_000_000_000 });
  let ready = false;
  const paths: string[] = [];
  vi.stubGlobal("fetch", async (u: string) => {
    paths.push(u.split("/").at(-1)!.split("?")[0]!);
    if (!u.includes("board")) return reply(200, chart());
    return ready ? reply(200, board()) : reply(404, { code: "not_found" });
  });
  expect((await loadBoard()).limited).toBe(true);
  expect((await loadBoard()).limited).toBe(true);
  expect(paths).toEqual(["board", "chart", "chart"]);
  ready = true;
  vi.setSystemTime(Date.now() + 300_000);
  expect((await loadBoard()).limited).toBe(false);
});

test("halaman publik yang dimatikan tidak dialihkan ke chart", async () => {
  vi.useFakeTimers({ now: 1_900_000_000_000 });
  vi.stubGlobal("fetch", async () => reply(404, { code: "public_chart_disabled", title: "public_chart_disabled" }));
  await expect(loadBoard()).rejects.toMatchObject({ status: 404 });
});
