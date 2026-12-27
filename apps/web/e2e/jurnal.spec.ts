import { readFile } from "node:fs/promises";
import AxeBuilder from "@axe-core/playwright";
import { expect, test as base, type Page } from "@playwright/test";
import { dayOf, lastMonth } from "../tests/mock/journal";
import type { MockServer } from "../tests/mock/server";
import { dayText, monthText } from "../src/lib/desk/journal";
import { at } from "./base";
import { ownServer } from "./server";

const test = base.extend<{ mock: MockServer }>({
  mock: async ({ page }, give) => {
    const mock = await ownServer(page);
    await give(mock);
    await mock.close();
  },
});
const SIZES = [
  [390, 844],
  [834, 1112],
  [1024, 768],
  [1440, 900],
] as const;
const date = (d: number) => dayOf(new Date(lastMonth(d, 12)).toISOString());
const open = async (page: Page, [width, height]: readonly [number, number], path = "/jurnal") => {
  await page.setViewportSize({ width, height });
  await page.goto(at(path));
};
const shot = (page: Page, name: string) =>
  process.env["GALERI_OUT"] ? page.screenshot({ path: `${process.env["GALERI_OUT"]}/${name}.png` }) : Promise.resolve();
const clean = async (page: Page) => expect((await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze()).violations).toEqual([]);
const sent = (m: MockServer, path: RegExp) => m.calls().filter((c) => c.method === "PUT" && path.test(c.path));
const summary = (page: Page) => page.getByRole("region", { name: "Ringkasan jurnal" });
const past = async (page: Page) => {
  await page.getByRole("button", { name: "Bulan sebelumnya" }).click();
  await expect(summary(page)).toContainText(monthText(date(5).slice(0, 7)));
};

for (const size of SIZES)
  test(`jurnal terbaca dan tidak melebar, ${size[0]} px`, async ({ page, mock }) => {
    void mock;
    await open(page, size);
    await expect(page.getByRole("region", { name: "Yang terlihat dari trade ini" })).toContainText("Baru 1 trade");
    await past(page);
    await expect(summary(page)).toContainText("5 trade: 4 menang, 1 kalah");
    await expect(page.getByRole("region", { name: "Yang terlihat dari trade ini" })).toContainText("win rate harus di atas 48%");
    await summary(page).getByRole("button", { name: "Apa arti angka ini?" }).click();
    await expect(summary(page)).toContainText("Total untung dibagi total rugi");
    await shot(page, `jurnal-${size[0]}`);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
    await clean(page);
    const row = page.getByRole("button", { name: /XAUUSD.*0,01.*-\$8,00/ });
    await row.scrollIntoViewIfNeeded();
    await shot(page, `jurnal-daftar-${size[0]}`);
    await row.click();
    const box = page.getByRole("dialog", { name: "Detail trade" });
    await expect(box).toContainText("Ditutup manual di 4.452,00 setelah 3 jam 20 mnt. Hasil bersih -$8,00, atau -1,60R.");
    await expect(box).toContainText("Stop Loss 4.455,00 menjadi 4.448,00");
    await expect(box).toContainText("Sempat untung minimal 1R, lalu berakhir rugi");
    await shot(page, `jurnal-detail-${size[0]}`);
    await clean(page);
  });

test("catatan, nilai, dan tag tersimpan bersama trade-nya", async ({ page, mock }) => {
  await open(page, SIZES[0]);
  await past(page);
  await page.getByRole("button", { name: /BTCUSD/ }).click();
  const box = page.getByRole("dialog", { name: "Detail trade" });
  await expect(box).toContainText("Stop Loss awal tidak tercatat");
  const save = box.getByRole("button", { name: "Simpan catatan" });
  await expect(save).toBeDisabled();
  await box.getByRole("button", { name: "Rapi", exact: true }).click();
  await box.getByRole("button", { name: "Sesuai rencana" }).click();
  await box.getByLabel("Tag baru").fill("Range harian");
  await box.getByLabel("Catatan", { exact: true }).fill("Keluar tepat di target.");
  await save.click();
  await expect(box.getByRole("status")).toHaveText("Catatan disimpan.");
  expect(sent(mock, /journal\/7005$/).map((c) => c.body)).toEqual([
    { note: "Keluar tepat di target.", rating: 4, tags: ["Sesuai rencana", "Range harian"] },
  ]);
  await box.getByRole("button", { name: "Tutup detail trade" }).click();
  await expect(page.getByRole("button", { name: /BTCUSD/ })).toContainText("Sesuai rencana, Range harian");
  await page.getByLabel("Tag", { exact: true }).selectOption("Range harian");
  await expect(summary(page)).toContainText("1 trade: 1 menang, 0 kalah");
});

test("satu hari di kalender: trade dan catatan hari itu saja", async ({ page, mock }) => {
  await open(page, SIZES[3]);
  await past(page);
  const cal = page.getByRole("region", { name: "Kalender hasil" });
  await cal.getByRole("button", { name: `${dayText(date(5))}, +$10,00 dari 1 trade, ada catatan` }).click();
  await expect(summary(page)).toContainText("1 trade: 1 menang, 0 kalah");
  const day = page.getByRole("region", { name: "Catatan hari" });
  await expect(day.getByLabel("Catatan hari ini")).toHaveValue("Pasar tenang, ikut rencana.");
  await day.getByLabel("Catatan hari ini").fill("Dua kali sabar.");
  await day.getByRole("button", { name: "Simpan catatan hari" }).click();
  await expect(day.getByRole("status")).toHaveText("Catatan disimpan.");
  expect(sent(mock, /journal\/days\//).map((c) => [c.path.split("/").pop(), c.body])).toEqual([[date(5), { note: "Dua kali sabar." }]]);
  await day.getByRole("button", { name: "Tampilkan semua" }).click();
  await expect(summary(page)).toContainText("5 trade");
});

test("saringan, kelompok, dan unduhan CSV mengikuti rentang yang dipilih", async ({ page, mock }) => {
  void mock;
  await open(page, SIZES[3]);
  await page.getByRole("radio", { name: "Semua" }).click();
  await expect(summary(page)).toContainText("6 trade: 5 menang, 1 kalah");
  await expect(page.getByRole("region", { name: "Kalender hasil" })).toHaveCount(0);
  const groups = page.getByRole("region", { name: "Hasil per kelompok" });
  await expect(groups).toContainText("MM Hunter");
  await groups.getByRole("button", { name: "Sesi" }).click();
  await expect(groups).toContainText("New York");
  await page.getByLabel("Hasil", { exact: true }).selectOption("loss");
  await expect(summary(page)).toContainText("1 trade: 0 menang, 1 kalah");
  const file = page.waitForEvent("download");
  await page.getByRole("button", { name: "Unduh CSV" }).click();
  const text = await readFile(await (await file).path(), "utf8");
  expect(text.trim().split("\r\n")).toHaveLength(2);
  expect(text).toContain("Masuk karena takut ketinggalan.");
});

test("saat offline jurnal tetap terbaca tetapi catatan tidak bisa disimpan", async ({ page, context, mock }) => {
  await open(page, SIZES[0]);
  await past(page);
  await page.getByRole("button", { name: /BTCUSD/ }).click();
  const box = page.getByRole("dialog", { name: "Detail trade" });
  await box.getByLabel("Catatan", { exact: true }).fill("Tidak boleh terkirim");
  await context.setOffline(true);
  await expect(box.getByRole("button", { name: "Simpan catatan" })).toBeDisabled();
  await expect(box).toContainText("Perubahan dikunci");
  expect(sent(mock, /journal/)).toEqual([]);
});

test("pengguna biasa membuka jurnalnya dari bilah bawah, admin membaca jurnal pengguna tanpa bisa mengubah", async ({ page, mock }) => {
  mock.edit((s) => void Object.assign(s.user, { role: "user", bots: [] }));
  await open(page, SIZES[0], "/");
  await page.getByRole("navigation", { name: "Navigasi utama" }).getByRole("link", { name: "Jurnal" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Jurnal" })).toBeVisible();
  await expect(page.getByText("Admin aplikasi juga bisa membaca jurnal ini.")).toBeVisible();
  let id = "";
  mock.edit((s) => {
    Object.assign(s.user, { role: "admin" });
    id = s.trading[0]!.userId;
  });
  await open(page, SIZES[3], `/pengguna/${id}`);
  await page.getByRole("link", { name: "Buka jurnal" }).click();
  await past(page);
  await shot(page, "jurnal-admin");
  await page.getByRole("button", { name: /XAUUSD.*-\$8,00/ }).click();
  const box = page.getByRole("dialog", { name: "Detail trade" });
  await expect(box).toContainText("Masuk karena takut ketinggalan.");
  await expect(box.getByRole("textbox")).toHaveCount(0);
  await expect(box.getByRole("button", { name: "Simpan catatan" })).toHaveCount(0);
  expect(mock.calls().filter((c) => c.path.includes("journal") && c.method !== "GET")).toEqual([]);
});
