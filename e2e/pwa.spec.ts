import { AxeBuilder } from "@axe-core/playwright";
import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { at, url } from "./base";

/* Hanya berkas ini yang menyalakan service worker, jadi /v1 dijawab mock bersama tanpa page.route. */
test.use({ serviceWorkers: "allow" });
const home = (page: Page) => page.getByRole("heading", { name: "Beranda" });
const banner = (page: Page) => page.getByRole("status").filter({ hasText: "Versi baru tersedia." });
const open = async (page: Page, path = "") => {
  await page.goto(at(path));
  await page.waitForFunction(() => !!navigator.serviceWorker.controller);
};
const cached = (page: Page) =>
  page.evaluate(async () => {
    const out: { cache: string; path: string }[] = [];
    for (const k of await caches.keys())
      for (const r of await (await caches.open(k)).keys()) out.push({ cache: k, path: new URL(r.url).pathname });
    return out;
  });
/** Proxy uji menyajikan service worker berpenanda lain untuk browser yang membawa cookie ini. */
const deploy = (context: BrowserContext, version: string) =>
  context.addCookies([{ name: "uji_versi", value: version, url: "http://localhost:3100" }]);
const checkUpdate = (page: Page) =>
  page.evaluate(async () => void (await (await navigator.serviceWorker.getRegistration())!.update()));

/**
 * Chromium kadang melewatkan perintah offline untuk service worker yang baru menyala, sehingga halaman tetap diambil dari server.
 * Test baru lanjut setelah service worker sendiri tidak bisa menjangkau server.
 */
const goOffline = async (context: BrowserContext) => {
  const [worker] = context.serviceWorkers();
  await expect
    .poll(async () => {
      await context.setOffline(true);
      return worker!.evaluate(
        (path) =>
          fetch(path, { cache: "no-store" }).then(
            () => "tersambung",
            () => "offline",
          ),
        at("/login"),
      );
    })
    .toBe("offline");
};

test("syarat pemasangan Chromium terpenuhi dan semua ikon ada", async ({ page, context, request }) => {
  await open(page);
  const cdp = await context.newCDPSession(page);
  const { installabilityErrors } = await cdp.send("Page.getInstallabilityErrors");
  /* Jendela uji Playwright selalu berupa mode samaran, dan di sana pemasangan memang dimatikan. */
  expect(installabilityErrors.map((e) => e.errorId).filter((e) => e !== "in-incognito")).toEqual([]);
  const app = await cdp.send("Page.getAppManifest");
  expect(app.errors).toEqual([]);
  const m = JSON.parse(app.data!) as {
    icons: { src: string; sizes: string; purpose: string }[];
    shortcuts: { name: string; url: string }[];
    start_url: string;
    scope: string;
  };
  const abs = (p: string) => new URL(p, app.url).pathname;
  expect([abs(m.start_url), abs(m.scope)]).toEqual([`${at("/")}`, `${at("/")}`]);
  expect(m.icons.map((i) => `${i.sizes} ${i.purpose}`)).toEqual(["192x192 any", "512x512 any", "512x512 maskable"]);
  for (const path of [...m.icons.map((i) => abs(i.src)), at("/apple-touch-icon.png")]) {
    const r = await request.get(path);
    expect(r.headers()["content-type"], path).toBe("image/png");
    const png = await r.body();
    const size = m.icons.find((i) => abs(i.src) === path)?.sizes ?? "180x180";
    expect(`${png.readUInt32BE(16)}x${png.readUInt32BE(20)}`, path).toBe(size);
  }
  expect(m.shortcuts.map((s) => s.name)).toEqual(["Terminal", "Bot", "AI"]);
  for (const s of m.shortcuts) expect((await request.get(abs(s.url))).status()).toBe(200);
});

test("tidak ada /v1 dan halaman di Cache Storage, dan sw.js tidak disimpan perantara", async ({ page, request }) => {
  await open(page);
  await page.reload();
  for (const path of ["/pasar", "/terminal", "/bot", "/ai"]) {
    await page.goto(at(path));
    await page.waitForResponse((r) => r.url().includes("/v1/trading/"));
  }
  await expect.poll(async () => (await cached(page)).filter((c) => c.path.includes("/_next/static/")).length).toBeGreaterThan(5);
  const all = await cached(page);
  expect(all.every((c) => c.cache.startsWith("nyxtrade-aset-"))).toBe(true);
  const root = at("/");
  const allowed = new RegExp(`^${root}(_next/static/.+|offline\\.html|figtree\\.woff2|[a-z0-9-]+\\.png)$`);
  expect(all.filter((c) => !allowed.test(c.path))).toEqual([]);
  expect((await request.get(at("/sw.js"))).headers()["cache-control"]).toBe("no-cache");
});

test("halaman offline muncul, lalu Coba lagi kembali ke halaman yang sama", async ({ page, context }) => {
  await open(page, "/terminal");
  await goOffline(context);
  await page.goto(at("/terminal"));
  await expect(page.getByRole("heading", { name: "Anda sedang offline" })).toBeVisible();
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  expect((await page.getByRole("link", { name: "Coba lagi" }).boundingBox())!.height).toBeGreaterThanOrEqual(44);
  await context.setOffline(false);
  await page.getByRole("link", { name: "Coba lagi" }).click();
  await expect(page.getByRole("group", { name: "Order cepat" })).toBeVisible();
  await expect(page).toHaveURL(url("/terminal"));
});

test("offline saat aplikasi terbuka: aksi terkunci dan tidak ada yang dikirim setelah tersambung", async ({ page, context }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await open(page, "/terminal");
  const buy = page.getByRole("group", { name: "Order cepat" }).getByRole("button", { name: /^Buy/ });
  await expect(buy).toBeEnabled();
  await goOffline(context);
  await expect(buy).toBeDisabled();
  await buy.click({ force: true });
  const sent: string[] = [];
  page.on("request", (r) => r.method() !== "GET" && sent.push(new URL(r.url()).pathname));
  await context.setOffline(false);
  await expect(buy).toBeEnabled();
  expect(sent.filter((p) => !p.endsWith("/ws-ticket") && !p.includes("/auth/"))).toEqual([]);
});

test("versi baru menunggu persetujuan, dan Nanti tidak memuat ulang", async ({ page, context }) => {
  await open(page);
  await expect(home(page)).toBeVisible();
  await page.evaluate(() => void ((window as unknown as { tanda: number }).tanda = 1));
  const marked = () => page.evaluate(() => (window as unknown as { tanda?: number }).tanda === 1);
  await deploy(context, "versi2");
  await checkUpdate(page);
  await expect(banner(page)).toBeVisible();
  await banner(page).getByRole("button", { name: "Nanti" }).click();
  await expect(banner(page)).toBeHidden();
  expect(await marked()).toBe(true);

  await deploy(context, "versi3");
  await checkUpdate(page);
  await expect(banner(page)).toBeVisible();
  expect(await marked()).toBe(true);
  await banner(page).getByRole("button", { name: "Muat ulang" }).click();
  await page.waitForFunction(() => (window as unknown as { tanda?: number }).tanda === undefined);
  await expect(home(page)).toBeVisible();
  /* Cache versi lama sudah dihapus, cache aplikasi lain di origin yang sama tidak. */
  expect([...new Set((await cached(page)).map((c) => c.cache))]).toEqual(["nyxtrade-aset-versi3"]);
});

test("versi baru yang disetujui di satu tab tidak memuat ulang tab lain", async ({ page, context }) => {
  await open(page, "/terminal");
  await page.evaluate(() => void ((window as unknown as { tanda: number }).tanda = 1));
  await page.evaluate(() => caches.open("nyx-static-v3"));
  const other = await context.newPage();
  await open(other);
  await deploy(context, "versi2");
  await checkUpdate(other);
  await banner(other).getByRole("button", { name: "Muat ulang" }).click();
  await expect.poll(async () => page.evaluate(() => caches.keys())).toEqual(["nyx-static-v3", "nyxtrade-aset-versi2"]);
  await expect(banner(page)).toBeVisible();
  expect(await page.evaluate(() => (window as unknown as { tanda?: number }).tanda)).toBe(1);
});

test("halaman yang sudah memakai versi baru mengaktifkannya tanpa bertanya", async ({ page, context }) => {
  await deploy(context, "versi1");
  await open(page);
  await expect(banner(page)).toBeVisible();
  await context.clearCookies({ name: "uji_versi" });
  await checkUpdate(page);
  await expect
    .poll(async () => (await page.evaluate(() => caches.keys())).filter((k) => k === "nyxtrade-aset-versi1"))
    .toEqual([]);
  await expect(banner(page)).toBeHidden();
});

test("pulih setelah seluruh cache dihapus, dan tetap jalan tanpa service worker", async ({ page, context }) => {
  await open(page);
  const wipe = () => page.evaluate(async () => void (await Promise.all((await caches.keys()).map((k) => caches.delete(k)))));
  await wipe();
  await page.reload();
  await expect(home(page)).toBeVisible();
  await expect.poll(async () => (await cached(page)).some((c) => c.path.endsWith("/offline.html"))).toBe(true);

  await wipe();
  await goOffline(context);
  await page.goto(at("/terminal"));
  await expect(page.getByText("Anda sedang offline.")).toBeVisible();
  await context.setOffline(false);

  await page.goto(at());
  await page.evaluate(async () => void (await (await navigator.serviceWorker.getRegistration())!.unregister()));
  await page.reload();
  await expect(home(page)).toBeVisible();
});

test.describe("ajakan memasang", () => {
  test("hanya ada di menu akun, dan memakai dialog browser", async ({ page }) => {
    await open(page);
    await page.locator(".nx-profile-btn").click();
    await expect(page.getByRole("button", { name: "Keluar" })).toBeVisible();
    const button = page.getByRole("button", { name: "Pasang aplikasi" });
    await page.evaluate(() => {
      const w = window as unknown as { tampil: number };
      w.tampil = 0;
      window.dispatchEvent(
        Object.assign(new Event("beforeinstallprompt", { cancelable: true }), { prompt: async () => void w.tampil++ }),
      );
    });
    await button.click();
    expect(await page.evaluate(() => (window as unknown as { tampil: number }).tampil)).toBe(1);
    await expect(button).toBeHidden();
  });
  test("iPhone mendapat petunjuk manual", async ({ browser }) => {
    const context = await browser.newContext({
      baseURL: "http://localhost:3100",
      viewport: { width: 390, height: 844 },
      userAgent:
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 Version/18.5 Mobile/15E148 Safari/604.1",
    });
    const page = await context.newPage();
    await page.goto(at());
    await page.locator(".nx-profile-btn").click();
    await page.getByRole("button", { name: "Pasang aplikasi" }).click();
    const dialog = page.getByRole("dialog", { name: "Pasang aplikasi" });
    await expect(dialog).toContainText("Tambah ke Layar Utama");
    expect((await new AxeBuilder({ page }).include("[role=dialog]").analyze()).violations).toEqual([]);
    await context.close();
  });
});

test("kembali ke depan setelah lama di latar: terkunci dulu, lalu sambungan dan data baru", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await open(page, "/terminal");
  const buy = page.getByRole("group", { name: "Order cepat" }).getByRole("button", { name: /^Buy/ });
  await expect(buy).toBeEnabled();
  const ticket = page.waitForResponse((r) => r.url().endsWith("/v1/trading/ws-ticket"));
  const locked = await page.evaluate(async () => {
    const show = (v: string) => {
      Object.defineProperty(document, "visibilityState", { value: v, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
    };
    const real = Date.now;
    show("hidden");
    Date.now = () => real() + 6000;
    show("visible");
    Date.now = real;
    await new Promise((r) => requestAnimationFrame(() => r(null)));
    return document.querySelector<HTMLButtonElement>('[aria-label="Order cepat"] button')!.disabled;
  });
  expect(locked).toBe(true);
  await ticket;
  await expect(buy).toBeEnabled();
});
