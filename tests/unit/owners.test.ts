import { beforeEach, describe, expect, it, vi } from "vitest";
import type { TradingHistoryItem, TradingPosition } from "@/lib/api/types/trading";
import * as mock from "../mock/data";

const strip = <T extends object>(x: T, origin: object): T => ({ ...x, botId: undefined, botName: undefined, ...origin });
const open = mock.positions().map((p) => strip(p, { origin: "PYTHON_BOT" })) as TradingPosition[];
const closed = mock.history().map((h) => strip(h, { positionOrigin: h.positionOrigin ?? "PYTHON_BOT" })) as TradingHistoryItem[];
const load = async () => {
  vi.resetModules();
  const { botsApi } = await import("@/lib/api/bots");
  return { botsApi, ...(await import("@/lib/desk/owners")) };
};

describe("nama bot dari catatan bot", () => {
  beforeEach(() => void vi.restoreAllMocks());

  it("posisi terbuka lewat chart-activity, lalu diingat", async () => {
    const { botsApi, nameOpen } = await load();
    const get = vi
      .spyOn(botsApi, "chartActivity")
      .mockImplementation(async (s) => mock.chartActivity(s as never, mock.positions()));
    expect((await nameOpen(open)).map((p) => p.botId)).toEqual(["mm_hunter", "trend_runner"]);
    expect(get).toHaveBeenCalledTimes(2);
    await nameOpen(open);
    expect(get).toHaveBeenCalledTimes(2);
  });
  it("catatan bot gagal dimuat: posisi tetap tampil dan dicoba lagi", async () => {
    const { botsApi, nameOpen } = await load();
    const get = vi.spyOn(botsApi, "chartActivity").mockRejectedValue(new Error("502"));
    expect(await nameOpen(open)).toEqual(open);
    await nameOpen(open);
    expect(get).toHaveBeenCalledTimes(4);
  });
  it("catatan bot lambat: posisi tidak tertahan, namanya menyusul", async () => {
    vi.useFakeTimers();
    const { botsApi, nameOpen } = await load();
    let answer = () => {};
    vi.spyOn(botsApi, "chartActivity").mockImplementation(
      (s) => new Promise((r) => (answer = () => r(mock.chartActivity(s as never, mock.positions())))),
    );
    const first = nameOpen([open[0]!]);
    await vi.advanceTimersByTimeAsync(1500);
    expect((await first)[0]!.botId).toBeUndefined();
    answer();
    await vi.advanceTimersByTimeAsync(0);
    expect((await nameOpen([open[0]!]))[0]!.botId).toBe("mm_hunter");
    vi.useRealTimers();
  });
  it("riwayat lewat catatan trade, dan order AI atau manual tidak meminta apa pun", async () => {
    const { botsApi, nameClosed } = await load();
    const get = vi.spyOn(botsApi, "trades").mockResolvedValue({ items: mock.botTrades(), nextCursor: null });
    expect((await nameClosed(closed)).map((h) => h.botId)).toEqual([undefined, "hyper_scalper", "trend_runner", "mm_hunter"]);
    expect(get).toHaveBeenCalledTimes(1);
    get.mockClear();
    await nameClosed([closed[0]!]);
    expect(get).not.toHaveBeenCalled();
  });
});
