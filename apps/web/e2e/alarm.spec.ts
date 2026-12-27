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
  await page.goto(at("/terminal"));
};
const sent = (m: MockServer, method: string, path: RegExp) => m.calls().filter((c) => c.method === method && path.test(c.path));
const shot = (page: Page, name: string) =>
  process.env["GALERI_OUT"] ? page.screenshot({ path: `${process.env["GALERI_OUT"]}/${name}.png` }) : Promise.resolve();
const clean = async (page: Page) =>
  expect((await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze()).violations.map((v) => v.id)).toEqual([]);
const alarm = (price: number, over = {}) => ({
  id: "a-1",
  instrument: "XAUUSD",
  price: price.toFixed(2),
  direction: "above" as const,
  createdAt: new Date().toISOString(),
  triggeredAt: null,
  triggeredPrice: null,
  ...over,
});
const GOLD = sample.MARKET.XAUUSD.last;

test("alarm dipasang dari panel, digeser di chart, lalu dihapus", async ({ page, mock }) => {
  await open(page, 1440, 900);
  await page.getByRole("button", { name: "Alarm harga" }).click();
  const box = page.getByRole("region", { name: "Alarm harga" });
  await box.getByLabel("Harga alarm", { exact: true }).fill((GOLD + 3).toFixed(2));
  await box.getByRole("button", { name: "Pasang alarm" }).click();
  await expect(box).toContainText("Saat harga naik ke sini");
  expect(sent(mock, "POST", /alarms$/).map((c) => c.body)).toEqual([{ instrument: "XAUUSD", price: (GOLD + 3).toFixed(2) }]);
  const grip = page.getByRole("slider", { name: /^Alarm / });
  await expect(grip).toBeVisible();
  await shot(page, "alarm-desktop");
  await clean(page);

  const from = (await grip.boundingBox())!;
  const [x, y] = [from.x + from.width / 2, from.y + from.height / 2];
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x, y + 3);
  await page.mouse.up();
  expect(sent(mock, "PUT", /alarms\//)).toHaveLength(0);
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x, y + 60, { steps: 5 });
  await page.mouse.up();
  await expect.poll(() => sent(mock, "PUT", /alarms\//).length).toBe(1);
  expect(Number(sent(mock, "PUT", /alarms\//)[0]!.body["price"])).toBeLessThan(GOLD + 3);

  await grip.press("ArrowUp");
  await grip.press("Enter");
  await expect.poll(() => sent(mock, "PUT", /alarms\//).length).toBe(2);
  await page.locator(".nx-lvl").getByRole("button", { name: /^Hapus alarm/ }).click();
  await expect(grip).toHaveCount(0);
  expect(sent(mock, "DELETE", /alarms\//)).toHaveLength(1);
  /* Memasang alarm tidak pernah mengirim order. */
  expect(sent(mock, "POST", /positions|orders/)).toHaveLength(0);
});

test("alarm yang berbunyi dan margin yang menipis muncul di layar, satu kali", async ({ page, mock }) => {
  mock.edit((s) => (s.alarms = { items: [alarm(GOLD + 3)], marginLevelPct: 150 }));
  await open(page, 390, 844);
  await expect(page.getByRole("slider", { name: /^Alarm / })).toBeVisible();
  await page.waitForTimeout(500);
  const notes = page.locator(".nx-alert");
  await expect(notes).toHaveCount(0);
  mock.edit((s) => (s.alarms.items = [alarm(GOLD + 3, { triggeredAt: new Date().toISOString(), triggeredPrice: (GOLD + 3.1).toFixed(2) })]));
  await expect(notes).toHaveCount(1, { timeout: 8000 });
  await expect(notes).toContainText("XAUUSD: alarm");
  await shot(page, "alarm-berbunyi");
  await expect(page.getByRole("slider", { name: /^Alarm / })).toHaveCount(0);

  mock.edit((s) => (s.alarms.marginLevelPct = 10_000_000));
  await expect(notes.filter({ hasText: "Margin menipis" })).toHaveCount(1, { timeout: 8000 });
});

test("batas peringatan margin bisa diubah dan dimatikan, dan terkunci saat offline", async ({ page, context, mock }) => {
  await open(page, 390, 844);
  await page.getByRole("button", { name: "Alarm harga" }).click();
  const box = page.getByRole("region", { name: "Peringatan margin" });
  await box.getByLabel("Batas level margin", { exact: true }).fill("200");
  await box.getByRole("button", { name: "Simpan peringatan" }).click();
  await expect(page.locator(".ly-toast")).toContainText("200%");
  await box.getByRole("switch", { name: "Beri tahu saat margin menipis" }).click();
  await box.getByRole("button", { name: "Simpan peringatan" }).click();
  await expect.poll(() => sent(mock, "PUT", /alarms\/margin$/).map((c) => c.body)).toEqual([{ levelPct: 200 }, { levelPct: null }]);
  await expect(box).toContainText("Mati.");
  await shot(page, "alarm-ponsel");
  await clean(page);
  await context.setOffline(true);
  await expect(page.getByRole("button", { name: "Pasang alarm" })).toBeDisabled();
  await expect(box.getByRole("switch")).toBeDisabled();
  await context.setOffline(false);
});

test("margin tinggi terlihat di chart, tiket, dan syarat instrumen", async ({ page, mock }) => {
  const hour = 3600_000;
  mock.edit((s) => {
    s.highMargin = [{ startsAt: new Date(Date.now() - hour).toISOString(), endsAt: new Date(Date.now() + hour).toISOString(), leverage: 200 }];
  });
  await open(page, 1440, 900);
  await expect(page.locator(".nx-hmr")).toHaveText(/^Margin tinggi sampai .* WIB, leverage 1:200$/);
  /* Di ponsel teksnya tetap utuh dan tidak keluar dari chart, juga jadwal terpanjang. */
  await page.setViewportSize({ width: 360, height: 740 });
  const label = page.locator(".nx-hmr");
  const whole = () => label.evaluate((e) => e.scrollWidth <= e.clientWidth && e.getBoundingClientRect().right <= innerWidth);
  await expect.poll(whole).toBe(true);
  await shot(page, "margin-ponsel");
  mock.edit((s) => (s.highMargin = [{ startsAt: new Date(Date.now() + hour).toISOString(), endsAt: new Date(Date.now() + 3 * hour).toISOString(), leverage: 200 }]));
  await page.reload();
  await expect(label).toHaveText(/^Margin tinggi .* WIB sampai .* WIB, leverage 1:200$/);
  expect(await whole()).toBe(true);
  await shot(page, "margin-ponsel-nanti");
  mock.edit((s) => (s.highMargin = [{ startsAt: new Date(Date.now() - hour).toISOString(), endsAt: new Date(Date.now() + hour).toISOString(), leverage: 200 }]));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.reload();
  await expect(label).toHaveText(/leverage 1:200$/);
  await page.getByRole("radio", { name: "Order", exact: true }).first().click();
  const ticket = page.getByRole("region", { name: "Order XAUUSD" });
  await expect(ticket).toContainText("Order baru butuh margin lebih besar.");
  await shot(page, "margin-tinggi");
  await clean(page);
  await ticket.getByRole("button", { name: "Syarat XAUUSD" }).click();
  await expect(page.getByRole("dialog")).toContainText("leverage 1:200");
});

test("lot dihitung dari risiko dan jarak Stop Loss, tanpa mengubah lot order cepat", async ({ page, mock }) => {
  await open(page, 390, 844);
  await page.getByRole("button", { name: "Order lengkap" }).click();
  const ticket = page.getByRole("region", { name: "Order XAUUSD" });
  const lot = ticket.getByLabel("Lot", { exact: true });
  await expect(lot).toHaveValue("0,01");
  await ticket.getByRole("switch", { name: "Hitung lot dari risiko" }).click();
  /* Jarak bawaan XAUUSD 8,00, jadi 0,01 lot berisiko 8 USD dan 5 USD tidak cukup. */
  const go = ticket.getByRole("button", { name: /^Buy .* lot XAUUSD$/ });
  await expect(go).toBeDisabled();
  await expect(ticket).toContainText("Lot terkecil di jarak SL ini berisiko $8,00");
  await ticket.getByLabel("Risiko bila kena SL", { exact: true }).fill("50");
  await expect(lot).toHaveValue("0,06");
  await expect(lot).toBeDisabled();
  await expect(ticket).toContainText("-$48,00");
  await shot(page, "kalkulator-lot");
  await ticket.getByRole("switch", { name: "Pasang SL" }).click();
  await expect(ticket).toContainText("Pasang SL dulu");
  await ticket.getByRole("switch", { name: "Pasang SL" }).click();
  await go.click();
  await expect.poll(() => sent(mock, "POST", /positions$/).length).toBe(1);
  expect(sent(mock, "POST", /positions$/)[0]!.body).toMatchObject({ volume: "0.06" });
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator(".nx-quick, .ly-dock").getByLabel(/^Lot/).first()).toHaveValue("0,01");
});
