import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page, type Route } from "@playwright/test";
import { at, url } from "./base";

/* Mock dipakai bersama, jadi keadaan khusus dipasang per halaman lewat route. */
const json = (status: number, body: unknown) => ({ status, contentType: "application/json", body: JSON.stringify(body) });
const PAGES = [
  ["", "Beranda"],
  ["/pasar", "Pasar"],
  ["/terminal", "Terminal"],
  ["/bot", "Bot"],
  ["/ai", "AI"],
] as const;
const SIZES = [
  [390, 844],
  [768, 1024],
  [834, 1194],
  [1194, 834],
  [1280, 800],
  [1440, 900],
  [1920, 1080],
] as const;
const title = (page: Page, name: string) => page.getByRole("heading", { level: 1, name });
const open = async (page: Page, path: string, size: readonly [number, number] = [1440, 900]) => {
  await page.setViewportSize({ width: size[0], height: size[1] });
  await page.goto(at(path));
};
/** Mengubah sebagian jawaban mock tanpa mengganti keadaan test lain. */
const patch = (page: Page, path: string, change: (body: Record<string, unknown>) => void) =>
  page.route(path, async (r: Route) => {
    const res = await r.fetch();
    const body = (await res.json()) as Record<string, unknown>;
    change(body);
    await r.fulfill({ response: res, json: body });
  });
/** Aksi tulis yang keluar dari halaman. */
const writes = (page: Page) => {
  const list: string[] = [];
  page.on("request", (r) => {
    const path = new URL(r.url()).pathname;
    if (path.startsWith("/v1/trading") && r.method() !== "GET" && !/\/(ws-ticket|mm_hunter\/backtest)$/.test(path))
      list.push(`${r.method()} ${path}`);
  });
  return list;
};

for (const size of SIZES)
  test(`semua layar di ${size[0]} px muat tanpa error dan tanpa meluber`, async ({ page }) => {
    const errors: string[] = [];
    page.on("pageerror", (e) => errors.push(e.message));
    /* Ikon situs baru dipasang bersama manifest di Fase 5. */
    page.on(
      "console",
      (m) => m.type() === "error" && !m.location().url.endsWith("/favicon.ico") && errors.push(`${m.text()} ${m.location().url}`),
    );
    for (const [path, name] of PAGES) {
      await open(page, path, size);
      await expect(title(page, name)).toBeVisible();
      if (path === "/terminal") await expect(page.locator(".ly-chart canvas").first()).toBeVisible();
      await expect(page.getByText("Memuat", { exact: false })).toHaveCount(0);
      const over = await page.evaluate(() => {
        const w = document.documentElement.clientWidth;
        const inside = (e: Element): boolean => {
          for (let p = e.parentElement; p; p = p.parentElement)
            if (getComputedStyle(p).overflowX !== "visible") return p.id === "layar";
          return true;
        };
        return [...document.querySelectorAll("#layar *")]
          .filter((e) => {
            const r = e.getBoundingClientRect();
            return r.width > 0 && (r.right > w + 1 || r.left < -1) && inside(e);
          })
          .map((e) => `${e.tagName}.${e.getAttribute("class")}`);
      });
      expect(over, path).toEqual([]);
    }
    expect(errors).toEqual([]);
  });

for (const theme of ["dark", "light", "exness"])
  for (const size of [SIZES[0], SIZES[2], SIZES[5]])
    test(`axe, semua layar di tema ${theme}, ${size[0]} px`, async ({ page }) => {
      for (const [path, name] of PAGES) {
        await open(page, path, size);
        await expect(title(page, name)).toBeVisible();
        await expect(page.getByText("Memuat", { exact: false })).toHaveCount(0);
        await page.evaluate((t) => (document.documentElement.dataset["theme"] = t), theme);
        const r = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
        expect(r.violations.map((v) => `${path} ${v.id} ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
      }
    });

test("pindah layar tidak memuat ulang halaman dan sambungan harga tetap satu", async ({ page }) => {
  let sockets = 0;
  let refreshes = 0;
  page.on("websocket", () => sockets++);
  page.on("request", (r) => r.url().endsWith("/v1/auth/refresh") && refreshes++);
  await open(page, "");
  await expect(title(page, "Beranda")).toBeVisible();
  for (const [path, name] of PAGES.slice(1)) {
    await page.getByRole("navigation").getByRole("link", { name, exact: true }).click();
    await expect(page).toHaveURL(url(path));
    await expect(title(page, name)).toBeVisible();
  }
  await page.getByRole("link", { name: "Beranda" }).click();
  await page.locator("a.nx-itab", { hasText: "BTCUSD" }).click();
  await expect(page).toHaveURL(/\/terminal$/);
  await expect(page.locator(".ly-chart")).toContainText("BTCUSD");
  expect([sockets, refreshes]).toEqual([1, 1]);
});

test("harga bergerak dari WebSocket, putus, lalu tersambung lagi", async ({ page }) => {
  let block = false;
  const live: { close: () => void }[] = [];
  await page.routeWebSocket(/\/v1\/trading\/ws/, (ws) => {
    if (block) return void ws.close();
    ws.connectToServer();
    live.push({ close: () => ws.close() });
  });
  await open(page, "/pasar");
  const price = page.locator(".num-xl").first();
  await expect(price).toHaveText(/^4\.\d{3},\d{2}$/);
  const before = await price.textContent();
  await expect(price).not.toHaveText(before!);
  await expect(page.locator(".ly-alert")).toHaveCount(0);

  block = true;
  live.forEach((s) => s.close());
  await expect(page.locator(".ly-alert")).toHaveText("Harga langsung terputus. Menyambung ulang.");
  let snapshots = 0;
  page.on("request", (r) => /\/v1\/trading\/(status|positions|account)$/.test(new URL(r.url()).pathname) && snapshots++);
  block = false;
  await expect(page.locator(".ly-alert")).toHaveCount(0, { timeout: 15_000 });
  const after = await price.textContent();
  await expect(price).not.toHaveText(after!);
  expect(snapshots).toBeGreaterThanOrEqual(3);
});

test("offline, harga basi, dan sesi Access habis diberi tahu di layar", async ({ page, context }) => {
  await open(page, "");
  await expect(title(page, "Beranda")).toBeVisible();
  await context.setOffline(true);
  await expect(page.locator(".ly-alert")).toContainText("Anda sedang offline");
  await context.setOffline(false);
  await expect(page.locator(".ly-alert")).toHaveCount(0, { timeout: 15_000 });

  await page.routeWebSocket(/\/v1\/trading\/ws/, () => undefined);
  await patch(page, "**/v1/trading/status", (b) => Object.assign(b["quote"] as object, { isStale: true }));
  await page.reload();
  await expect(page.locator(".ly-alert")).toContainText("Harga basi.");

  await page.route("**/v1/trading/**", (r) =>
    r.fulfill({ status: 302, headers: { location: "https://contoh.cloudflareaccess.com/login" } }),
  );
  await page.reload();
  await expect(page.locator(".ly-alert")).toContainText("Sesi Cloudflare Access habis.");
  await expect(page.getByRole("button", { name: "Muat ulang" })).toBeVisible();
});

test("panel gagal, memuat, dan kosong", async ({ page }) => {
  const down = (r: Route) => r.fulfill(json(502, { title: "Trading engine is unavailable" }));
  for (const p of ["positions", "history*", "python-bots", "autopilot/**"]) await page.route(`**/v1/trading/${p}`, down);
  await open(page, "");
  for (const name of ["Posisi", "Performa", "Riwayat", "Bot", "AI Autopilot"])
    await expect(page.getByRole("alert").filter({ hasText: `${name} gagal dimuat` })).toContainText(
      "Trading engine is unavailable",
    );

  await page.unroute("**/v1/trading/positions");
  await page.route("**/v1/trading/positions", (r) => r.fulfill(json(200, { items: [] })));
  await page.getByRole("alert").filter({ hasText: "Posisi gagal dimuat" }).getByRole("button", { name: "Coba lagi" }).click();
  await expect(page.getByText("Tidak ada posisi terbuka. Bot yang aktif tetap memindai pasar.")).toBeVisible();

  for (const p of ["history*", "python-bots", "autopilot/**"]) await page.unroute(`**/v1/trading/${p}`, down);
  let release = () => {};
  const gate = new Promise<void>((done) => (release = done));
  await page.route("**/v1/trading/history*", async (r) => {
    await gate;
    await r.fulfill(json(200, { items: [] }));
  });
  await page.reload();
  await expect(page.getByText("Memuat riwayat")).toBeVisible();
  release();
  await expect(page.getByText("Belum ada trade yang ditutup.")).toBeVisible();
});

for (const size of [SIZES[0], SIZES[5]])
  test(`semua layar tetap terbuka saat engine tidak menjawab, ${size[0]} px`, async ({ page }) => {
    const errors: string[] = [];
    page.on("pageerror", (e) => errors.push(e.message));
    await page.route("**/v1/trading/**", (r) => r.fulfill(json(502, { title: "Trading engine is unavailable" })));
    for (const [path, name] of PAGES) {
      await open(page, path, size);
      await expect(title(page, name)).toBeVisible();
      await expect(page.getByText("gagal dimuat").first()).toBeVisible();
    }
    await open(page, "", size);
    await page.locator(".nx-profile-btn").click();
    await expect(page.getByRole("button", { name: "Keluar" })).toBeVisible();
    expect(errors).toEqual([]);
  });

test("membuka layar dan dialog tidak mengirim aksi apa pun", async ({ page }) => {
  const sent = writes(page);
  for (const size of [SIZES[0], SIZES[2], SIZES[5]])
    for (const [path, name] of PAGES) {
      await open(page, path, size);
      await expect(title(page, name)).toBeVisible();
      await expect(page.getByText("Memuat", { exact: false })).toHaveCount(0);
    }
  await open(page, "/terminal", SIZES[0]);
  for (const [button, label] of [
    ["Atur SL/TP", "Atur SL dan TP"],
    ["Tutup", "Tutup posisi"],
  ] as const) {
    await page.locator("article.nx-pos").first().getByRole("button", { name: button, exact: true }).click();
    const box = page.getByRole("dialog", { name: label });
    await expect(box).toBeVisible();
    const r = await new AxeBuilder({ page }).include('[role="dialog"]').withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
    expect(r.violations.map((v) => `${label} ${v.id}`)).toEqual([]);
    await page.keyboard.press("Escape");
    await expect(box).toHaveCount(0);
  }
  await open(page, "", SIZES[5]);
  await page.getByRole("button", { name: "Hentikan semua bot" }).click();
  const r = await new AxeBuilder({ page }).include('[role="dialog"]').withTags(["wcag2a", "wcag2aa", "wcag21aa"]).analyze();
  expect(r.violations.map((v) => v.id)).toEqual([]);
  await page.getByRole("button", { name: "Batal" }).click();
  expect(sent).toEqual([]);
});

for (const [width, height] of [
  [768, 1024],
  [834, 1194],
  [1194, 834],
  [1280, 800],
] as const)
  test(`bilah instrumen muat dan tidak tertutup pemilih akun, ${width} px`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await page.goto(at("/terminal"));
    const tabs = page.locator(".nx-itabs");
    await expect(tabs.getByRole("button", { name: /EURUSD/ })).toBeVisible();
    await expect.poll(() => tabs.evaluate((e) => e.scrollWidth - e.clientWidth)).toBe(0);
    /* Lebar huruf sedikit berbeda antar perangkat, jadi harus ada ruang sisa. */
    const spare = await tabs.evaluate((e) => {
      const bar = e.parentElement!.closest(".nx-topbar")!;
      const gap = [...bar.children].find((x) => x.classList.contains("nx-grow"))!;
      return gap.getBoundingClientRect().width;
    });
    expect(spare).toBeGreaterThanOrEqual(6);
    const [a, b] = [await tabs.boundingBox(), await page.locator(".nx-profile-btn").boundingBox()];
    expect(a!.x + a!.width).toBeLessThanOrEqual(b!.x);
  });

test("melihat instrumen lain tidak mengubah instrumen aktif", async ({ page }) => {
  const sent = writes(page);
  await open(page, "/terminal");
  await page
    .getByRole("button", { name: /BTCUSD/ })
    .first()
    .click();
  await expect(page.locator(".ly-chart")).toContainText("BTCUSD · M5");
  await expect(page.getByRole("button", { name: "Jadikan BTCUSD aktif" })).toBeVisible();
  await expect(page.getByRole("group", { name: "Order cepat" }).getByRole("button", { name: /^Buy/ })).toBeDisabled();
  await expect(page.locator(".ly-chart")).not.toContainText("AI Buy");
  expect(sent).toEqual([]);
});

test("label Live terlihat di setiap layar saat akun real", async ({ page }) => {
  await patch(page, "**/v1/trading/status", (b) => (b["mode"] = "real"));
  await page.routeWebSocket(/\/v1\/trading\/ws/, () => undefined);
  for (const size of [SIZES[0], SIZES[2], SIZES[5]])
    for (const [path, name] of PAGES) {
      await open(page, path, size);
      await expect(title(page, name)).toBeVisible();
      await expect(
        page.getByText("Live", { exact: true }).filter({ visible: true }).and(page.locator(".nx-mode, .nx-mode *")).first(),
      ).toBeVisible();
    }
  for (const size of [SIZES[0], SIZES[2], SIZES[5]]) {
    await open(page, "/terminal", size);
    await page.getByRole("button", { name: "Layar penuh" }).click();
    await expect(page.locator(".nx-mode").filter({ hasText: "Live" }).first()).toBeVisible();
  }
});

test("alat gambar: buat, urungkan, ulangi, simpan, hapus", async ({ page }) => {
  await open(page, "/terminal");
  const chart = page.locator(".ly-chart");
  const drawn = (n: number) => expect(chart.getByRole("img", { name: `${n} gambar di chart` })).toBeVisible();
  await drawn(0);
  const box = (await chart.locator("canvas").first().boundingBox())!;
  const drag = async (tool: string, [x1, y1]: number[], [x2, y2]: number[]) => {
    await page.getByRole("button", { name: tool, exact: true }).click();
    await page.mouse.move(box.x + x1!, box.y + y1!);
    await page.mouse.down();
    await page.mouse.move(box.x + x2!, box.y + y2!, { steps: 4 });
    await page.mouse.up();
  };
  const tools = await page
    .getByRole("toolbar", { name: /gambar/i })
    .getByRole("button")
    .evaluateAll((l) => l.map((b) => b.getAttribute("aria-label")!));
  const shapes = tools.slice(1, 7);
  for (const [i, t] of shapes.entries()) {
    await drag(t, [100 + i * 40, 120], [180 + i * 40, 220]);
    await drawn(i + 1);
  }
  await page.getByRole("button", { name: "Urungkan gambar" }).click();
  await drawn(5);
  await page.getByRole("button", { name: "Ulangi gambar" }).click();
  await drawn(6);
  await page.reload();
  await drawn(6);
  expect(await page.evaluate(() => Object.keys(localStorage).every((k) => k.startsWith("nyxtrade.")))).toBe(true);
  await drag(tools[7]!, [120, 120], [260, 200]);
  await expect(chart).toContainText(/candle/);
  await drawn(6);
  await page.getByRole("button", { name: /^Hapus/ }).click();
  await drawn(0);
});

test("order di chart: garis SL dan TP hanya muncul setelah order dipilih", async ({ page }) => {
  await open(page, "/terminal");
  const chart = page.locator(".ly-chart");
  await expect(chart).toContainText("MM");
  await expect(chart).not.toContainText("4.471,20");
  await page.locator(".nx-rowpick").first().click();
  await expect(chart).toContainText("4.471,20");
  await expect(page.getByRole("heading", { name: "Rencana order" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("heading", { name: "Rencana order" })).toHaveCount(0);
  await expect(chart).not.toContainText("4.471,20");
});

test("mobile: lembar bawah menahan fokus, Esc menutup, dan layar penuh", async ({ page }) => {
  await open(page, "/terminal", [390, 844]);
  for (const [button, label] of [
    ["Order lengkap", "Order baru"],
    ["Indikator", "Indikator"],
    ["Pengaturan chart", "Pengaturan chart"],
    ["Kalender ekonomi", "Kalender ekonomi"],
  ] as const) {
    const from = page.getByRole("button", { name: button }).first();
    await from.click();
    const box = page.getByRole("dialog", { name: label });
    await expect(box).toBeFocused();
    expect(await page.locator(".ly-body").evaluate((e) => (e as HTMLElement).inert)).toBe(true);
    await page.keyboard.press("Escape");
    await expect(box).toHaveCount(0);
    await expect(from).toBeFocused();
  }
  await page.locator(".ly-pick").click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: /ETHUSD/ })
    .click();
  await expect(page.locator(".ly-chart")).toContainText("ETHUSD");
  await page.getByRole("button", { name: "Layar penuh" }).click();
  await expect(page.getByRole("navigation", { name: "Navigasi utama" })).toHaveCount(0);
  await page.getByRole("button", { name: "Keluar layar penuh" }).click();
  await expect(page.getByRole("navigation", { name: "Navigasi utama" })).toBeVisible();
});

test("notifikasi, log audit, dan keluar", async ({ page }) => {
  await open(page, "", [390, 844]);
  await page.getByRole("button", { name: "Notifikasi" }).click();
  await expect(page.getByRole("dialog", { name: "Notifikasi" })).toBeVisible();
  await page.getByRole("button", { name: "Tutup panel" }).click();
  await page.goto(at("/bot"));
  await page.getByRole("button", { name: /audit/i }).nth(1).click();
  await expect(page.getByRole("dialog", { name: "Log audit MM Hunter" })).toContainText("Sweep Low Asia");
  await page.keyboard.press("Escape");
  await page.goto(at());
  await page.locator(".nx-profile-btn").click();
  await page.route("**/v1/auth/logout", (r) => r.fulfill({ status: 204 }));
  await page.route("**/v1/auth/refresh", (r) => r.fulfill(json(401, { code: "unauthenticated" })));
  await page.getByRole("button", { name: "Keluar" }).click();
  await expect(page).toHaveURL(/\/login$/);
});
