import { mkdir, readFile, writeFile } from "node:fs/promises";
import AxeBuilder from "@axe-core/playwright";
import { expect, test as base, type Page } from "@playwright/test";
import type { MockServer } from "../tests/mock/server";
import { at } from "./base";
import { ownServer } from "./server";

/** Folder untuk menyimpan gambar jadi, bila ingin dilihat. */
const OUT = process.env["BAGIKAN_OUT"];
const SCREENS = {
  mobile: [390, 844],
  tablet: [834, 1112],
  desktop: [1440, 900],
} as const;
type Screen = keyof typeof SCREENS;

interface Spy {
  texts: string[];
  shared: { name: string; type: string; size: number }[];
  copied: number;
}
type W = Window & { spy: Spy };
const test = base.extend<{ mock: MockServer }>({
  mock: async ({ page }, give) => {
    /* Teks yang dicetak ke kanvas dicatat, jadi isi gambar bisa diperiksa. */
    await page.addInitScript(() => {
      const spy: Spy = { texts: [], shared: [], copied: 0 };
      (window as unknown as W).spy = spy;
      const [draw, size] = [
        CanvasRenderingContext2D.prototype.fillText,
        HTMLCanvasElement.prototype.getContext,
      ];
      HTMLCanvasElement.prototype.getContext = function (
        this: HTMLCanvasElement,
        ...a: unknown[]
      ) {
        if (this.width === 1080) spy.texts = [];
        return (size as (...x: unknown[]) => unknown).apply(this, a);
      } as typeof size;
      CanvasRenderingContext2D.prototype.fillText = function (t, ...a) {
        if (this.canvas.width === 1080) spy.texts.push(t);
        return draw.call(this, t, ...a);
      };
      /* Tanpa menu berbagi dan tanpa clipboard, kecuali test menyalakannya. */
      Object.defineProperty(navigator, "canShare", {
        value: undefined,
        configurable: true,
      });
      Object.defineProperty(navigator, "clipboard", {
        value: undefined,
        configurable: true,
      });
    });
    const mock = await ownServer(page);
    await give(mock);
    await mock.close();
  },
});

const open = async (page: Page, path: string, screen: Screen) => {
  const [width, height] = SCREENS[screen];
  await page.setViewportSize({ width, height });
  await page.goto(at(path));
};
const texts = (page: Page) =>
  page.evaluate(() => (window as unknown as W).spy.texts.join(" | "));
const ready = (page: Page) =>
  expect(page.locator(".nx-share img")).toBeVisible();
async function png(page: Page, button: string, name: string) {
  const [file] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: button, exact: true }).click(),
  ]);
  const data = await readFile(await file.path());
  expect(data.subarray(1, 4).toString()).toBe("PNG");
  if (OUT) {
    await mkdir(OUT, { recursive: true });
    await writeFile(`${OUT}/${name}.png`, data);
  }
  return {
    name: file.suggestedFilename(),
    size: [data.readUInt32BE(16), data.readUInt32BE(20)],
  };
}
/** Saldo, ekuitas, dan nama akun yang ada di data mock. */
const PRIVATE = /10\.184|10184|Ekuitas|\$|\blot\b|MT5|Exness|Raw/;

for (const screen of Object.keys(SCREENS) as Screen[])
  for (const mode of ["real", "demo_sim"] as const)
    test(`portfolio menjadi PNG, ${screen}, akun ${mode}`, async ({
      page,
      mock,
    }) => {
      mock.edit((s) => void (s.mode = mode));
      await open(page, "/", screen);
      await page.getByRole("button", { name: "Bagikan portfolio" }).click();
      const box = page.getByRole("dialog", { name: "Bagikan portfolio" });
      await ready(page);
      await box
        .getByRole("radio", { name: "Bulan ini" })
        .or(box.getByRole("button", { name: "Bulan ini" }))
        .first()
        .click();
      await expect.poll(() => texts(page)).toContain("PnL bulan ini");
      const plain = await texts(page);
      expect(plain).not.toMatch(PRIVATE);
      expect(plain).toContain(mode === "real" ? "Live" : "Demo Sim");
      expect(plain).not.toContain(mode === "real" ? "Demo Sim" : "Live");
      expect(await png(page, "Simpan", `portfolio-${screen}-${mode}`)).toEqual({
        name: "nyxholm-bulan-ini-post.png",
        size: [1080, 1350],
      });
      await expect(page.locator(".ly-toast")).toHaveText(
        "Gambar dikirim ke unduhan.",
      );
      if (mode === "real") {
        const axe = await new AxeBuilder({ page })
          .include("[role=dialog]")
          .analyze();
        expect(
          axe.violations.map((v) => `${v.id}: ${v.nodes[0]?.html}`),
        ).toEqual([]);
        if (OUT) await page.screenshot({ path: `${OUT}/layar-${screen}.png` });
      }

      await box.getByText("Story 9:16").click();
      await box.getByText("Tampilkan nominal").click();
      await expect.poll(() => texts(page)).toContain("Ekuitas $");
      /* Tanpa menu berbagi dan clipboard, tombol Bagikan mengunduh gambarnya. */
      expect(
        await png(page, "Bagikan", `portfolio-${screen}-${mode}-story`),
      ).toEqual({
        name: "nyxholm-bulan-ini-story.png",
        size: [1080, 1920],
      });
      await box.getByRole("button", { name: "Tutup panel" }).click();
      await expect(box).toBeHidden();
    });

test("posisi berjalan di mobile lewat menu berbagi", async ({ page, mock }) => {
  mock.edit((s) => void (s.mode = "real"));
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "canShare", { value: () => true });
    Object.defineProperty(navigator, "share", {
      value: async ({ files }: { files: File[] }) => {
        for (const f of files)
          (window as unknown as W).spy.shared.push({
            name: f.name,
            type: f.type,
            size: f.size,
          });
      },
    });
  });
  await open(page, "/", "mobile");
  await page.getByRole("button", { name: "Bagikan XAUUSD" }).click();
  await ready(page);
  const plain = await texts(page);
  expect(plain).toContain("+0,41R");
  expect(plain).toContain("Berjalan");
  expect(plain).toContain("MM Hunter");
  expect(plain).not.toMatch(PRIVATE);
  expect(plain).not.toContain("Stop Loss");
  await png(page, "Simpan", "posisi");
  await page.getByText("Tampilkan SL dan TP").click();
  await expect.poll(() => texts(page)).toContain("Stop Loss | 4.471,20");
  await page.getByRole("button", { name: "Bagikan", exact: true }).click();
  await expect
    .poll(() => page.evaluate(() => (window as unknown as W).spy.shared))
    .toEqual([
      {
        name: "nyxholm-xauusd-buy-post.png",
        type: "image/png",
        size: expect.any(Number),
      },
    ]);
  await png(page, "Simpan", "posisi-level");
  expect(
    mock
      .calls()
      .filter((c) => c.method !== "GET" && !/ws-ticket|auth/.test(c.path)),
  ).toEqual([]);
});

test("gambar disalin ke clipboard bila menu berbagi tidak ada", async ({
  page,
  mock,
}) => {
  void mock;
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: {
        write: async (i: unknown[]) =>
          void ((window as unknown as W).spy.copied += i.length),
      },
    });
  });
  await open(page, "/", "desktop");
  await page.getByRole("button", { name: "Bagikan BTCUSD" }).click();
  await ready(page);
  await page.getByRole("button", { name: "Bagikan", exact: true }).click();
  await expect(page.locator(".ly-toast")).toHaveText(
    "Gambar disalin. Tempel di aplikasi chat.",
  );
  expect(await page.evaluate(() => (window as unknown as W).spy.copied)).toBe(
    1,
  );
});

test("tombol yang ditekan saat gambar masih dibuat tetap dijalankan, dengan pilihan terbaru", async ({ page, mock }) => {
  void mock;
  await page.addInitScript(() => {
    const make = HTMLCanvasElement.prototype.toBlob;
    HTMLCanvasElement.prototype.toBlob = function (cb, ...a) {
      setTimeout(() => make.call(this, cb, ...a), 600);
    };
  });
  await open(page, "/", "mobile");
  await page.getByRole("button", { name: "Bagikan portfolio" }).click();
  await ready(page);
  await page.waitForTimeout(800);
  await page.getByText("Story 9:16").click();
  expect(await png(page, "Simpan", "ditunggu")).toEqual({ name: "nyxholm-hari-ini-story.png", size: [1080, 1920] });
});

test("trade selesai: bot Python membawa R, AI memakai perubahan harga", async ({
  page,
  mock,
}) => {
  mock.edit((s) => void (s.mode = "real"));
  await open(page, "/terminal", "mobile");
  await page.getByText("Riwayat", { exact: true }).click();
  const share = page.getByRole("button", { name: /^Bagikan order XAUUSD/ });
  await share.nth(1).click();
  await ready(page);
  let t = await texts(page);
  expect(t).toContain("-1,00R");
  expect(t).toContain("Ditutup di SL");
  expect(t).toContain("Live");
  await png(page, "Simpan", "trade-rugi");
  await page.getByRole("button", { name: "Tutup panel" }).click();

  await share.first().click();
  await ready(page);
  t = await texts(page);
  expect(t).toContain("+0,30%");
  expect(t).toContain("perubahan harga dari entry");
  expect(t).not.toContain("| - |");
  await expect(page.getByText("Tampilkan SL dan TP")).toHaveCount(0);
  await png(page, "Simpan", "trade-ai");
});

test("setoran, pembuat tidak diketahui, dan enam pembuat tetap muat", async ({
  page,
  mock,
}) => {
  mock.edit((s) => {
    const one = s.history[0]!;
    const now = new Date().toISOString();
    s.history = [
      ...s.history,
      {
        ...one,
        id: "m1",
        positionId: "m1",
        botId: "manual",
        botName: "Manual",
        positionOrigin: "MANUAL",
        timestamp: now,
      },
      {
        ...one,
        id: "u1",
        positionId: "u1",
        botId: null,
        botName: null,
        positionOrigin: null,
        timestamp: now,
      },
      {
        ...one,
        id: "b1",
        positionId: null,
        kind: "balance",
        netPnl: "500.00",
        timestamp: now,
      },
    ];
  });
  await open(page, "/", "desktop");
  await page.getByRole("button", { name: "Bagikan portfolio" }).click();
  await ready(page);
  await page.getByRole("dialog").getByText("7 hari").click();
  await expect.poll(() => texts(page)).toContain("Persen tidak tersedia");
  await expect(page.getByText(/Persen tidak bisa dihitung/)).toBeVisible();
  expect(await texts(page)).toContain("Pembuat tidak diketahui");
  await png(page, "Simpan", "setoran");
});

test("bar gagal dimuat dan saat offline, gambar tetap terbentuk", async ({
  page,
  mock,
}) => {
  void mock;
  await open(page, "/", "mobile");
  await expect(
    page.getByRole("button", { name: "Bagikan XAUUSD" }),
  ).toBeVisible();
  await page.route("**/watch-chart?*count=500*", (r) =>
    r.fulfill({ status: 502, body: "" }),
  );
  await page.getByRole("button", { name: "Bagikan XAUUSD" }).click();
  await ready(page);
  await page.getByRole("button", { name: "Tutup panel" }).click();
  await page.context().setOffline(true);
  await page.getByRole("button", { name: "Bagikan BTCUSD" }).click();
  await ready(page);
  await png(page, "Simpan", "offline");
});
