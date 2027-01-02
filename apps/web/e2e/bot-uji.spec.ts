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
const open = async (page: Page) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(at("/bot"));
  await page.getByRole("button", { name: "Pengaturan MM Hunter" }).click();
};
const sent = (m: MockServer, method: string, path: RegExp) => m.calls().filter((c) => c.method === method && path.test(c.path));
const shot = (page: Page, name: string) =>
  process.env["GALERI_OUT"] ? page.screenshot({ path: `${process.env["GALERI_OUT"]}/${name}.png` }) : Promise.resolve();
const clean = async (page: Page) => expect((await new AxeBuilder({ page }).include("[role=dialog]").analyze()).violations.map((v) => v.id)).toEqual([]);

test("jeda berita bisa diatur menitnya dan dimatikan", async ({ page, mock }) => {
  await open(page);
  await page.getByRole("button", { name: "Jeda berita" }).click();
  const box = page.getByRole("dialog", { name: "Jeda berita MM Hunter" });
  const save = box.getByRole("button", { name: "Simpan jeda berita" });
  await expect(box.getByRole("switch", { name: "Jeda saat berita besar" })).toBeChecked();
  await expect(save).toBeDisabled();
  await box.getByLabel("Mulai sebelum rilis", { exact: true }).fill("30");
  await shot(page, "jeda-berita");
  await clean(page);
  await save.click();
  await expect(page.locator(".ly-toast")).toHaveText("Jeda berita MM Hunter tersimpan.");
  await box.getByRole("switch", { name: "Jeda saat berita besar" }).click();
  await expect(box).toContainText("Bot tetap membuka posisi saat berita rilis.");
  await save.click();
  await expect.poll(() => sent(mock, "PUT", /mm_hunter\/config$/).map((c) => c.body["config"])).toEqual([
    { filters: { pauseOnNews: true, newsMinutesBefore: 30, newsMinutesAfter: 10 } },
    { filters: { pauseOnNews: false, newsMinutesBefore: 30, newsMinutesAfter: 10 } },
  ]);
});

test("uji data lampau berjalan di server, bisa dibatalkan, dan hasilnya terbaca tanpa satu pun order", async ({ page, mock }) => {
  mock.edit((s) => (s.replayStep = 0));
  await open(page);
  await page.getByRole("button", { name: "Uji di data lampau" }).click();
  const box = page.getByRole("dialog", { name: "Uji data lampau MM Hunter" });
  await box.getByRole("radio", { name: "14 hari" }).click();
  await box.getByRole("button", { name: "Mulai uji" }).click();
  await expect(box.getByRole("status")).toContainText("0%");
  expect(sent(mock, "POST", /replay$/).at(-1)!.body).toEqual({ instrument: "XAUUSD", days: 14 });
  await shot(page, "uji-berjalan");
  await box.getByRole("button", { name: "Batalkan uji" }).click();
  await expect(box.getByRole("button", { name: "Mulai uji" })).toBeEnabled();
  expect(sent(mock, "DELETE", /replay$/)).toHaveLength(1);

  mock.edit((s) => (s.replayStep = 0.6));
  await box.getByRole("button", { name: "Mulai uji" }).click();
  const result = box.getByRole("group", { name: "Hasil uji" });
  await expect(result).toContainText("+$2,00", { timeout: 10_000 });
  await expect(result).toContainText("50%");
  await expect(result).toContainText("Jumlah trade masih sedikit");
  await expect(result.getByRole("list", { name: "PnL per hari" }).getByRole("listitem")).toHaveCount(3);
  await expect(result.getByRole("group", { name: "Biaya" })).toContainText("baru 2 dari 5 trade");
  await expect(result.getByRole("group", { name: "Biaya" })).toContainText("1 trade melewati pergantian hari");
  await expect(result.getByRole("group", { name: "Dua periode" })).toContainText("belum punya cukup trade");
  await expect(result.getByRole("group", { name: "Dibanding trade sungguhan" })).toContainText("lebih buruk dari uji");
  await result.getByRole("button", { name: "Tampilkan 8 trade" }).click();
  await expect(result.getByText("Ditutup bot")).toHaveCount(1);
  await box.getByText("Yang tidak ikut dihitung").click();
  await expect(box).toContainText("Exness tidak memberi spread masa lalu");
  await box.getByText("Untung bersih").scrollIntoViewIfNeeded();
  await shot(page, "uji-hasil");
  await clean(page);
  await expect(box.getByText("Bandingkan dengan uji sebelumnya")).toHaveCount(0);
  await box.getByRole("radio", { name: "7 hari" }).click();
  await box.getByRole("button", { name: "Mulai uji" }).click();
  await box.getByText("Bandingkan dengan uji sebelumnya (1)").click({ timeout: 10_000 });
  await expect(box.getByRole("list", { name: "Uji tersimpan" }).getByRole("listitem")).toHaveText([/XAUUSD, 7 hari \(terakhir\)/, /XAUUSD, 14 hari.*revisi 1/]);
  await clean(page);
  expect(sent(mock, "POST", /positions|orders|start$/)).toHaveLength(0);
});

test("rapor sinyal dihitung di server dan menandai sampel yang sedikit", async ({ page, mock }) => {
  for (const [width, height] of [[390, 844], [1440, 900]] as const) {
    mock.edit((s) => {
      s.report = { ...s.report, running: null, reports: [] };
      s.replayStep = 0;
    });
    await page.setViewportSize({ width, height });
    await page.goto(at("/bot"));
    await page.getByRole("link", { name: "Lihat hasilnya" }).click();
    await expect(page.getByRole("heading", { level: 1, name: "Rapor sinyal" })).toBeVisible();
    await expect(page.getByText("Belum ada rapor untuk XAUUSD.")).toBeVisible();
    await page.getByRole("button", { name: "Hitung rapor" }).click();
    await expect(page.getByRole("status").filter({ hasText: "XAUUSD:" })).toContainText("0%");
    expect(sent(mock, "POST", /signal-report$/).at(-1)!.body).toEqual({ instrument: "XAUUSD", days: 30 });
    mock.edit((s) => (s.replayStep = 0.6));
    const entry = page.getByRole("region", { name: "Rekomendasi Entry" });
    await expect(entry).toContainText("Baru 4 dari minimal 20, belum bisa menjadi pegangan", { timeout: 10_000 });
    const patterns = page.getByRole("region", { name: "Pola candle A dan A+" });
    await expect(patterns).toContainText("Rugi setelah biaya");
    await expect(patterns.getByRole("group", { name: "Dua periode" })).toContainText("mungkin hanya cocok dengan masa lalu");
    await expect(patterns.getByRole("list", { name: "Grade" }).getByRole("listitem")).toHaveText([/Di bawah A/, /Grade A/, /Grade A\+.*sedikit/]);
    const wide = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    expect(wide).toBeLessThanOrEqual(0);
    await shot(page, `rapor-${width}`);
    expect((await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze()).violations.map((v) => v.id)).toEqual([]);
  }
  expect(sent(mock, "POST", /positions|orders|start$/)).toHaveLength(0);
});

test("uji tanpa entry menyebut alasannya", async ({ page, mock }) => {
  mock.edit((s) => {
    s.replay = {
      ...s.replay,
      result: {
        botId: "mm_hunter",
        instrument: "XAUUSD",
        days: 7,
        trades: 0,
        skipReasonBreakdown: { BLOCKED_HOSTILE_REGIME: 750, BLOCKED_SESSION: 250 },
      },
    };
  });
  await open(page);
  await page.getByRole("button", { name: "Uji di data lampau" }).click();
  const why = page.getByRole("group", { name: "Alasan tidak ada entry" });
  await expect(why.getByRole("listitem")).toHaveText([
    "Kondisi market tidak cocok untuk bot: 750 menit (75%)",
    "Di luar jam aktif bot: 250 menit (25%)",
  ]);
  await clean(page);
});

test("JSON bot disalin untuk dibagikan, sama persis dengan yang tersimpan", async ({ page, context, mock }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  mock.edit((s) => {
    const b = sample.customBot({ ...sample.EXAMPLE, nama: "Bot Satu" }, "00000001");
    s.custom.push(b);
    s.bots.push(sample.bot(b.botId, { botName: b.botName, custom: true, enabled: false, status: "OFF" }));
  });
  await page.goto(at("/bot"));
  await page.getByRole("region", { name: "Bot buatan sendiri" }).getByRole("button", { name: /Bot Satu/ }).click();
  await page.getByRole("button", { name: "Salin JSON" }).click();
  await expect(page.locator(".ly-toast")).toContainText("JSON disalin");
  expect(JSON.parse(await page.evaluate(() => navigator.clipboard.readText()))).toEqual({ ...sample.EXAMPLE, nama: "Bot Satu" });
});
