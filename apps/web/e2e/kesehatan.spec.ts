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
const card = (page: Page, name: string) => page.getByRole("region", { name, exact: true });
const value = (page: Page, name: string, label: string) => card(page, name).locator("dl > div").filter({ has: page.getByText(label, { exact: true }) }).locator("dd");

test("kesehatan server: memori, cadangan, dan tiap engine, tanpa mengarang yang tidak dilaporkan", async ({ page, mock }) => {
  await page.goto(at());
  await page.locator(".nx-profile-btn").click();
  await page.getByRole("button", { name: "Kesehatan server", exact: true }).click();
  await expect(value(page, "Server", "Memori tersedia")).toHaveText("1,4 GB");
  await expect(value(page, "Cadangan database", "Umur")).toHaveText("8 jam");
  await expect(value(page, "Engine Pemilik, Utama", "Exness")).toHaveText("Tersambung");
  await expect(value(page, "Engine Pemilik, Utama", "Sambung ulang")).toHaveText("3 kali");
  const other = "Engine Teman Satu, Akun demo dengan nama yang panjang";
  await expect(value(page, other, "Harga terakhir")).toHaveText("-");
  await expect(value(page, other, "Menyala ulang")).toHaveText("4 kali");
  await expect(page.locator("main").getByRole("status")).toHaveCount(0);

  mock.edit((s) => {
    s.health.backup = { finishedAt: new Date(Date.now() - 40 * 3_600_000).toISOString(), bytes: 1 };
    s.health.memoryAvailableBytes = 100 * 1024 ** 2;
  });
  await page.reload();
  await expect(card(page, "Cadangan database").getByRole("status")).toContainText("lebih dari 26 jam");
  await expect(card(page, "Server").getByRole("status")).toContainText("tidak cukup");

  mock.edit((s) => {
    s.health.backup = null;
    s.health.supervisorReporting = false;
    s.health.memoryAvailableBytes = s.health.maxEngineBytes = null;
    s.health.engines = s.health.engines.map((e) => ({ ...e, state: "unknown", feed: null }));
  });
  await page.reload();
  await expect(card(page, "Cadangan database").getByRole("status")).toHaveText("Belum ada cadangan yang tercatat.");
  await expect(card(page, "Server").getByRole("status")).toContainText("tidak melapor");
  await expect(value(page, "Server", "Memori tersedia")).toHaveText("-");
  await expect(value(page, "Engine Pemilik, Utama", "Menyala ulang")).toHaveText("-");
});

for (const theme of ["dark", "light", "exness"])
  test(`kesehatan server rapi dan lolos axe di tema ${theme}`, async ({ page, mock }) => {
    mock.edit((s) => (s.health.supervisorReporting = false));
    for (const [w, h] of [[360, 800], [834, 1194], [1440, 900]] as const) {
      await page.setViewportSize({ width: w, height: h });
      await page.goto(at("/kesehatan"));
      await page.evaluate((t) => (document.documentElement.dataset["theme"] = t), theme);
      await expect(card(page, "Server")).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
      const r = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
      expect(r.violations.map((v) => `${v.id} ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
      const out = process.env["GALERI_OUT"];
      if (out) await page.screenshot({ path: `${out}/kesehatan-${theme}-${w}.png`, fullPage: true });
    }
  });
