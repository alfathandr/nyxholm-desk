import { expect, it } from "vitest";
import type { TestStats } from "@/lib/api/types/bots";
import { costText, inR, liveText, worth } from "@/lib/desk/tests";

const s = (trades: number, expectancyR: number | null): TestStats => ({
  trades, wins: 0, losses: 0, winRate: null, winRateCI95: null, expectancyR, netR: 0, profitFactor: null, sufficientSample: trades >= 20, minSample: 20,
});

it("sampel kecil tidak pernah disebut untung atau rugi", () => {
  expect(worth(s(19, 3)).text).toBe("Baru 19 dari minimal 20, belum bisa menjadi pegangan");
  expect(worth(s(0, null))).toEqual({ text: "Belum ada sinyal", tone: "muted" });
  expect(worth(s(20, 0.1))).toEqual({ text: "Untung setelah biaya", tone: "up" });
  expect(worth(s(20, -0.1)).text).toBe("Rugi setelah biaya");
});

it("biaya yang belum terukur disebut belum dihitung, bukan nol", () => {
  const c = { commissionPerLotUsd: 7, commissionSource: "fallback" as const, stopSlippage: null, slippageSample: 2, slippageMinSample: 5 };
  const [fee, slip] = costText(c, 2);
  expect(fee).toContain("dari daftar tarif");
  expect(slip).toContain("belum dihitung: baru 2 dari 5");
  expect(costText({ ...c, stopSlippage: 0.3, slippageSample: 9 }, 2)[1]).toContain("0,30");
});

it("hasil sungguhan yang menyimpang diberi tanda, yang sedikit tidak dinilai", () => {
  const live = (verdict: "below" | "in_line" | "few_trades", n: number) => ({ verdict, results: s(n, -1), otherSettings: 0 });
  expect(liveText(live("below", 30)).warn).toBe(true);
  expect(liveText(live("in_line", 30)).warn).toBe(false);
  expect(liveText(live("few_trades", 0)).text).toContain("belum menutup trade");
  expect([inR(0.2), inR(-1), inR(null)]).toEqual(["+0,20R", "-1,00R", "-"]);
});
