import AxeBuilder from "@axe-core/playwright";
import { expect, test as base, type Page } from "@playwright/test";
import type { MockServer } from "../tests/mock/server";
import { at } from "./base";
import { ownServer } from "./server";

const test = base.extend<{ mock: MockServer }>({
  mock: async ({ page }, give) => {
    const mock = await ownServer(page);
    await give(mock);
    await mock.close();
  },
});
const DESK = [1440, 900] as const;
const PHONE = [390, 844] as const;
const open = async (page: Page, size: readonly [number, number]) => {
  await page.setViewportSize({ width: size[0], height: size[1] });
  await page.goto(at("/bot"));
};
const toast = (page: Page) => page.locator(".ly-toast");
const sent = (m: MockServer) => m.calls().filter((c) => c.method === "PUT" && /\/(risk-limits|config)$/.test(c.path));
const shot = (page: Page, name: string) =>
  process.env["GALERI_OUT"] ? page.screenshot({ path: `${process.env["GALERI_OUT"]}/${name}.png` }) : Promise.resolve();

test("pengguna mengubah lot dan risiko bot, dan pelonggaran di bot yang berjalan minta persetujuan", async ({ page, mock }) => {
  mock.edit((s) => void Object.assign(s.user, { role: "user", allowedBots: ["mm_hunter"] }));
  await open(page, PHONE);
  await page.getByRole("button", { name: "Pengaturan MM Hunter" }).click();
  await page.getByRole("button", { name: "Lot dan risiko" }).click();
  const box = page.getByRole("dialog", { name: "Lot dan risiko MM Hunter" });
  const save = box.getByRole("button", { name: "Simpan lot dan risiko" });
  await expect(save).toBeDisabled();
  await box.getByRole("switch", { name: "Lot tetap" }).click();
  await box.getByLabel("Lot per entry", { exact: true }).fill("0,03");
  await box.getByLabel("Posisi maksimal per instrumen", { exact: true }).fill("2");
  await shot(page, "lot-bot-ponsel");
  expect((await new AxeBuilder({ page }).include("[role=dialog]").analyze()).violations).toEqual([]);
  await save.click();
  await expect(toast(page)).toHaveText("Lot dan risiko MM Hunter tersimpan.");
  expect(sent(mock).at(-1)!.body).toEqual({
    updatedBy: "user",
    config: { risk: { fixedLot: 0.03, maxPositionsPerInstrument: 2, maxOpenPositions: 2 } },
  });
  await expect(save).toBeDisabled();
  await expect(box.getByLabel("Lot per entry", { exact: true })).toHaveValue("0,03");

  await box.getByLabel("Risiko per trade", { exact: true }).fill("2");
  await save.click();
  const ask = page.getByRole("alertdialog", { name: "Longgarkan risiko MM Hunter?" });
  await expect(ask).toContainText("lot atau risiko yang lebih besar");
  expect(sent(mock).at(-1)!.body).not.toHaveProperty("confirmLive");
  await ask.getByRole("checkbox").check();
  await ask.getByRole("button", { name: "Simpan" }).click();
  await expect(toast(page)).toHaveText("Lot dan risiko MM Hunter tersimpan.");
  expect(sent(mock).at(-1)!.body).toEqual({ updatedBy: "user", config: { risk: { riskPerTradeUsd: 2 } }, confirmLive: true });
  await expect(box.getByLabel("Risiko per trade", { exact: true })).toHaveValue("2,00");
});

test("batas akun dan batas lot per instrumen disimpan terpisah, dan batas bot mengikuti batas akun", async ({ page, mock }) => {
  await open(page, DESK);
  await page.getByRole("button", { name: "Ubah batas akun" }).click();
  const box = page.getByRole("dialog", { name: "Batas risiko akun" });
  await box.getByLabel("Batas rugi harian", { exact: true }).fill("5");
  await box.getByRole("switch", { name: "Batasi risiko per trade" }).click();
  await box.getByLabel("Risiko maksimal per trade", { exact: true }).fill("1,25");
  await box.getByLabel("Posisi terbuka maksimal", { exact: true }).fill("4");
  await shot(page, "batas-akun-desktop");
  expect((await new AxeBuilder({ page }).include("[role=dialog]").analyze()).violations).toEqual([]);
  await box.getByRole("button", { name: "Simpan batas akun" }).click();
  await expect(toast(page)).toHaveText("Batas risiko akun tersimpan.");
  expect(sent(mock).at(-1)!.body).toEqual({
    maxDailyLossUsd: "5.00",
    maxRiskPerTradeUsd: "1.25",
    maxOpenPositions: 4,
    maxTotalPositions: 4,
  });

  await box.getByRole("radio", { name: "BTCUSD" }).click();
  await box.getByLabel("Lot maksimal per order", { exact: true }).fill("0,25");
  await expect(box.getByLabel("Total lot terbuka maksimal", { exact: true })).toHaveValue("0,25");
  await box.getByRole("button", { name: "Simpan batas lot BTCUSD" }).click();
  await expect(toast(page)).toHaveText("Batas lot BTCUSD tersimpan.");
  expect(sent(mock).at(-1)!.body).toEqual({ activeInstrument: "BTCUSD", maxLotPerTrade: "0.25", maxTotalLots: "0.25" });

  await box.getByRole("switch", { name: "Batasi risiko per trade" }).click();
  await box.getByRole("button", { name: "Simpan batas akun" }).click();
  await expect.poll(() => sent(mock).at(-1)!.body).toEqual({ maxRiskPerTradeUsd: "" });
  await box.getByRole("button", { name: "Tutup panel" }).click();

  await page.getByRole("button", { name: "Lot dan risiko" }).click();
  const bot = page.getByRole("dialog", { name: "Lot dan risiko MM Hunter" });
  await expect(bot).toContainText("Tidak bisa melebihi batas akun $5,00.");
  await bot.getByLabel("Batas rugi harian bot", { exact: true }).fill("9");
  await bot.getByLabel("Batas rugi harian bot", { exact: true }).blur();
  await expect(bot.getByLabel("Batas rugi harian bot", { exact: true })).toHaveValue("5,00");
});

test("risiko AI Autopilot milik admin, dan semua isian terkunci saat offline", async ({ page, context, mock }) => {
  await open(page, PHONE);
  await page.getByRole("button", { name: "Pengaturan AI Autopilot" }).click();
  await page.getByRole("button", { name: "Lot dan risiko" }).click();
  const box = page.getByRole("dialog", { name: "Lot dan risiko AI Autopilot" });
  await box.getByRole("radio", { name: "Persen ekuitas" }).click();
  await box.getByLabel("Risiko per trade", { exact: true }).fill("0,5");
  await context.setOffline(true);
  await expect(box.getByRole("button", { name: "Simpan risiko" })).toBeDisabled();
  await expect(box.getByLabel("Risiko per trade", { exact: true })).toBeDisabled();
  await context.setOffline(false);
  await box.getByRole("button", { name: "Simpan risiko" }).click();
  await expect(toast(page)).toHaveText("Risiko AI Autopilot tersimpan.");
  expect(sent(mock).at(-1)!.body).toEqual({ riskMode: "PERCENT_EQUITY", riskValue: "0.50" });
});
