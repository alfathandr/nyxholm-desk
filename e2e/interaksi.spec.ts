import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

const base = "http://127.0.0.1:4400";
const preview = (n: string) => `${base}/components/${n}/preview.html`;

test.describe("PriceChart", () => {
  test("digeser, diperbesar, dan order dibuka dari garisnya", async ({ page }) => {
    await page.setViewportSize({ width: 960, height: 1200 });
    await page.goto(preview("PriceChart"));
    const chart = page.locator(".nx-chartbox").first();
    const box = (await chart.locator(".nx-chart").boundingBox())!;
    const latest = chart.getByRole("button", { name: "Ke harga terbaru" });
    const marker = chart.getByText("MM", { exact: true }).first();
    await expect(marker).toBeVisible();

    await chart.getByRole("button", { name: "Perbesar" }).click();
    await chart.getByRole("button", { name: "Perbesar" }).click();
    await expect(latest).toBeHidden();
    await page.mouse.move(box.x + 200, box.y + 200);
    await page.mouse.down();
    await page.mouse.move(box.x + 500, box.y + 200, { steps: 6 });
    await page.mouse.up();
    await expect(latest).toBeVisible();
    await latest.click();
    await expect(latest).toBeHidden();

    /* Garis entry MM Hunter: klik di kanvas, bukan di labelnya. */
    const tag = chart.getByRole("button", { name: "Buka rencana order MM Hunter" });
    const price = chart.locator("svg text", { hasText: "4.461,40" });
    const y = (await price.boundingBox())!;
    await page.mouse.click(box.x + box.width - 240, y.y + y.height / 2);
    await expect(chart.getByRole("button", { name: "Tutup rencana order MM Hunter" })).toBeVisible();
    await expect(chart.getByText("Trailing")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(tag).toBeVisible();
  });

  test("roda mouse menggulir halaman, dan Ctrl memperbesar chart", async ({ page }) => {
    await page.setViewportSize({ width: 960, height: 500 });
    await page.goto(preview("PriceChart"));
    const fit = page.getByRole("button", { name: "Tampilkan grafik utuh" }).first();
    await expect(fit).toHaveAttribute("aria-pressed", "true");
    await page.mouse.move(400, 250);
    await page.mouse.wheel(0, 120);
    await expect.poll(() => page.evaluate(() => scrollY)).toBeGreaterThan(0);
    await expect(fit).toHaveAttribute("aria-pressed", "true");
    await page.keyboard.down("Control");
    await page.mouse.wheel(0, -120);
    await page.keyboard.up("Control");
    await expect(fit).toHaveAttribute("aria-pressed", "false");
  });

  test("cubit di layar sentuh memperbesar chart", async ({ browser }) => {
    const context = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
    const page = await context.newPage();
    await page.goto(preview("PriceChart"));
    const fit = page.getByRole("button", { name: "Tampilkan grafik utuh" }).first();
    await fit.click();
    await expect(fit).toHaveAttribute("aria-pressed", "true");
    const cdp = await context.newCDPSession(page);
    const box = (await page.locator(".nx-chart").first().boundingBox())!;
    const touch = (type: "touchStart" | "touchMove" | "touchEnd", gap: number) =>
      cdp.send("Input.dispatchTouchEvent", {
        type,
        touchPoints:
          type === "touchEnd"
            ? []
            : [
                { x: box.x + 130 - gap, y: box.y + 200, id: 0 },
                { x: box.x + 130 + gap, y: box.y + 200, id: 1 },
              ],
      });
    await touch("touchStart", 20);
    for (const g of [30, 45, 60, 80]) await touch("touchMove", g);
    await touch("touchEnd", 0);
    await expect(fit).toHaveAttribute("aria-pressed", "false");
    await context.close();
  });
});

test.describe("AiDrawer", () => {
  test("ditarik ke atas lalu ditutup dengan Esc", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(preview("AiDrawer"));
    const peek = page.getByRole("button", { name: "Buka chat dan keputusan AI" });
    const sheet = page.locator(".nx-drawer");
    const open = (await peek.getAttribute("aria-expanded")) === "true";
    if (open) await sheet.getByRole("button", { name: "Tutup panel AI" }).click();
    await expect(sheet).toHaveAttribute("aria-hidden", "true");
    const b = (await peek.boundingBox())!;
    await page.mouse.move(b.x + 100, b.y + 10);
    await page.mouse.down();
    await page.mouse.move(b.x + 100, b.y - 200, { steps: 6 });
    await page.mouse.up();
    await expect(sheet).toHaveAttribute("aria-hidden", "false");
    await sheet.getByRole("button", { name: "Tutup panel AI" }).focus();
    await page.keyboard.press("Escape");
    await expect(sheet).toHaveAttribute("aria-hidden", "true");
  });
});

for (const theme of ["dark", "light", "exness"])
  test(`axe, semua komponen di tema ${theme}`, async ({ page }) => {
    test.setTimeout(120_000);
    await page.setViewportSize({ width: 960, height: 900 });
    const { readdir } = await import("node:fs/promises");
    const names = (await readdir("docs/desain/design-system/components")).filter((n) => !n.includes(".") && n !== "src");
    const found: string[] = [];
    for (const n of names) {
      await page.goto(preview(n));
      await page.evaluate((t) => (document.documentElement.dataset["theme"] = t), theme);
      const r = await new AxeBuilder({ page })
        .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
        .disableRules(["document-title"])
        .analyze();
      for (const v of r.violations) found.push(`${n}: ${v.id} ${v.nodes.map((x) => x.target.join(" ")).join(" | ")}`);
    }
    expect(found).toEqual([]);
  });
