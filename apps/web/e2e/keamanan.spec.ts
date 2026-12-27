import { expect, test, type Page } from "@playwright/test";
import { at } from "./base";
import { ownServer } from "./server";

const PAGES = ["/login", "/daftar", "/lupa-password", "/", "/pasar", "/terminal", "/bot", "/ai", "/akun", "/pengguna", "/tamu", "/tamu/xauusd"];
async function watch(page: Page) {
  const bad: string[] = [];
  await page.exposeFunction("langgar", (s: string) => void bad.push(s));
  await page.addInitScript(() =>
    document.addEventListener("securitypolicyviolation", (e) =>
      (window as unknown as { langgar: (s: string) => void }).langgar(
        `${e.effectiveDirective} ${e.blockedURI} ${e.sourceFile}:${e.lineNumber}`,
      ),
    ),
  );
  return bad;
}

test("setiap halaman punya CSP bernonce, header keamanan, dan tidak disimpan perantara", async ({ request }) => {
  const seen = new Set<string>();
  for (const p of [...PAGES, "/tidak-ada"]) {
    const res = await request.get(at(p));
    const h = res.headers();
    const nonce = /'nonce-([^']+)'/.exec(h["content-security-policy"] ?? "")?.[1];
    expect(nonce, p).toBeTruthy();
    seen.add(nonce!);
    const html = await res.text();
    for (const [tag] of html.matchAll(/<script\b[^>]*>/g)) expect(tag, p).toContain(`nonce="${nonce}"`);
    expect(h["cache-control"], p).toContain("no-store");
    expect(h, p).toMatchObject({
      "x-content-type-options": "nosniff",
      "x-frame-options": "DENY",
      "referrer-policy": "no-referrer",
      "cross-origin-opener-policy": "same-origin",
    });
    expect(h["strict-transport-security"], p).toBeTruthy();
    expect(h["x-powered-by"], p).toBeUndefined();
  }
  expect(seen.size).toBe(PAGES.length + 1);
  const offline = (await request.get(at("/offline.html"))).headers();
  expect(offline["content-security-policy"]).toContain("default-src 'none'");
  expect((await request.get(at("/sw.js"))).headers()["cache-control"]).toBe("no-cache");
});

for (const size of [
  [390, 844],
  [1440, 900],
] as const)
  test(`tidak ada yang diblokir CSP di semua layar, ${size[0]} px`, async ({ page }) => {
    const bad = await watch(page);
    const mock = await ownServer(page);
    await page.setViewportSize({ width: size[0], height: size[1] });
    for (const p of PAGES) {
      await page.goto(at(p));
      await page.waitForTimeout(400);
    }
    await page.goto(at("/"));
    await page.getByRole("button", { name: "Bagikan portfolio" }).click();
    await expect(page.locator(".nx-share img")).toBeVisible();
    const [file] = await Promise.all([
      page.waitForEvent("download"),
      page.getByRole("button", { name: "Simpan", exact: true }).click(),
    ]);
    expect(await file.failure()).toBeNull();
    expect(bad).toEqual([]);
    /* Pastikan pengawasnya bekerja: skrip sisipan memang ditolak. */
    await page.evaluate(() => {
      const s = document.createElement("div");
      s.innerHTML = "<img src=x onerror='window.kena=1'>";
      document.body.append(s);
    });
    await expect.poll(() => bad.length).toBeGreaterThan(0);
    expect(await page.evaluate(() => (window as unknown as { kena?: number }).kena)).toBeUndefined();
    await mock.close();
  });

test("pindah layar tetap bisa saat offline", async ({ page, context }) => {
  const mock = await ownServer(page);
  await page.goto(at("/"));
  await page.waitForLoadState("networkidle").catch(() => undefined);
  await page.waitForTimeout(1500);
  await context.setOffline(true);
  const nav = page.getByRole("navigation").first();
  for (const name of ["Pasar", "Terminal", "Bot", "AI", "Beranda"]) {
    await nav.getByRole("link", { name, exact: true }).click();
    await expect(nav.getByRole("link", { name, exact: true })).toHaveAttribute("aria-current", "page");
  }
  await expect(page.locator(".ly-alert")).toContainText("offline");
  await context.setOffline(false);
  await mock.close();
});
