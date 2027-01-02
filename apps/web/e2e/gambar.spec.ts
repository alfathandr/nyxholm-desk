import { expect, test, type Page } from "@playwright/test";
import { at } from "./base";
import { lampOn } from "./lampu";

/* Polling bisa masih diproses handler saat test selesai. */
test.afterEach(({ page }) => page.unrouteAll({ behavior: "wait" }));

const open = async (page: Page, w = 1440, h = 900) => {
  await page.setViewportSize({ width: w, height: h });
  await page.goto(at("/terminal"));
  await expect(page.locator(".ly-chart canvas").first()).toBeVisible();
  await page.waitForTimeout(600);
  return (await page.locator(".nx-chart").first().boundingBox())!;
};
/** Legenda menutupi sebagian chart, jadi ditutup dulu sebelum menggambar di bawahnya. */
const bare = async (page: Page) => {
  const b = await open(page);
  await page.getByRole("button", { name: "Sembunyikan legenda" }).click();
  return b;
};
const drag = async (page: Page, x: number, y: number, dx: number, dy: number) => {
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + dx, y + dy, { steps: 6 });
  await page.mouse.up();
};
const tool = (page: Page, name: string) =>
  page.getByRole("toolbar", { name: "Alat gambar" }).getByRole("button", { name }).click();

test("penggaris menghitung uang dari lot yang dipasang", async ({ page }) => {
  const b = await bare(page);
  await tool(page, "Pengukur jarak");
  await drag(page, b.x + 200, b.y + 300, 200, -120);
  const ruler = page.locator('[data-drawing="measure"]');
  await expect(ruler).toContainText(/\+\$[\d.,]+ · Buy 0,01 lot/);
  const [first, move] = await Promise.all([
    ruler.locator("text").first().textContent(),
    ruler.locator("text").nth(1).textContent(),
  ]);
  const num = (s: string) => Number(/[\d.]+,\d+/.exec(s)![0].replaceAll(".", "").replace(",", "."));
  /* XAUUSD: 0,01 lot kali kontrak 100 sama dengan jarak harganya dalam USD. */
  expect(num(first!)).toBeCloseTo(num(move!), 1);
  await page.getByRole("button", { name: "Tambah lot" }).first().click();
  await expect(ruler).toContainText("0,02 lot");
  await page.mouse.click(b.x + 100, b.y + 100);
  await expect(ruler).toHaveCount(0);
  /* Ke bawah berarti Sell, dan nilainya tetap peluang untung. */
  await tool(page, "Pengukur jarak");
  await drag(page, b.x + 200, b.y + 200, 200, 120);
  await expect(ruler).toContainText(/\+\$[\d.,]+ · Sell/);
  await page.keyboard.press("Escape");
  await expect(ruler).toHaveCount(0);
});

for (const [name, side, kind] of [
  ["Order block bullish", "Buy", "ob-bull"],
  ["Order block bearish", "Sell", "ob-bear"],
] as const)
  test(`${name}: kotak TP dan SL bisa ditarik, dipindah, dan dihapus`, async ({ page }) => {
    const b = await bare(page);
    await tool(page, name);
    await page.mouse.click(b.x + 250, b.y + 230);
    const plan = page.locator(`[data-drawing="${kind}"]`);
    const text = (head: string) => plan.locator("text", { hasText: head }).textContent();
    await expect(plan).toContainText(new RegExp(`${side} .*0,01 lot · 1 : 2,0`));
    expect(await text("TP")).toContain("+$");
    expect(await text("SL")).toContain("-$");
    const [tp, sl] = [plan.locator('[data-grip="tp"]'), plan.locator('[data-grip="sl"]')];
    const y = async (l: typeof tp) => (await l.boundingBox())!.y;
    expect((await y(tp)) < (await y(sl))).toBe(side === "Buy");

    const before = [await text("TP"), await text("SL")];
    const grab = async (l: typeof tp, dx: number, dy: number) => {
      const q = (await l.boundingBox())!;
      await drag(page, q.x + q.width / 2, q.y + q.height / 2, dx, dy);
    };
    await grab(sl, 0, side === "Buy" ? 25 : -25);
    expect(await text("TP")).toBe(before[0]);
    expect(await text("SL")).not.toBe(before[1]);
    await grab(tp, 0, side === "Buy" ? -20 : 20);
    expect(await text("TP")).not.toBe(before[0]);
    const right = plan.locator('[data-grip="right"]');
    const wide = (await right.boundingBox())!.x;
    await grab(right, 80, 0);
    expect((await right.boundingBox())!.x).toBeGreaterThan(wide + 60);

    /* Memindahkan seluruh rencana tidak mengubah jaraknya. */
    const money = (s: string | null) => /[+-]\$[\d.,]+/.exec(s!)![0];
    const kept = money(await text("TP"));
    const from = (await plan.locator('[data-grip="a"]').boundingBox())!;
    await drag(page, from.x + 50, from.y + from.height / 2 + 4, 60, 10);
    expect((await plan.locator('[data-grip="a"]').boundingBox())!.x).toBeGreaterThan(from.x + 40);
    expect(money(await text("TP"))).toBe(kept);

    await page.reload();
    await expect(plan).toHaveCount(1);
    await plan.locator("rect").last().click();
    await page.getByRole("button", { name: `Hapus ${name}` }).click();
    await expect(plan).toHaveCount(0);
  });

test("skala harga manual membuat chart bebas digeser, Auto mengembalikannya", async ({ page }) => {
  const b = await bare(page);
  const auto = page.getByRole("button", { name: "Skala harga otomatis" });
  await expect(auto).toHaveCount(0);
  await tool(page, "Garis horizontal");
  await page.mouse.click(b.x + 200, b.y + 200);
  const line = page.locator('[data-drawing="hline"] line');
  const y = async () => Number(await line.getAttribute("y1"));
  await page.mouse.click(b.x + 120, b.y + 330);
  const start = await y();
  await drag(page, b.x + 300, b.y + 300, 0, 60);
  expect(Math.abs((await y()) - start)).toBeLessThan(3);
  await drag(page, b.x + b.width - 25, b.y + 150, 0, 60);
  await expect(auto).toBeVisible();
  const free = await y();
  await drag(page, b.x + 300, b.y + 300, 0, 60);
  expect((await y()) - free).toBeCloseTo(60, 0);
  await auto.click();
  await expect(auto).toHaveCount(0);
  /* Label level di atas candle tetap bisa ditekan. */
  await page.locator(".nx-lv").first().click();
  await expect(page.locator(".nx-lv.is-on")).toHaveCount(1);
});

test("pantau beberapa instrumen: susunan, tukar letak, dan tersimpan", async ({ page }) => {
  const writes: string[] = [];
  page.on(
    "request",
    (r) => r.method() !== "GET" && /trading|bots/.test(r.url()) && writes.push(`${r.method()} ${new URL(r.url()).pathname}`),
  );
  await open(page);
  await page.getByRole("button", { name: "Pantau beberapa instrumen" }).click();
  const panes = page.locator("[data-pane]");
  const box = async (i: number) => (await panes.nth(i).boundingBox())!;
  const order = () => panes.evaluateAll((l) => l.map((e) => (e as HTMLElement).dataset["pane"]));
  await page.getByRole("button", { name: "Kiri dan kanan" }).click();
  await expect(panes).toHaveCount(2);
  expect((await box(1)).x).toBeGreaterThan((await box(0)).x + 300);
  await page.getByRole("button", { name: "Atas dan bawah" }).click();
  expect((await box(1)).y).toBeGreaterThan((await box(0)).y + 200);
  await page.getByRole("button", { name: "Empat kotak" }).click();
  await expect(panes).toHaveCount(4);
  for (let i = 0; i < 4; i++) {
    await expect(panes.nth(i).locator("canvas").first()).toBeVisible();
    const b = await box(i);
    expect(b.y + b.height).toBeLessThanOrEqual(900);
  }
  /* Isi kepala kotak tidak bertumpuk, juga di layar desktop tersempit. */
  await page.setViewportSize({ width: 1280, height: 720 });
  for (const name of ["Satu besar, dua di samping", "Tiga kolom", "Empat kotak"]) {
    await page.getByRole("button", { name }).click();
    await page.waitForTimeout(300);
    const bad = await panes.evaluateAll((l) =>
      l.flatMap((p) => {
        const out: string[] = [];
        const r = [...p.querySelectorAll("header > *")].map((e) => e.getBoundingClientRect());
        r.forEach((x, i) =>
          r.slice(i + 1).forEach((y, k) => {
            if (x.right > y.left + 1 && y.right > x.left + 1 && x.bottom > y.top + 1 && y.bottom > x.top + 1)
              out.push(`${i}-${i + 1 + k}`);
          }),
        );
        const price = p.querySelector(".ly-pane-price")!;
        if (price.scrollWidth > price.clientWidth + 1) out.push("harga");
        const [box, chart] = [p.getBoundingClientRect(), p.querySelector(".nx-chart")!.getBoundingClientRect()];
        if (chart.bottom > box.bottom + 1 || chart.right > box.right + 1) out.push(`chart keluar ${chart.bottom - box.bottom}`);
        return out;
      }),
    );
    expect(bad, name).toEqual([]);
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  const [a, b] = await order();
  await panes.nth(0).getByTitle("Tarik untuk memindahkan").hover();
  await page.mouse.down();
  const to = await box(1);
  await page.mouse.move(to.x + 200, to.y + 200, { steps: 5 });
  await page.mouse.up();
  expect((await order()).slice(0, 2)).toEqual([b, a]);
  /* Memilih instrumen yang sudah tampil menukar letaknya, tidak menggandakan. */
  await panes
    .nth(0)
    .getByRole("radio", { name: "EUR" })
    .or(panes.nth(0).getByRole("button", { name: "EUR", exact: true }))
    .first()
    .click();
  expect(new Set(await order()).size).toBe(4);
  const kept = await order();
  await page.getByRole("button", { name: "Tutup layar pantau" }).click();
  await expect(panes).toHaveCount(0);
  await page.reload();
  await page.getByRole("button", { name: "Pantau beberapa instrumen" }).click();
  await expect(panes).toHaveCount(4);
  expect(await order()).toEqual(kept);
  expect(writes.filter((w) => !/ws-ticket|\/backtest$/.test(w))).toEqual([]);
});

test("label order block tidak keluar dari kotak yang sempit", async ({ page }) => {
  const b = await open(page, 390, 844);
  await page.getByRole("button", { name: "Alat gambar" }).click();
  await page.getByRole("button", { name: "Order block bullish" }).click();
  await page.mouse.click(b.x + 60, b.y + 170);
  const plan = page.locator('[data-drawing="ob-bull"]');
  const entry = (await plan.locator("text", { hasText: "Buy" }).boundingBox())!;
  const right = (await plan.locator('[data-grip="right"] circle').last().boundingBox())!;
  expect(entry.x + entry.width).toBeLessThan(right.x + right.width);
});

test("Fixed Range Volume Profile: rentang ditarik, digeser, tersimpan, dan dihapus", async ({ page }) => {
  const b = await open(page);
  await tool(page, "Fixed Range Volume Profile");
  /* Satu ketukan bukan rentang. */
  await page.mouse.click(b.x + 120, b.y + 200);
  const box = page.locator('[data-drawing="frvp"]');
  await expect(box).toHaveCount(0);
  await drag(page, b.x + 380, b.y + 220, -260, 10);
  await expect(box).toHaveCount(1);
  for (const name of ["VAH", "POC", "VAL"]) await expect(box.locator("text", { hasText: name })).toHaveText(/\d/);
  const y = async (name: string) => (await box.locator("text", { hasText: name }).boundingBox())!.y;
  expect(await y("VAH")).toBeLessThan(await y("POC"));
  expect(await y("POC")).toBeLessThan(await y("VAL"));
  const poc = await box.locator("text", { hasText: "VAH" }).textContent();
  const grip = (await box.locator('[data-grip="b"]').boundingBox())!;
  await drag(page, grip.x + grip.width / 2, grip.y + grip.height / 2, 250, 0);
  expect(await box.locator("text", { hasText: "VAH" }).textContent()).not.toBe(poc);
  await page.reload();
  await expect(box).toHaveCount(1);
  await box.locator("rect").last().click();
  await page.getByRole("button", { name: "Hapus Fixed Range Volume Profile" }).click();
  await expect(box).toHaveCount(0);
});

test("rekomendasi entry: tampil tanpa bot menyala, tidak mengirim order, dan bisa disembunyikan", async ({ page }) => {
  await lampOn(page);
  const writes: { path: string; body: unknown }[] = [];
  page.on(
    "request",
    (r) =>
      r.method() !== "GET" &&
      /trading/.test(r.url()) &&
      !r.url().includes("ws-ticket") &&
      writes.push({ path: new URL(r.url()).pathname, body: r.postDataJSON() }),
  );
  await page.route(/\/v1\/trading\/python-bots(\?.*)?$/, async (r) => {
    const res = await r.fetch();
    const list = await res.json();
    for (const b of list.items) Object.assign(b, { enabled: false, paused: false, status: "OFF" });
    await r.fulfill({ response: res, json: { ...list, killSwitchActive: true } });
  });
  await open(page);
  const box = page.locator("[data-signal]");
  await expect(box).toHaveCount(1);
  await expect(box).toContainText(/Rekomendasi Entry( · )?Buy [\d.,]+ · 1 : \d/);
  await expect(box).toContainText(/TP · [\d.,]+ · \+\$/);
  await expect(box).toContainText(/SL · [\d.,]+ · -\$/);
  await expect(box).not.toContainText("Hunter");
  expect(writes.map((w) => w.path)).toEqual(["/v1/trading/python-bots/mm_hunter/backtest"]);
  expect(writes[0]!.body).toMatchObject({ instrument: "XAUUSD", maxHoldMinutes: 240 });
  await page.getByRole("button", { name: "Rekomendasi Entry", exact: true }).click();
  await expect(box).toHaveCount(0);
  await page.getByRole("button", { name: "Rekomendasi Entry", exact: true }).click();
  await expect(box).toHaveCount(1);
  expect(writes).toHaveLength(1);
});

test("rekomendasi entry: setelan bot yang berubah dihitung ulang, dan keadaan tanpa sinyal dijelaskan", async ({ page }) => {
  await lampOn(page);
  let revision = 1;
  let calls = 0;
  await page.route(/\/v1\/trading\/python-bots(\?.*)?$/, async (r) => {
    const res = await r.fetch();
    const list = await res.json();
    for (const b of list.items) b.configRevision = revision;
    await r.fulfill({ response: res, json: list });
  });
  await page.route("**/backtest", (r) =>
    ++calls === 1
      ? r.fulfill({ json: { botId: "mm_hunter", instrument: "XAUUSD", trades: 0, sample: [] } })
      : r.fulfill({ status: 409, contentType: "application/problem+json", body: '{"code":"no_history"}' }),
  );
  /*
   * Setiap 5 menit, 10 detik setelah candle M5 tutup, rekomendasi memang dihitung ulang. Jam halaman dimulai tepat
   * setelah saat itu, supaya hitungan berkala tidak ikut terhitung di sini.
   */
  await page.addInitScript((off) => {
    const real = Date.now.bind(Date);
    Date.now = () => real() + off;
  }, 300_000 - ((Date.now() - 15_000) % 300_000));
  await open(page);
  await expect(page.getByText("Rekomendasi Entry: menunggu setup")).toBeVisible();
  revision = 2;
  await expect(page.getByText("Rekomendasi Entry: server belum bisa menghitung")).toBeVisible({ timeout: 40_000 });
  expect(calls).toBe(2);
});

test("banyak EQH: label tidak tertinggal saat di-zoom, dan level di luar layar tidak ditumpuk", async ({ page }) => {
  await page.route(/\/v1\/trading\/candles/, async (r) => {
    const res = await r.fetch();
    const json = await res.json();
    const z = json.structures.liquidityZones[0];
    json.structures.liquidityZones = Array.from({ length: 24 }, (_, i) => {
      const price = z.price - 20 + i * 4;
      return { ...z, price, zoneLow: price, zoneHigh: price, status: i % 2 ? "swept_rejected" : "untested" };
    });
    await r.fulfill({ response: res, json });
  });
  const b = await open(page);
  const labels = page.locator(".nx-lv", { hasText: "EQH" });
  await expect(labels.first()).toBeVisible();
  const start = await labels.count();
  /* Rentang harga dibuka lalu ditutup lagi beberapa kali. */
  for (const dy of [90, 120, -60, -150, 80]) {
    await drag(page, b.x + b.width - 25, b.y + 200, 0, dy);
    const [n, y] = await labels.evaluateAll((l) => [l.length, l.map((e) => (e as HTMLElement).style.top)]);
    expect(new Set(y as string[]).size).toBe(n);
    expect(n).toBeLessThanOrEqual(24);
  }
  await page.getByRole("button", { name: "Skala harga otomatis" }).click();
  await expect(labels).toHaveCount(start);
  await expect(page.locator(".nx-lv", { hasText: /[↑↓]/ })).toHaveCount(0);
});

test("legenda simbol bisa disembunyikan dan pilihannya diingat", async ({ page }) => {
  await open(page);
  const guide = page.getByRole("region", { name: "Legenda chart" });
  await expect(guide).toContainText("Hammer");
  await expect(guide).toContainText("Terkonfirmasi Buy");
  /* Setiap baris punya angka 1 sampai 5, dan indikator yang mati tidak disebut. */
  const [rows, rates] = await guide.evaluate(
    (e) => [e.querySelectorAll("li").length, [...e.querySelectorAll("b")].map((b) => +b.textContent!)] as const,
  );
  expect(rates).toHaveLength(rows);
  expect(rates.every((r) => r >= 1 && r <= 5)).toBe(true);
  await expect(guide.getByRole("region", { name: "Pantulan" })).toContainText("VAH, VAL");
  await expect(guide).not.toContainText("Bollinger");
  /* XAUUSD tidak punya data Whale Walls. */
  await expect(guide).not.toContainText("Whale Walls");
  await page.getByRole("button", { name: "Sembunyikan legenda" }).click();
  await expect(guide).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("button", { name: "Tampilkan legenda" })).toBeVisible();
  await expect(guide).toHaveCount(0);
  await page.getByRole("button", { name: "Tampilkan legenda" }).click();
  await expect(guide).toBeVisible();
  /* Di ponsel tertutup sejak awal. */
  await page.evaluate(() => localStorage.clear());
  await open(page, 390, 844);
  await expect(page.getByRole("button", { name: "Tampilkan legenda" })).toBeVisible();
  await expect(guide).toHaveCount(0);
  await page.getByRole("button", { name: "Tampilkan legenda" }).click();
  await guide.getByText("EMA 20").scrollIntoViewIfNeeded();
  await expect(guide.getByText("EMA 20")).toBeInViewport();
});

for (const [w, h] of [
  [360, 740],
  [390, 844],
  [768, 1024],
  [1024, 768],
  [1440, 900],
] as const)
  test(`legenda rapi di ${w}: tidak bertumpuk, tidak terpotong, tidak melewati tepi`, async ({ page }) => {
    /* Semua indikator menyala: isi legenda paling padat. */
    const on = Object.fromEntries(["ema", "sma", "bb", "vwap", "pivot", "rsi", "macd"].map((k) => [k, true]));
    await page.addInitScript((v) => localStorage.setItem("nyxtrade.chart", v), JSON.stringify({ on }));
    await open(page, w, h);
    const guide = page.getByRole("region", { name: "Legenda chart" });
    const show = page.getByRole("button", { name: "Tampilkan legenda" });
    if (await show.count()) await show.click();
    await expect(guide).toContainText("Bollinger");
    await expect(guide).toContainText("MACD");
    const bad = await guide.evaluate((root) => {
      const text = (e: Element) => {
        const r = document.createRange();
        r.selectNodeContents(e);
        return { name: e.textContent!, box: r.getBoundingClientRect() };
      };
      const all = [...root.querySelectorAll("section p, li span, li b")].map(text);
      const inner = root.getBoundingClientRect();
      const out = all.filter((a) => a.box.left < inner.left + 10 || a.box.right > inner.right - 10).map((a) => `tepi: ${a.name}`);
      all.forEach((a, i) =>
        all.slice(i + 1).forEach((b) => {
          const x = Math.min(a.box.right, b.box.right) - Math.max(a.box.left, b.box.left);
          const y = Math.min(a.box.bottom, b.box.bottom) - Math.max(a.box.top, b.box.top);
          if (x > -3 && y > 1) out.push(`bertumpuk: ${a.name} / ${b.name}`);
        }),
      );
      const [title, close] = [text(root.querySelector("header span")!).box, root.querySelector("header button")!];
      if (title.height > 20) out.push("judul lebih dari satu baris");
      if (title.right > close.getBoundingClientRect().left) out.push("judul menabrak tombol");
      if (root.scrollWidth > root.clientWidth) out.push("bisa digulir ke samping");
      return out;
    });
    expect(bad).toEqual([]);
  });

test("pola candle: huruf saat menunggu, nama dan arah setelah terkonfirmasi, pudar saat gagal", async ({ page }) => {
  await open(page);
  const all = page.locator("[data-pattern]");
  await expect(all.first()).toBeVisible();
  for (const kind of ["ok", "fail"]) {
    const list = page.locator(`[data-pattern="${kind}"]`);
    for (const text of await list.allTextContents())
      expect(text).toMatch(kind === "ok" ? /^[SETH]((Sweep|Engulfing|Tweezer|Hammer|Star) (Buy|Sell)( · A\+?)?)?$/ : /^[SETH]$/);
  }
});

for (const dy of [70, -70])
  test(`Fibonacci: 1 tetap di titik awal tarikan, 0 di akhirnya, dan perpanjangan ke arah sebaliknya, ${dy > 0 ? "turun" : "naik"}`, async ({
    page,
  }) => {
    const b = await bare(page);
    await tool(page, "Mode magnet ke OHLC");
    await tool(page, "Fibonacci retracement");
    const from = b.y + b.height / 2;
    await drag(page, b.x + 300, from, 200, dy);
    const line = async (q: number) => (await page.locator(`[data-fib="${q}"] line`).boundingBox())!.y;
    expect(Math.abs((await line(1)) - from)).toBeLessThan(3);
    expect(Math.abs((await line(0)) - from - dy)).toBeLessThan(3);
    expect(((await line(1.618)) - from) * Math.sign(dy)).toBeLessThan(-30);
    await expect(page.locator('[data-fib="1.618"]')).toContainText(/^1,618 · [\d.,]+$/);
    /* Label tidak bertumpuk, termasuk saat tarikannya pendek. */
    const rows = await page.locator("[data-fib] text").evaluateAll((l) => l.map((e) => e.getBoundingClientRect().bottom));
    rows.sort((p, q) => p - q).forEach((y, i) => i && expect(y - rows[i - 1]!).toBeGreaterThanOrEqual(11));
  });

const over = (a: Box, b: Box) => a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;
type Box = { x: number; y: number; width: number; height: number };

for (const [who, path, w] of [
  ["pemilik", "/terminal", 1440],
  ["pemilik di ponsel", "/terminal", 390],
  ["tamu", "/tamu/btcusd", 1440],
] as const)
  test(`kotak rekomendasi bisa ditutup, menyisakan simbol, dan dibuka lagi, ${who}`, async ({ page }) => {
    await lampOn(page, who === "tamu" ? "nyxtrade.tamu.chart" : "nyxtrade.chart");
    await page.setViewportSize({ width: w, height: 900 });
    await page.goto(at(path));
    const box = page.locator("[data-signal]");
    const close = page.getByRole("button", { name: "Tutup Rekomendasi Entry" });
    const mark = page.getByRole("button", { name: "Buka Rekomendasi Entry Buy" });
    await expect(box).toHaveCount(1);
    const legend = page.getByRole("button", { name: "Sembunyikan legenda" });
    if (await legend.count()) await legend.click();
    /* Namanya di atas atau di bawah kotak, tidak di atas candle di dalamnya dan tidak menimpa label SL atau TP. */
    const name = (await box.locator("text", { hasText: "Rekomendasi Entry" }).boundingBox())!;
    for (const r of await box.locator("rect").all()) expect(over(name, (await r.boundingBox())!)).toBe(false);
    for (const t of await box.locator("text", { hasText: /^(TP|SL)/ }).all())
      expect(over(name, (await t.boundingBox())!)).toBe(false);
    await expect(mark).toHaveCount(0);
    await close.click();
    await expect(box).toHaveCount(0);
    await expect(mark).toBeVisible();
    await page.reload();
    await expect(mark).toBeVisible();
    await expect(box).toHaveCount(0);
    await mark.click();
    await expect(box).toHaveCount(1);
    await close.click();
    /* Mematikan lalu menyalakan tombolnya juga menampilkannya lagi. */
    if (w < 1200) return;
    const lamp = page.getByRole("button", { name: "Rekomendasi Entry", exact: true });
    await lamp.click();
    await expect(mark).toHaveCount(0);
    await lamp.click();
    await expect(box).toHaveCount(1);
  });

for (const w of [390, 1440])
  test(`label rencana order di kiri kotaknya, floating dan nama level tetap di kanan, ${w}`, async ({ page }) => {
    await open(page, w);
    const legend = page.getByRole("button", { name: "Sembunyikan legenda" });
    if (await legend.count()) await legend.click();
    await page.getByRole("button", { name: /buka rencana order MM Hunter/ }).click();
    const chart = page.locator(".nx-chartbox").first();
    const pill = (await chart.locator(".nx-otag").first().boundingBox())!;
    const tags = await chart.locator(".nx-ltag:not(:has-text('Wall')), .nx-lvl").all();
    expect(tags.length).toBeGreaterThanOrEqual(3);
    const boxes = await Promise.all(tags.map(async (t) => (await t.boundingBox())!));
    for (const b of boxes) expect(b.x + b.width).toBeLessThan(pill.x);
    for (const [i, b] of boxes.entries()) for (const c of boxes.slice(i + 1)) expect(over(b, c)).toBe(false);
    await expect(chart.locator(".nx-lv", { hasText: "POC" }).first()).toBeVisible();
    await expect(page.locator("[data-signal]")).toHaveCount(0);
  });
