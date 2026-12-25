import { mkdir, readdir, writeFile } from "node:fs/promises";
import { expect, test, type Page } from "@playwright/test";

/** Membandingkan setiap komponen dengan desain aslinya, piksel demi piksel, di tiga tema dan dua lebar. */
const THEMES = ["dark", "light", "exness"] as const;
const WIDTHS = [390, 960] as const;
/**
 * Candle digambar kanvas, bukan SVG, jadi tepinya sedikit berbeda. Angka sumbu harga sengaja dibulatkan, sehingga angka dan garis
 * bantunya tidak di tempat yang sama dengan desain.
 */
const LIMIT: Record<string, number> = { PriceChart: 0.03, ChartFullscreen: 0.03 };
const OUT = process.env["GALERI_OUT"];

const base = "http://127.0.0.1:4400";

test.describe.configure({ mode: "parallel", timeout: 180_000 });

async function shot(page: Page, url: string, theme: string) {
  await page.goto(url);
  await page.evaluate((t) => {
    /* Warna candle naik sengaja berbeda dari desain (biru), jadi disamakan dulu di kedua sisi. */
    document.documentElement.style.setProperty("--chart-candle-up", "#5aa2ff");
    document.documentElement.dataset["theme"] = t;
  }, theme);
  await page.evaluate(() => document.fonts.ready);
  await page.waitForTimeout(url.includes("Share") ? 500 : 120);
  return page.screenshot({ fullPage: true, animations: "disabled" });
}

/** Bagian piksel yang berbeda jelas (jumlah selisih RGB lebih dari 60), dan gambar berdampingan. */
async function compare(page: Page, a: Buffer, b: Buffer) {
  return page.evaluate(
    async ([x, y]) => {
      const load = async (d: string) => {
        const i = new Image();
        i.src = `data:image/png;base64,${d}`;
        await i.decode();
        return i;
      };
      const [p, q] = [await load(x!), await load(y!)];
      const w = Math.max(p.width, q.width);
      const h = Math.max(p.height, q.height);
      const px = (i: HTMLImageElement) => {
        const c = new OffscreenCanvas(w, h).getContext("2d")!;
        c.drawImage(i, 0, 0);
        return c.getImageData(0, 0, w, h).data;
      };
      const [m, n] = [px(p), px(q)];
      let diff = 0;
      for (let i = 0; i < m.length; i += 4)
        if (Math.abs(m[i]! - n[i]!) + Math.abs(m[i + 1]! - n[i + 1]!) + Math.abs(m[i + 2]! - n[i + 2]!) > 60) diff++;
      const c = document.createElement("canvas");
      c.width = w * 2 + 16;
      c.height = h;
      const g = c.getContext("2d")!;
      g.fillStyle = "#888";
      g.fillRect(0, 0, c.width, h);
      g.drawImage(p, 0, 0);
      g.drawImage(q, w + 16, 0);
      return { ratio: diff / (w * h), size: [p.width, p.height, q.width, q.height], sheet: c.toDataURL("image/png").slice(22) };
    },
    [a.toString("base64"), b.toString("base64")],
  );
}

for (const theme of THEMES)
  for (const width of WIDTHS)
    test(`komponen sama dengan desain, ${theme} ${width}px`, async ({ page, context }) => {
      const errors: string[] = [];
      page.on("pageerror", (e) => errors.push(e.message));
      page.on("console", (m) => {
        if (m.type() === "error" && !m.text().includes("404")) errors.push(m.text());
      });
      const lab = await context.newPage();
      const names = (await readdir("docs/desain/design-system/components", { withFileTypes: true }))
        .filter((d) => d.isDirectory() && d.name !== "src")
        .map((d) => d.name);
      expect(names.length).toBeGreaterThan(45);
      if (OUT) await mkdir(OUT, { recursive: true });
      await page.setViewportSize({ width, height: 700 });
      const bad: string[] = [];
      for (const name of names) {
        const a = await shot(page, `${base}/asli/components/${name}/preview.html`, theme);
        const b = await shot(page, `${base}/components/${name}/preview.html`, theme);
        const r = await compare(lab, a, b);
        const ok = r.ratio <= (LIMIT[name] ?? 0.0005) && r.size[1] === r.size[3];
        if (!ok) bad.push(`${name}: ${(r.ratio * 100).toFixed(2)}% ${r.size.join("/")}`);
        if (OUT && (!ok || LIMIT[name])) await writeFile(`${OUT}/${name}-${theme}-${width}.png`, Buffer.from(r.sheet, "base64"));
      }
      expect(bad).toEqual([]);
      expect(errors).toEqual([]);
    });
