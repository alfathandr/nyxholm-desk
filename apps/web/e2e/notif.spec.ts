import { expect, test, type Page } from "@playwright/test";
import { at } from "./base";
import { lampOn } from "./lampu";

/* Polling bisa masih diproses handler saat test selesai. */
test.afterEach(({ page }) => page.unrouteAll({ behavior: "wait" }));

interface Bar {
  time: number;
  open: string;
  high: string;
  low: string;
  close: string;
  volume: string;
}
/** Bentuk candle dalam satuan 0,1% dari harga: buka, tertinggi, terendah, tutup. */
type Shape = [number, number, number, number];
const FLAT: Shape = [0, 1, -1, 0];
const HAMMER: Shape = [0, 0.4, -3, 0.3];
const STEPS = {
  wait: [HAMMER, [0.3, 0.4, 0, 0.1]],
  fail: [HAMMER, [0.3, 0.4, -1, -0.5], [-0.5, 0, -0.6, 0]],
  ok: [HAMMER, [0.3, 2, 0.2, 2], [2, 2.1, 0, 0]],
  lama: [HAMMER, [0.3, 2, 0.2, 2], ...Array.from({ length: 49 }, (): Shape => [1, 2.1, 0, 1]), [1, 1, 0, 0]],
  tp: [HAMMER, [0.3, 2, 0.2, 2], [2, 16, 0, 1], [1, 1, 0, 0]],
} satisfies Record<string, Shape[]>;
type Step = keyof typeof STEPS;

/** Candle dari mock diganti dengan urutan yang pasti: Hammer Buy, lalu hasilnya. Harga yang berjalan tetap dari mock. */
async function script(page: Page, pattern: RegExp) {
  let step: Step = "wait";
  await page.route(pattern, async (route) => {
    const res = await route.fetch();
    const body = (await res.json()) as {
      items: Bar[];
      structures: Record<string, unknown>;
      quote?: { bid: string };
    };
    const bars = body.items;
    const last = bars.at(-1)!;
    const digits = last.close.split(".")[1]!.length;
    const [base, slot] = [Number(body.quote?.bid ?? last.close), Number(last.time)];
    const shapes: Shape[] = [...Array.from({ length: 60 }, () => FLAT), ...STEPS[step]];
    body.items = shapes.map((s, i) => {
      const [open, high, low, close] = s.map((v) => (base * (1 + v / 1000)).toFixed(digits)) as [string, string, string, string];
      return { time: slot + (i - 61) * 300, open, high, low, close, volume: "10" };
    });
    body.structures = { ...body.structures, patternMarkers: [], fvgs: [], liquidityZones: [] };
    await route.fulfill({ response: res, json: body });
  });
  return (s: Step) => {
    step = s;
  };
}
test.setTimeout(60_000);
const OWNER = /\/v1\/trading\/candles\?/;
const GUEST = /\/v1\/public\/trading\/chart\?/;
const alert = (page: Page) => page.locator(".nx-alert");
/** Suara dicatat, karena browser test tidak bisa didengar. */
const listen = (page: Page) =>
  page.addInitScript(() => {
    const w = window as unknown as { heard: number[] };
    w.heard = [];
    const start = OscillatorNode.prototype.start;
    OscillatorNode.prototype.start = function (at) {
      w.heard.push(Math.round(this.frequency.value));
      start.call(this, at);
    };
  });
const heard = (page: Page) => page.evaluate(() => (window as unknown as { heard: number[] }).heard);
const start = async (page: Page, path: string, pattern: RegExp, w = 1440, h = 900) => {
  await page.setViewportSize({ width: w, height: h });
  await page.clock.install();
  await listen(page);
  const to = await script(page, pattern);
  await page.goto(at(path));
  await expect(page.locator(".ly-chart canvas").first()).toBeVisible();
  /** Waktu dimajukan sampai notifikasinya muncul, atau 40 detik bila tidak ada. */
  return async (s: Step, text?: string) => {
    to(s);
    for (let i = 0; i < 10; i++) {
      if (text && (await alert(page).filter({ hasText: text }).count())) return;
      await page.clock.runFor(4000);
      await page.waitForTimeout(100);
    }
  };
};
const mark = (page: Page) => page.getByRole("button", { name: /^Hammer Buy/ });

for (const [who, path, pattern] of [
  ["pemilik", "/terminal", OWNER],
  ["tamu", "/tamu/xauusd", GUEST],
] as const)
  test(`lonceng pola menunggu, lalu konfirmasi dan TP diberitahukan dengan suaranya, ${who}`, async ({ page }) => {
    const go = await start(page, path, pattern);
    await expect(mark(page)).toHaveAccessibleName(/menunggu konfirmasi/);
    await mark(page).hover();
    await page.getByRole("button", { name: "Beri tahu saya" }).click();
    await expect(page.getByRole("button", { name: "Matikan notifikasi pola" })).toBeVisible();
    expect(await heard(page)).toEqual([]);

    await go("ok", "terkonfirmasi");
    await expect(alert(page)).toContainText("XAUUSD M5: Hammer Buy terkonfirmasi");
    await expect(alert(page)).toContainText(/Entry [\d.,]+ · SL [\d.,]+ · TP [\d.,]+/);
    expect(await heard(page)).toEqual([659, 988]);

    await go("tp", "kena TP");
    await expect(alert(page).last()).toContainText("XAUUSD M5: kena TP");
    await expect(alert(page).last()).toContainText("Tutup posisi bila masih terbuka.");
    expect((await heard(page)).slice(2)).toEqual([1047, 1319, 1568, 3136]);
    const kept = await page.evaluate(
      (k) => JSON.parse(localStorage.getItem(k)!) as { watch: object },
      `nyxtrade.${who === "tamu" ? "tamu." : ""}notif`,
    );
    expect(kept.watch).toEqual({});
  });

test("setup batal memakai suara Loss dan tidak disebut kena SL", async ({ page }) => {
  const go = await start(page, "/tamu/xauusd", GUEST);
  await mark(page).click();
  await page.getByRole("button", { name: "Beri tahu saya" }).click();
  await go("fail", "batal");
  await expect(alert(page)).toContainText("setup batal");
  await expect(alert(page)).not.toContainText("SL");
  expect(await heard(page)).toEqual([392, 262]);
});

test("tanpa menyalakan lonceng tidak ada notifikasi, dan pilihan tamu tidak dikirim ke server", async ({ page, browser }) => {
  const sent: string[] = [];
  page.on("request", (r) => r.method() !== "GET" && sent.push(r.url()));
  const go = await start(page, "/tamu/xauusd", GUEST);
  const other = await (await browser.newContext()).newPage();
  const goOther = await start(other, "/tamu/xauusd", GUEST);
  await mark(page).click();
  await page.getByRole("button", { name: "Beri tahu saya" }).click();
  await Promise.all([go("ok", "terkonfirmasi"), goOther("ok")]);
  await expect(alert(page)).toHaveCount(1);
  await expect(alert(other)).toHaveCount(0);
  expect(sent).toEqual([]);
  await other.context().close();
});

test("notifikasi semua pola tetap berjalan di halaman lain, dan suaranya bisa dimatikan", async ({ page }) => {
  const go = await start(page, "/terminal", OWNER);
  await page.getByRole("button", { name: "Pengaturan chart" }).click();
  await page.getByRole("switch", { name: /Beri tahu semua pola/ }).click();
  await page.getByRole("switch", { name: /Suara notifikasi/ }).click();
  await go("wait");
  await page.getByRole("link", { name: "Beranda" }).click();
  await expect(page.locator(".ly-chart")).toHaveCount(0);
  await go("ok", "terkonfirmasi");
  await expect(alert(page)).toContainText("Hammer Buy terkonfirmasi");
  expect(await heard(page)).toEqual([]);
});

for (const [w, h] of [
  [360, 740],
  [820, 1180],
  [1440, 900],
] as const)
  test(`pola terkonfirmasi membuka kotak SL, BE, dan TP tanpa mengirim order, ${w} px`, async ({ page }) => {
    const sent: string[] = [];
    page.on("request", (r) => r.method() !== "GET" && !/backtest|auth|ws-ticket/.test(r.url()) && sent.push(r.url()));
    const go = await start(page, "/terminal", OWNER, w, h);
    await go("ok");
    await expect(mark(page)).toHaveAccessibleName(/tampilkan SL dan TP/);
    await mark(page).click();
    const box = page.locator('[data-setup="buy"]');
    for (const text of [/SL · /, /TP · /, /BE · /, /Buy [\d.,]+/]) await expect(box).toContainText(text);
    await expect(page.locator("[data-signal]")).toHaveCount(0);
    const card = page.getByRole("group", { name: "Setup Hammer Buy" });
    await expect(card).toContainText("SL di balik ujung pola. TP");
    /* Kartu, label kotak, dan penanda tidak saling menutupi. */
    const rects = await page
      .locator("[data-setup] text, [data-pattern=ok] text, .nx-setup, .nx-guide-btn, .nx-hintnote")
      .evaluateAll((list) => list.map((e) => ({ r: e.getBoundingClientRect().toJSON() as DOMRect, t: e.textContent })));
    for (const [i, a] of rects.entries())
      for (const b of rects.slice(i + 1))
        if (!(a.t === "H" || b.t === "H"))
          expect(
            a.r.left < b.r.right - 1 && b.r.left < a.r.right - 1 && a.r.top < b.r.bottom - 3 && b.r.top < a.r.bottom - 3,
            `${a.t} menumpuk ${b.t}`,
          ).toBe(false);
    /* Diukur bersamaan: halaman bisa bergeser di antara dua pengukuran terpisah. */
    const [c, chart] = (await card.evaluate((e) =>
      [e, e.closest(".nx-chart")!].map((n) => n.getBoundingClientRect().toJSON() as DOMRect),
    )) as [DOMRect, DOMRect];
    expect(c.x).toBeGreaterThanOrEqual(chart.x);
    expect(c.x + c.width).toBeLessThanOrEqual(chart.x + chart.width + 1);
    expect(c.y + c.height).toBeLessThanOrEqual(chart.y + chart.height);
    if (process.env["GAMBAR"]) await page.screenshot({ path: `${process.env["GAMBAR"]}/kotak-${w}.png` });
    await card.getByRole("button", { name: "Tutup setup" }).click();
    await expect(box).toHaveCount(0);
    expect(sent).toEqual([]);
  });

test("Rekomendasi Entry yang baru diberitahukan sendiri kepada pemilik begitu tombol lampunya menyala", async ({ page }) => {
  await lampOn(page);
  let fresh = false;
  await page.route(/\/python-bots\/[a-z_]+\/backtest$/, async (route) => {
    const res = await route.fetch();
    const body = (await res.json()) as { sample: { openedAt: string; outcome: string; heldMinutes: number }[] };
    if (fresh) body.sample.at(-1)!.openedAt = new Date(await page.evaluate(() => Date.now())).toISOString();
    await route.fulfill({ response: res, json: body });
  });
  await page.clock.install();
  await listen(page);
  await page.goto(at("/terminal"));
  await expect(page.locator("[data-signal]")).toBeVisible();
  await expect(alert(page)).toHaveCount(0);
  fresh = true;
  for (let i = 0; i < 12 && !(await alert(page).count()); i++) {
    await page.clock.fastForward(31_000);
    await page.waitForTimeout(250);
  }
  await expect(alert(page)).toContainText(/XAUUSD: Rekomendasi Entry (Buy|Sell)/);
  expect(await heard(page)).toEqual([]);
});

test("posisi bot yang terbuka lalu kena TP diberitahukan dengan pembuatnya", async ({ page }) => {
  interface Row {
    id: string;
    openedAt: string;
  }
  let step = 0;
  const now = () => new Date().toISOString();
  await page.route(/\/v1\/trading\/positions$/, async (route) => {
    const res = await route.fetch();
    const body = (await res.json()) as { items: Row[] };
    if (step === 1) body.items.push({ ...body.items[0]!, id: "uji-1", openedAt: now() });
    await route.fulfill({ response: res, json: body });
  });
  await page.route(/\/v1\/trading\/history\?limit=20$/, async (route) => {
    const res = await route.fetch();
    const body = (await res.json()) as { items: { kind: string }[] };
    const shut = body.items.find((x) => x.kind !== "open")!;
    body.items.unshift({
      ...shut,
      id: "tutup-1",
      positionId: "uji-1",
      exitReason: "TP_HIT",
      netPnl: "12.5",
      timestamp: now(),
    } as never);
    await route.fulfill({ response: res, json: body });
  });
  /* Tanpa soket, posisi dibaca dari permintaan yang diatur di atas. */
  await page.routeWebSocket(/.*/, (ws) => void ws.close());
  await page.goto(at("/"));
  await page.waitForTimeout(1500);
  step = 1;
  await expect(alert(page)).toContainText(/posisi (Buy|Sell) terbuka/, { timeout: 15_000 });
  /* Nama lengkapnya dicari lewat ID posisi, dan ID uji ini tidak dikenal server. */
  await expect(alert(page)).toContainText("Bot Python");
  step = 2;
  await expect(alert(page).last()).toContainText("kena TP", { timeout: 20_000 });
  await expect(alert(page).last()).toContainText("+$12,50");
});

for (const [who, path, pattern] of [
  ["pemilik", "/terminal", OWNER],
  ["tamu", "/tamu/xauusd", GUEST],
] as const)
  test(`pola yang setup-nya selesai diredupkan tanpa nama, dan hasilnya masih bisa dibuka, ${who}`, async ({ page }) => {
    /* Penanda order dimatikan, karena di data uji letaknya bertabrakan dengan polanya. */
    await page.addInitScript(
      (k) => localStorage.setItem(k, JSON.stringify({ orders: false, history: false })),
      `nyxtrade.${who === "tamu" ? "tamu." : ""}chart`,
    );
    const go = await start(page, path, pattern);
    await go("ok");
    const sign = page.locator('[data-pattern="ok"]');
    await expect(sign).toHaveAttribute("opacity", "1");
    await go("tp");
    await expect(sign).toHaveText("H");
    await expect(sign).toHaveAttribute("opacity", "0.35");
    await mark(page).click();
    await expect(page.getByRole("group", { name: "Setup Hammer Buy" })).toContainText("kena TP");
    await expect(sign).toHaveAttribute("opacity", "1");
  });

test("setup yang lewat waktu diberitahukan tidak berlaku lagi, supaya posisinya bisa ditutup", async ({ page }) => {
  const go = await start(page, "/tamu/xauusd", GUEST);
  await go("ok");
  await mark(page).click();
  await page.getByRole("button", { name: "Beri tahu saya" }).click();
  await go("lama", "tidak berlaku lagi");
  await expect(alert(page)).toContainText("Tutup posisi bila masih terbuka.");
  expect(await heard(page)).toEqual([392, 262]);
  await expect(page.getByRole("group", { name: "Setup Hammer Buy" })).toContainText("lewat waktu");
});
