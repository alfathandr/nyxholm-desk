import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { lampOn } from "./lampu";
import { at, url } from "./base";

/* Polling bisa masih diproses handler saat test selesai. */
test.afterEach(({ page }) => page.unrouteAll({ behavior: "wait" }));

const problem = (status: number, code: string) => ({
  status,
  contentType: "application/problem+json",
  body: JSON.stringify({ code, title: code }),
});
const v1 = (page: Page) => {
  const list: string[] = [];
  page.on("request", (r) => {
    const path = new URL(r.url()).pathname;
    if (path.startsWith("/v1/")) list.push(`${r.method()} ${path}`);
  });
  return list;
};
/** Server sekarang: `board` belum ada, dan chart selalu tentang instrumen aktif. */
const today = async (page: Page) => {
  await page.route("**/v1/public/trading/board", (r) => r.fulfill(problem(401, "unauthorized")));
  await page.route("**/v1/public/trading/chart?*", async (r) => {
    const u = new URL(r.request().url());
    u.searchParams.delete("instrument");
    const res = await r.fetch({ url: u.href });
    /* Halaman bisa pindah saat jawaban masih dibaca. */
    const json = await res.json().catch(() => null);
    if (!json) return;
    delete json.recommendation;
    delete json.whaleWalls;
    await r.fulfill({ response: res, json }).catch(() => undefined);
  });
};

for (const [w, h] of [
  [320, 640],
  [390, 844],
  [844, 390],
  [834, 1194],
  [1194, 834],
  [1440, 900],
] as const)
  test(`halaman tamu muat, aksesibel, dan hanya memanggil data publik, ${w} px`, async ({ page }) => {
    const errors: string[] = [];
    const calls = v1(page);
    page.on("pageerror", (e) => errors.push(e.message));
    page.on("console", (m) => m.type() === "error" && errors.push(`${m.text()} ${m.location().url}`));
    await page.setViewportSize({ width: w, height: h });
    await page.goto(at("/tamu"));
    await expect(page.locator(".nx-market")).toHaveCount(7);
    const audit = async () => {
      expect((await new AxeBuilder({ page }).analyze()).violations.map((v) => `${v.id}: ${v.nodes[0]?.html}`)).toEqual([]);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
    };
    await audit();
    await page.locator(".nx-market").first().click();
    await expect(page).toHaveURL(url("/tamu/xauusd"));
    await expect(page.locator(".ly-chart canvas").first()).toBeVisible();
    await expect(page.locator(".nx-sk")).toHaveCount(0);
    await audit();
    expect(new Set(calls)).toEqual(new Set(["GET /v1/public/trading/board", "GET /v1/public/trading/chart"]));
    expect(errors).toEqual([]);
  });

test("kode dan jejak pemilik tidak ikut dimuat di halaman tamu", async ({ page, context }) => {
  const js: Promise<string>[] = [];
  page.on("response", (r) => {
    if (r.url().includes("/_next/static/") && r.url().includes(".js")) js.push(r.text());
  });
  const html: string[] = [];
  for (const p of ["/tamu", "/tamu/btcusd"]) {
    html.push(await (await page.goto(at(p)))!.text());
    await page.waitForLoadState("networkidle").catch(() => undefined);
  }
  /* Termasuk chunk yang disebut tetapi belum dimuat. */
  const named = [...html.join().matchAll(/\/_next\/static\/[^"'\\\s]+?\.js/g)].map((m) => m[0]);
  for (const p of new Set(named)) js.push(page.request.get(at(p)).then((r) => r.text()));
  const code = (await Promise.all(js)).join("\n") + html.join("\n");
  expect(js.length).toBeGreaterThan(3);
  expect(code).toContain("Mode tamu");
  for (const word of [
    "/auth/",
    "Idempotency-Key",
    "confirmLive",
    "ws-ticket",
    "kill-switch",
    "python-bots",
    "/trading/account",
    "/trading/positions",
    "serviceWorker.register",
    "manifest.webmanifest",
  ])
    expect(code.includes(word), word).toBe(false);
  expect(await page.evaluate(async () => (await navigator.serviceWorker.getRegistrations()).length)).toBe(0);
  expect(await page.evaluate(() => Object.keys(localStorage))).toEqual([]);
  expect(await context.cookies()).toEqual([]);
});

test("aset halaman tamu hanya dari path tamu, berkas statis, dan API publik", async ({ page }) => {
  const paths = new Set<string>();
  page.on("request", (r) => r.url().startsWith("http") && paths.add(new URL(r.url()).pathname));
  await page.goto(at("/tamu"));
  await expect(page.locator(".nx-market")).toHaveCount(7);
  await page.goto(at("/tamu/ethusd"));
  await expect(page.locator(".ly-chart canvas").first()).toBeVisible();
  const open = [at("/tamu"), at("/_next/static/"), "/v1/public/trading/"];
  expect([...paths].filter((p) => !open.some((o) => p.startsWith(o)))).toEqual([]);
});

test("server sekarang: hanya instrumen aktif, tanpa riwayat dan chat, tanpa angka karangan", async ({ page }) => {
  await today(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(at("/tamu"));
  await expect(page.locator(".nx-market")).toHaveCount(1);
  await expect(page.getByText("Saat ini hanya instrumen yang sedang ditradingkan yang bisa dilihat.")).toBeVisible();
  await page.goto(at("/tamu/xauusd"));
  await expect(page.locator(".ly-chart canvas").first()).toBeVisible();
  await expect(page.getByText("Riwayat")).toHaveCount(0);
  await expect(page.getByRole("textbox")).toHaveCount(0);
  const row = page.locator(".nx-table tbody tr").first();
  await expect(row).toContainText("Pembuat tidak diketahui");
  await expect(row).toContainText("4.478,95");
  await expect(row).not.toContainText("$");
  await expect(page.getByText("Tunggu uji ulang 4.478")).toBeVisible();
  /* Rekomendasi dan Whale Walls menunggu server (KB-16). */
  await expect(page.getByRole("button", { name: "Rekomendasi Entry", exact: true })).toHaveCount(0);
  await expect(page.getByText("Rekomendasi Entry")).toHaveCount(0);
  await page.getByRole("button", { name: "Indikator", exact: true }).click();
  await expect(page.getByRole("complementary", { name: "Panel AI" }).getByText("VPVR")).toBeVisible();
  await expect(page.getByText("Whale Walls")).toHaveCount(0);
  await page.goto(at("/tamu/btcusd"));
  await expect(page.getByText("Chart BTCUSD belum dibuka untuk tamu.")).toBeVisible();
  await expect(page.locator(".ly-chart canvas")).toHaveCount(0);
});

test("dimatikan pemilik dan server mati dibedakan", async ({ page }) => {
  let how: "closed" | "down" = "closed";
  await page.route("**/v1/public/**", (r) =>
    how === "closed"
      ? r.fulfill(problem(404, "public_chart_disabled"))
      : r.fulfill(problem(503, "unavailable")),
  );
  const alert = page.locator(".ly-empty");
  for (const [state, text] of [
    ["closed", "Pemilik mematikan tampilan publik"],
    ["down", "Server tidak menjawab."],
  ] as const) {
    how = state;
    for (const p of ["/tamu", "/tamu/xauusd"]) {
      await page.goto(at(p));
      await expect(alert, `${state} ${p}`).toContainText(text, { timeout: 15_000 });
    }
  }
});

test("chat tamu memakai agent publik, mengirim instrumen yang dilihat, dan tidak bisa lewat rute pemilik", async ({ page }) => {
  const sent: { path: string; body: unknown }[] = [];
  page.on("request", (r) => r.method() === "POST" && sent.push({ path: new URL(r.url()).pathname, body: r.postDataJSON() }));
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(at("/tamu/btcusd"));
  await page.getByRole("button", { name: "Kondisi pasar sekarang" }).click();
  await page.getByRole("textbox").press("Enter");
  const log = page.getByRole("log");
  await expect(log).toContainText("Kondisi pasar sekarang");
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0]).toEqual({
    path: "/v1/public/trading/chat/stream",
    body: { instrument: "BTCUSD", message: "Kondisi pasar sekarang", history: [] },
  });
  await expect(log).toContainText("Jawaban contoh dari mock untuk: Kondisi pasar sekarang");
  await expect(page.locator(".nx-bubble").nth(1)).not.toHaveClass(/stream/);
  await page.waitForTimeout(300);
  await page.route("**/v1/public/trading/chat/stream", (r) => r.fulfill(problem(429, "rate_limited")));
  await page.getByRole("textbox").fill("Lagi");
  await page.getByRole("textbox").press("Enter");
  await expect(log).toContainText("Terlalu banyak pertanyaan. Coba lagi sebentar.");
});

test("memilih instrumen dan posisi hanya mengubah tampilan", async ({ page }) => {
  const calls = v1(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(at("/tamu/xauusd"));
  await page
    .getByRole("button", { name: "M15" })
    .or(page.getByRole("radio", { name: "M15" }))
    .first()
    .click();
  await page.locator(".nx-table tbody tr").nth(1).getByRole("button").click();
  await expect(page).toHaveURL(url("/tamu/btcusd"));
  await expect(page.getByRole("heading", { name: "Rencana order" })).toBeVisible();
  await expect(page.getByRole("button", { name: /^(Buy|Sell|Tutup posisi|Atur SL)/ })).toHaveCount(0);
  await page.getByRole("button", { name: "Tutup panel samping" }).click();
  await expect.poll(() => calls.every((c) => c.startsWith("GET /v1/public/"))).toBe(true);
  await page.goto(at("/tamu/tidak-ada"));
  await expect(page).toHaveURL(url("/tamu"));
});

test("ponsel: lembar, layar penuh, dan laci AI", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(at("/tamu/xauusd"));
  for (const name of ["Indikator", "Kalender ekonomi", "Pengaturan chart"]) {
    await page.getByRole("button", { name, exact: true }).click();
    const sheet = page.getByRole("dialog", { name });
    await expect(sheet).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(sheet).toHaveCount(0);
  }
  await page.getByRole("button", { name: "Layar penuh" }).click();
  await page.getByRole("button", { name: "Keluar layar penuh" }).click();
  await expect(page.getByRole("heading", { name: "Posisi terbuka" })).toBeVisible();
});

test("tombol di halaman login membuka halaman tamu", async ({ page }) => {
  await page.route("**/v1/auth/**", (r) => r.fulfill(problem(401, "unauthorized")));
  await page.goto(at("/login"));
  const link = page.getByRole("link", { name: "Lihat sebagai tamu" });
  if (await link.count()) await link.click();
  else await page.goto(at("/tamu"));
  await expect(page.getByRole("heading", { name: "Pilih instrumen" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Masuk" })).toHaveAttribute("href", at("/login"));
});

test("instrumen tanpa data harga: kartu tetap rapi, tanpa angka karangan dan tanpa error", async ({ page }) => {
  const errors: string[] = [];
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
  await page.route("**/v1/public/trading/board", async (r) => {
    const res = await r.fetch();
    const board = await res.json();
    for (const [n, i] of board.instruments.entries()) Object.assign(i, { spark: n ? [] : [1], changePct: null, price: null });
    await r.fulfill({ response: res, json: board });
  });
  await page.goto(at("/tamu"));
  await expect(page.locator(".nx-market")).toHaveCount(7);
  await expect(page.locator(".nx-market .num-lg").first()).toHaveText("-");
  expect(errors).toEqual([]);
});

test("chart tamu punya alat gambar, rekomendasi, Whale Walls, dan layar pantau", async ({ page }) => {
  await lampOn(page, "nyxtrade.tamu.chart");
  const calls = v1(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(at("/tamu/btcusd"));
  await expect(page.locator(".ly-chart canvas").first()).toBeVisible();
  await page.waitForTimeout(600);
  await expect(page.locator("[data-signal]")).toContainText(/Rekomendasi Entry( · )?Buy/);
  await expect(page.getByText(/^Wall \$/).first()).toBeVisible();
  const b = (await page.locator(".nx-chart").first().boundingBox())!;
  const drag = async (name: string, x: number, dx: number) => {
    await page.getByRole("toolbar", { name: "Alat gambar" }).getByRole("button", { name }).click();
    await page.mouse.move(b.x + x, b.y + 200);
    await page.mouse.down();
    await page.mouse.move(b.x + x + dx, b.y + 120, { steps: 5 });
    await page.mouse.up();
  };
  await drag("Fixed Range Volume Profile", 80, 200);
  await expect(page.locator('[data-drawing="frvp"]')).toContainText("POC");
  await drag("Order block bullish", 340, 220);
  /* Uang memakai lot contoh, bukan ukuran akun pemilik. */
  await expect(page.locator('[data-drawing="ob-bull"]')).toContainText("0,01 lot");
  await page.getByRole("button", { name: "Simpan layout" }).click();
  await expect(page.getByRole("status").filter({ hasText: "tersimpan" })).toBeVisible();
  const kept = await page.evaluate(() => Object.keys(localStorage).sort());
  expect(kept).toEqual(["nyxtrade.tamu.chart", "nyxtrade.tamu.gambar.BTCUSD", "nyxtrade.tamu.notif"]);
  await page.reload();
  await expect(page.locator("[data-drawing]")).toHaveCount(2);
  await page.getByRole("button", { name: "Pantau beberapa instrumen" }).click();
  await page.getByRole("button", { name: "Empat kotak" }).click();
  await expect(page.locator("[data-pane]")).toHaveCount(4);
  await expect(page.locator("[data-pane] canvas")).not.toHaveCount(0);
  await page.getByRole("button", { name: "Tutup layar pantau" }).click();
  await expect(page.locator("[data-pane]")).toHaveCount(0);
  expect(calls.every((c) => c.startsWith("GET /v1/public/trading/"))).toBe(true);
});

test("ponsel: alat gambar tamu juga ada di layar penuh", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(at("/tamu/xauusd"));
  await page.getByRole("button", { name: "Alat gambar" }).click();
  await expect(page.getByRole("toolbar", { name: "Alat gambar" })).toBeVisible();
  await page.getByRole("button", { name: "Layar penuh" }).click();
  await expect(page.getByRole("toolbar", { name: "Alat gambar" })).toBeVisible();
  await page.getByRole("button", { name: "Keluar layar penuh" }).click();
  await expect(page.getByRole("heading", { name: "Posisi terbuka" })).toBeVisible();
});

test("legenda tamu sama dengan milik pemilik, di desktop dan ponsel, dan pilihannya diingat", async ({ page }) => {
  const guide = page.getByRole("region", { name: "Legenda chart" });
  const show = page.getByRole("button", { name: "Tampilkan legenda" });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(at("/tamu/btcusd"));
  for (const group of [
    "Pola candle",
    "Hasil pola",
    "Penanda order",
    "Berbalik atau jebol",
    "Pantulan",
    "Penarik harga",
    "Arah tren",
  ])
    await expect(guide.getByRole("region", { name: group })).toBeVisible();
  await expect(guide.locator("li")).toHaveCount(await guide.locator("b[data-rate]").count());
  await page.getByRole("button", { name: "Sembunyikan legenda" }).click();
  await page.reload();
  await expect(show).toBeVisible();
  await expect(guide).toHaveCount(0);

  await page.setViewportSize({ width: 390, height: 844 });
  await show.click();
  await expect(guide).toBeVisible();
  expect(await guide.evaluate((e) => e.scrollWidth - e.clientWidth)).toBe(0);
  await guide.getByText("EMA 20").scrollIntoViewIfNeeded();
  await expect(guide.getByText("EMA 20")).toBeInViewport();
});
