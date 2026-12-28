import { expect, test, type Page } from "@playwright/test";
import { at } from "./base";

/* Polling bisa masih diproses handler saat test selesai. */
test.afterEach(({ page }) => page.unrouteAll({ behavior: "wait" }));

/** Angka sebesar akun live yang ramai, supaya kolom yang pas-pasan ketahuan. */
type Row = Record<string, unknown>;
const HEAVY: Record<string, (b: { items: Row[]; accounts: Row[] }) => void> = {
  positions: (b) =>
    b.items.forEach((p, i) =>
      Object.assign(p, {
        mode: "real",
        volume: i ? "12.50" : "120.35",
        floatingPnl: i ? "-13345.52" : "108240.00",
        ...(i ? { openPrice: "106828.50", currentPrice: "107420.50", stopLoss: "107900.00", takeProfit: "102200.00" } : {}),
      }),
    ),
  history: (b) => b.items.forEach((t, i) => Object.assign(t, { netPnl: i % 2 ? "-13345.52" : "108240.75", volume: "120.35" })),
  account: (b) => Object.assign(b, { balance: "1284573.72", equity: "1271228.20", floatingPnl: "-13345.52" }),
  accounts: (b) => b.accounts.forEach((a) => (a.alias = "Exness Raw Spread Utama Pribadi")),
  "python-bots": (b) =>
    b.items.forEach((x) =>
      Object.assign(x, { todayRealizedPnlUsd: -13345.52, activeInstruments: ["XAUUSD", "BTCUSD", "ETHUSD", "EURUSD"] }),
    ),
};
const heavyBoard = (page: Page) =>
  page.route("**/v1/public/trading/board", async (r) => {
    const res = await r.fetch().catch(() => null);
    if (!res) return r.abort().catch(() => undefined);
    const b = (await res.json()) as { positions: Row[]; trades: Row[] };
    b.positions.forEach((p, i) => Object.assign(p, { volume: i ? "12.50" : "120.35", pnlUsd: i ? "-13345.52" : "108240.00" }));
    b.trades.forEach((t, i) => Object.assign(t, { volume: "120.35", pnlUsd: i % 2 ? "-13345.52" : "108240.75" }));
    await r.fulfill({ response: res, json: b });
  });
const heavy = async (page: Page) => {
  for (const [path, change] of Object.entries(HEAVY))
    await page.route(
      (u) => u.pathname === `/v1/trading/${path}`,
      async (r) => {
        /* Halaman bisa berpindah sebelum jawabannya dibaca. */
        const res = await r.fetch().catch(() => null);
        const body = (await res?.json().catch(() => null)) as Parameters<typeof change>[0] | null;
        if (!res || !body) return r.abort().catch(() => undefined);
        change(body);
        await r.fulfill({ response: res, json: body });
      },
    );
};

/** Teks dan kontrol yang melewati tepi kartunya, dan teks, ikon, atau tombol yang saling menimpa. Isi yang bisa digulir dilewati. */
const messy = (page: Page) =>
  page.evaluate(() => {
    const cards =
      ".nx-card,.nx-irow,.nx-itab,.nx-hero-chip,.nx-period,.nx-bot-kpi,.nx-facts,.nx-botrow,.nx-profile-opt,.nx-tablewrap,.ly-chart";
    const box = [...document.querySelectorAll("[role=dialog]")].pop() ?? document.body;
    const shown = (e: Element) => e.checkVisibility({ visibilityProperty: true }) && !e.closest(".nx-sr,[inert]");
    const clipped = (e: Element, stop: Element) => {
      for (let p: Element | null = e; p && p !== stop; p = p.parentElement)
        if (getComputedStyle(p).overflowX !== "visible") return true;
      return false;
    };
    const found = new Set<string>();
    for (const card of box.querySelectorAll(cards)) {
      if (!shown(card)) continue;
      const c = card.getBoundingClientRect();
      const items: { t: string; b: DOMRect; e: Element }[] = [];
      const check = (e: Element, t: string, b: DOMRect) => {
        if (b.width <= 1 || clipped(e, card)) return false;
        if (b.left < c.left - 0.6 || b.right > c.right + 0.6 || b.top < c.top - 0.6 || b.bottom > c.bottom + 0.6)
          found.add(`${card.className}: "${t}" keluar kartu`);
        return true;
      };
      const walk = document.createTreeWalker(card, NodeFilter.SHOW_TEXT);
      for (let n = walk.nextNode(); n; n = walk.nextNode()) {
        const [e, t] = [n.parentElement!, n.nodeValue!.trim()];
        if (!t || !shown(e) || e.closest("svg,.nx-chartbox")) continue;
        const r = document.createRange();
        r.selectNodeContents(n);
        for (const b of r.getClientRects()) if (check(e, t, b)) items.push({ t, b, e });
      }
      for (const e of card.querySelectorAll("button,input,svg")) {
        if (!shown(e) || e.closest(".nx-chartbox")) continue;
        const [t, b] = [e.getAttribute("aria-label") ?? (e.textContent || "ikon"), e.getBoundingClientRect()];
        if (check(e.parentElement!, t, b)) items.push({ t, b, e });
      }
      items.forEach((a, i) =>
        items.slice(i + 1).forEach((b) => {
          /* Isi sebuah tombol memang berada di atas tombolnya. */
          if (a.e !== b.e && (a.e.contains(b.e) || b.e.contains(a.e))) return;
          const x = Math.min(a.b.right, b.b.right) - Math.max(a.b.left, b.b.left);
          const y = Math.min(a.b.bottom, b.b.bottom) - Math.max(a.b.top, b.b.top);
          if (x > 1.5 && y > 5) found.add(`${card.className}: "${a.t}" menimpa "${b.t}"`);
        }),
      );
    }
    return [...found];
  });

for (const [w, h] of [
  [320, 640],
  [390, 844],
  [844, 390],
  [768, 1024],
  [1024, 768],
  [1280, 800],
] as const)
  test(`isi kartu tetap di dalam kartunya pada angka besar, ${w} px`, async ({ page }) => {
    await page.setViewportSize({ width: w, height: h });
    await heavy(page);
    await heavyBoard(page);
    for (const path of ["", "/pasar", "/terminal", "/bot", "/ai", "/akun", "/pengguna", "/tamu", "/tamu/btcusd"]) {
      await page.goto(at(path));
      await expect(page.locator(".nx-card, .nx-irow, .nx-feed").first()).toBeVisible();
      await expect(page.locator(".nx-sk")).toHaveCount(0);
      expect(await messy(page), path || "/").toEqual([]);
      if (path !== "/bot") continue;
      await page
        .getByRole("button", { name: /^Pengaturan MM Hunter/ })
        .first()
        .click();
      expect(await messy(page), "pengaturan bot").toEqual([]);
    }
  });

for (const [w, h] of [
  [390, 844],
  [1024, 768],
  [1440, 900],
] as const)
  test(`kerangka tampil selama data dimuat, tanpa angka palsu dan tanpa meluber, ${w} px`, async ({ page }) => {
    await page.setViewportSize({ width: w, height: h });
    let release = () => {};
    const gate = new Promise<void>((done) => (release = done));
    await page.route("**/v1/trading/**", async (r) => {
      await gate;
      await r.continue();
    });
    for (const path of ["", "/pasar", "/terminal", "/bot", "/ai"]) {
      await page.goto(at(path));
      await expect(page.locator(".nx-sk").first()).toBeVisible();
      await expect(page.getByRole("status").filter({ hasText: "Memuat" }).first()).toBeAttached();
      expect((await page.locator(".nx-sk-box").allTextContents()).join(" ")).not.toMatch(/\d/);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
      expect(await messy(page), path || "/").toEqual([]);
    }
    release();
    await expect(page.locator(".nx-sk")).toHaveCount(0);
  });

test("ponsel mendatar: chart tidak tertutup panel order", async ({ page }) => {
  await page.setViewportSize({ width: 844, height: 390 });
  await page.goto(at("/terminal"));
  await expect(page.locator(".ly-chart canvas").first()).toBeVisible();
  const chart = (await page.locator(".ly-chart").boundingBox())!;
  const order = (await page.getByRole("group", { name: "Order cepat" }).boundingBox())!;
  expect(chart.x + chart.width).toBeLessThanOrEqual(order.x);
  expect(order.y + order.height).toBeLessThanOrEqual(390);
});

for (const slow of ["python-bots", "chart-activity"])
  test(`tabel posisi dirapatkan lagi saat ${slow} datang setelah barisnya tampil`, async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 800 });
    await heavy(page);
    let release = () => {};
    const gate = new Promise<void>((done) => (release = done));
    await page.route(new RegExp(slow), async (r) => {
      await gate;
      await r.fallback();
    });
    await page.goto(at(""));
    await expect(page.locator(".nx-tablewrap tbody tr").first()).toBeVisible();
    const late = page.waitForResponse(new RegExp(slow));
    release();
    await late;
    await expect.poll(() => messy(page)).toEqual([]);
    /* Muat karena dirapatkan, bukan karena datanya belum sampai ke layar. */
    await expect(page.locator(".nx-tablewrap").first()).toHaveAttribute("data-fit", "2");
  });
