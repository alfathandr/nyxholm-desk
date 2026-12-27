import AxeBuilder from "@axe-core/playwright";
import { expect, test as base, type Page } from "@playwright/test";
import * as sample from "../tests/mock/data";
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
const open = async (page: Page, width: number, height: number) => {
  await page.setViewportSize({ width, height });
  await page.goto(at("/bot"));
};
const toast = (page: Page) => page.locator(".ly-toast");
const card = (page: Page) => page.getByRole("region", { name: "Bot buatan sendiri" });
const sent = (m: MockServer, method: string, path: RegExp) => m.calls().filter((c) => c.method === method && path.test(c.path));
const shot = (page: Page, name: string) =>
  process.env["GALERI_OUT"] ? page.screenshot({ path: `${process.env["GALERI_OUT"]}/${name}.png` }) : Promise.resolve();
const clean = async (page: Page) => expect((await new AxeBuilder({ page }).include("[role=dialog]").analyze()).violations).toEqual([]);
/** Bot impor yang sudah tersimpan. */
const seed = (mock: MockServer, names: string[], on = 0) =>
  mock.edit((s) => {
    for (const [i, nama] of names.entries()) {
      const b = sample.customBot({ ...sample.EXAMPLE, nama }, `0000000${i}`);
      s.custom.push(b);
      s.bots.push(sample.bot(b.botId, { botName: nama, custom: true, enabled: i < on, status: i < on ? "SCANNING" : "OFF" }));
      s.botConfig[b.botId] = { risk: sample.botRisk(), filters: sample.botFilters() };
    }
  });

test("teman mengimpor bot: JSON salah dijelaskan, yang benar tersimpan mati lalu bisa dinyalakan", async ({ page, context, mock }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  mock.edit((s) => void Object.assign(s.user, { role: "user", bots: ["custom"] }));
  await open(page, 390, 844);
  await expect(card(page)).toContainText("0 dari 5 tersimpan, 0 dari 2 aktif");
  await card(page).getByRole("button", { name: "Salin panduan untuk AI" }).click();
  await expect(toast(page)).toContainText("Panduan disalin");
  expect(await page.evaluate(() => navigator.clipboard.readText())).toContain("# Panduan membuat bot trading");

  await card(page).getByRole("button", { name: "Impor bot JSON" }).click();
  const box = page.getByRole("dialog", { name: "Impor bot JSON" });
  await box.getByLabel("JSON bot").fill('{"versi": 1}');
  await box.getByRole("button", { name: "Periksa" }).click();
  await expect(box.getByRole("alert")).toContainText("nama: wajib diisi");
  await expect(box.getByRole("button", { name: "Simpan bot" })).toHaveCount(0);
  await box.getByRole("button", { name: "Salin pesan untuk AI" }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toContain("Perbaiki JSON ini");
  await clean(page);

  await box.getByLabel("Berkas JSON").setInputFiles({
    name: "bot.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify({ ...sample.EXAMPLE, nama: "Bot Teman" })),
  });
  await box.getByRole("button", { name: "Periksa" }).click();
  await expect(box.getByRole("status")).toContainText("Buy bila EMA 20 di M15 di atas EMA 50 di M15");
  await expect(box.getByRole("status")).toContainText("Akun Anda Real");
  await shot(page, "impor-ponsel");
  await clean(page);
  expect(sent(mock, "POST", /python-bots\/custom$/)).toHaveLength(0);
  await box.getByRole("button", { name: "Simpan bot" }).click();
  await expect(toast(page)).toContainText("Bot Teman tersimpan dan masih mati");
  /* Lanjut ke lot dan risiko, karena keduanya memang tidak berasal dari JSON. */
  await page.getByRole("dialog", { name: "Lot dan risiko Bot Teman" }).getByRole("button", { name: "Tutup panel" }).click();

  await page.getByRole("switch", { name: "Bot Teman" }).click();
  const ask = page.getByRole("alertdialog");
  await expect(ask).toContainText("Aturannya buatan Anda sendiri");
  await ask.getByRole("checkbox").check();
  await ask.getByRole("button", { name: "Jalankan" }).click();
  await expect(card(page)).toContainText("1 dari 5 tersimpan, 1 dari 2 aktif");
  expect(sent(mock, "POST", /custom_\w+\/start$/).at(-1)!.body).toMatchObject({ executionMode: "live", confirmLive: true });
  await shot(page, "bot-impor-ponsel");
});

test("aturan bot impor bisa diekspor, diganti, dan dihapus setelah bot dimatikan", async ({ page, mock }) => {
  seed(mock, ["Bot Satu", "Bot Dua"], 1);
  await open(page, 1440, 900);
  await card(page).getByRole("button", { name: /Bot Satu/ }).click();
  const one = page.getByRole("dialog", { name: "Aturan Bot Satu" });
  await expect(one).toContainText("Stop Loss: 1.5 x ATR 14 M5 dari entry.");
  await expect(one.getByRole("button", { name: "Hapus bot" })).toBeDisabled();
  await expect(one.getByRole("button", { name: "Ganti aturan" })).toBeDisabled();
  const wait = page.waitForEvent("download");
  await one.getByRole("button", { name: "Ekspor JSON" }).click();
  expect((await wait).suggestedFilename()).toBe("bot-satu.json");
  await clean(page);
  await one.getByRole("button", { name: "Tutup panel" }).click();

  await card(page).getByRole("button", { name: /Bot Dua/ }).click();
  await page.getByRole("button", { name: "Ganti aturan" }).click();
  const swap = page.getByRole("dialog", { name: "Ganti aturan bot" });
  await swap.getByRole("button", { name: "Contoh EMA Pullback" }).click();
  await swap.getByRole("button", { name: "Periksa" }).click();
  await swap.getByRole("button", { name: "Ganti aturan" }).click();
  await page.getByRole("dialog", { name: "Lot dan risiko EMA Pullback" }).getByRole("button", { name: "Tutup panel" }).click();
  expect(sent(mock, "POST", /python-bots\/custom$/).at(-1)!.body["replaceBotId"]).toBe("custom_00000001");

  await card(page).getByRole("button", { name: /EMA Pullback/ }).click();
  await page.getByRole("button", { name: "Hapus bot" }).click();
  await page.getByRole("alertdialog", { name: "Hapus EMA Pullback?" }).getByRole("button", { name: "Hapus bot" }).click();
  await expect(toast(page)).toHaveText("EMA Pullback dihapus.");
  await expect(card(page)).toContainText("1 dari 5 tersimpan");
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("lima bot tersimpan mengunci impor, dan tanpa izin bagian ini tidak ada", async ({ page, mock }) => {
  seed(mock, ["Satu A", "Dua B", "Tiga C", "Empat D", "Lima E"], 2);
  await open(page, 1440, 900);
  await expect(card(page).getByRole("button", { name: "Impor bot JSON" })).toBeDisabled();
  await expect(card(page)).toContainText("Hapus salah satu untuk menambah yang baru.");
  await shot(page, "bot-impor-desktop");

  /* Halaman lama ditinggalkan dulu. Permintaan berkalanya bisa tiba setelah catatan dikosongkan. */
  await page.goto("about:blank");
  mock.edit((s) => {
    Object.assign(s.user, { role: "user", bots: ["mm_hunter"] });
    s.calls.length = 0;
  });
  await page.goto(at("/bot"));
  await expect(page.getByRole("switch", { name: "Matikan MM Hunter" }).first()).toBeVisible();
  await expect(card(page)).toHaveCount(0);
  await expect(page.getByText("Satu A")).toHaveCount(0);
  expect(sent(mock, "GET", /python-bots\/custom/)).toHaveLength(0);
});

test("bot ketiga yang dinyalakan ditolak dengan alasannya", async ({ page, mock }) => {
  seed(mock, ["Satu A", "Dua B", "Tiga C"], 2);
  await open(page, 390, 844);
  await page.getByRole("switch", { name: "Tiga C" }).click();
  const ask = page.getByRole("alertdialog");
  await ask.getByRole("checkbox").check();
  await ask.getByRole("button", { name: "Jalankan" }).click();
  await expect(toast(page)).toContainText("2 bot");
});

test("jadwal tiap bot dan AI Autopilot disimpan sendiri-sendiri", async ({ page, mock }) => {
  await open(page, 390, 844);
  await page.getByRole("button", { name: "Pengaturan MM Hunter" }).click();
  await expect(page.getByRole("dialog")).toContainText("Belum memakai jadwal.");
  await page.getByRole("button", { name: "Jadwal", exact: true }).click();
  const box = page.getByRole("dialog", { name: "Jadwal MM Hunter" });
  const save = box.getByRole("button", { name: "Simpan jadwal" });
  await expect(save).toBeDisabled();
  await box.getByRole("switch", { name: "Pakai jadwal" }).click();
  await box.getByRole("button", { name: "Jum", exact: true }).click();
  await box.getByLabel("Mulai").fill("20:00");
  await box.getByLabel("Selesai").fill("02:30");
  await expect(box.getByRole("status")).toHaveText("Sen-Kam 20:00-02:30 WIB. Selesai di hari berikutnya.");
  await shot(page, "jadwal-ponsel");
  await clean(page);
  await box.getByLabel("Selesai").fill("20:00");
  await expect(save).toBeDisabled();
  await box.getByLabel("Selesai").fill("02:30");
  await save.click();
  await expect(toast(page)).toHaveText("Jadwal MM Hunter tersimpan.");
  expect(sent(mock, "PUT", /mm_hunter\/config$/).at(-1)!.body["config"]).toEqual({ filters: { activeHoursWib: ["Mon-Thu 20:00-02:30"] } });
  await box.getByRole("button", { name: "Tutup panel" }).click();
  await page.getByRole("button", { name: "Pengaturan MM Hunter" }).click();
  await expect(page.getByRole("dialog")).toContainText("Aktif Sen-Kam 20:00-02:30 WIB");
  await page.getByRole("dialog").getByRole("button", { name: "Tutup", exact: false }).first().click();

  await page.getByRole("button", { name: "Pengaturan AI Autopilot" }).click();
  await page.getByRole("button", { name: "Jadwal", exact: true }).click();
  const ai = page.getByRole("dialog", { name: "Jadwal AI Autopilot" });
  await ai.getByRole("switch", { name: "Pakai jadwal" }).click();
  await ai.getByRole("button", { name: "Simpan jadwal" }).click();
  await expect(toast(page)).toHaveText("Jadwal AI Autopilot tersimpan.");
  expect(sent(mock, "PUT", /autopilot\/config$/).at(-1)!.body).toEqual({
    scheduleEnabled: true,
    scheduleDays: [0, 1, 2, 3, 4],
    scheduleStartTime: "14:00",
    scheduleEndTime: "23:00",
    scheduleTimezone: "Asia/Jakarta",
  });
});

test("preset modal mengisi risiko, dan setiap batas bisa dimatikan sendiri", async ({ page, mock }) => {
  await open(page, 390, 844);
  await page.getByRole("button", { name: "Pengaturan Trend Runner" }).click();
  await page.getByRole("button", { name: "Lot dan risiko" }).click();
  const box = page.getByRole("dialog", { name: "Lot dan risiko Trend Runner" });
  await box.getByRole("button", { name: "$100" }).click();
  await expect(box.getByLabel("Risiko per trade", { exact: true })).toHaveValue("2,00");
  await box.getByRole("button", { name: "$20" }).click();
  await expect(box.getByLabel("Risiko per trade", { exact: true })).toHaveValue("1,00");
  await expect(box.getByLabel("Batas rugi harian bot", { exact: true })).toHaveValue("3,00");
  await shot(page, "preset-ponsel");
  for (const name of ["Batasi rugi harian", "Jeda setelah rugi beruntun", "Batasi entry per jam"]) await box.getByRole("switch", { name }).click();
  await expect(box.getByLabel("Batas rugi harian bot", { exact: true })).toHaveCount(0);
  await clean(page);
  await box.getByRole("button", { name: "Simpan lot dan risiko" }).click();
  const ask = page.getByRole("alertdialog");
  await ask.getByRole("checkbox").check();
  await ask.getByRole("button", { name: "Simpan" }).click();
  await expect(toast(page)).toHaveText("Lot dan risiko Trend Runner tersimpan.");
  expect(sent(mock, "PUT", /trend_runner\/config$/).at(-1)!.body["config"]).toEqual({
    risk: {
      capitalUsd: 20,
      riskPerTradeUsd: 1,
      maxDailyLossUsd: 3,
      enableDailyLossHalt: false,
      enableLossStreakCooldown: false,
      enableTradesPerHour: false,
    },
  });
  await box.getByRole("button", { name: "Lainnya" }).click();
  await box.getByLabel("Modal lainnya", { exact: true }).fill("250");
  await box.getByLabel("Modal lainnya", { exact: true }).blur();
  await expect(box.getByLabel("Risiko per trade", { exact: true })).toHaveValue("5,00");
});

test("batas akun bisa dimatikan satu per satu", async ({ page, mock }) => {
  await open(page, 1440, 900);
  await page.getByRole("button", { name: "Ubah batas akun" }).click();
  const box = page.getByRole("dialog", { name: "Batas risiko akun" });
  for (const name of ["Batasi rugi harian", "Batasi jumlah posisi", "Batasi spread"]) await box.getByRole("switch", { name }).click();
  await box.getByRole("button", { name: "Simpan batas akun" }).click();
  await expect(toast(page)).toHaveText("Batas risiko akun tersimpan.");
  expect(sent(mock, "PUT", /risk-limits$/).at(-1)!.body).toEqual({ maxDailyLossUsd: "0.00", disabledLimits: ["openPositions", "spread"] });
  await box.getByRole("switch", { name: "Batasi total lot" }).click();
  await expect(toast(page)).toHaveText("Batas total lot dimatikan.");
  expect(sent(mock, "PUT", /risk-limits$/).at(-1)!.body).toEqual({ disabledLimits: ["openPositions", "spread", "totalLots"] });
  await expect(box.getByLabel("Total lot terbuka maksimal", { exact: true })).toHaveCount(0);
  await box.getByRole("switch", { name: "Batasi jumlah posisi" }).click();
  await box.getByRole("button", { name: "Simpan batas akun" }).click();
  await expect.poll(() => sent(mock, "PUT", /risk-limits$/).at(-1)!.body).toEqual({ disabledLimits: ["spread", "totalLots"] });
  await shot(page, "batas-mati-desktop");
  await clean(page);
  await box.getByRole("button", { name: "Tutup panel" }).click();
  await expect(page.getByText("tanpa batas").first()).toBeVisible();
});

test("nama bot impor tampil di posisi, dan filter chart menghitungnya", async ({ page, mock }) => {
  seed(mock, ["Bot Satu"], 1);
  mock.edit((s) => {
    s.positions = s.positions.map((p) => (p.instrument === "XAUUSD" ? { ...p, botId: "custom_00000000", botName: "Bot Satu" } : p));
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(at("/terminal"));
  await expect(page.getByRole("button", { name: /Bot impor/ }).first()).toBeVisible();
  await expect(page.getByText("Bot Satu").first()).toBeVisible();
  await shot(page, "chart-bot-impor");
});

test("admin melihat PnL dan aturan bot milik pengguna lain, dan mengatur izin impornya", async ({ page, mock }) => {
  seed(mock, ["Bot Teman"], 1);
  mock.edit((s) => {
    s.users.find((u) => u.id === "u-2")!.bots = ["mm_hunter", "custom"];
    Object.assign(s.bots.find((b) => b.custom)!, { todayRealizedPnlUsd: 3.5, todayFloatingPnlUsd: -1.25, monthRealizedPnlUsd: 40 });
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(at("/pengguna"));
  const user = page.getByRole("region", { name: "Teman Satu", exact: true });
  await expect(user.getByRole("switch", { name: "Impor bot sendiri" })).toBeChecked();
  await user.getByRole("link", { name: "Lihat akun Teman Satu" }).click();
  const row = page.getByRole("group", { name: "Bot Teman" });
  await expect(row).toContainText("+$3,50");
  await expect(row).toContainText("-$1,25");
  await expect(row).toContainText("+$40,00");
  await row.getByRole("button", { name: "Aturan bot" }).click();
  await expect(row).toContainText("Buy bila EMA 20 di M15");
  await row.scrollIntoViewIfNeeded();
  await shot(page, "admin-pnl-bot");
});
