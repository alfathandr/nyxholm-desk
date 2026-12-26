import { expect, test, type Browser, type BrowserContext, type Page } from "@playwright/test";
import { at, url } from "../base";
import { storageDump } from "../storage";

/**
 * Aplikasi di depan gateway asli dan PostgreSQL, tanpa engine. Dijalankan lewat scripts/uji-gateway.sh, yang membuat
 * admin dengan perintah server. Cookie, origin, pembatas percobaan, dan pencabutan sesi di sini semuanya asli.
 */
const DAY = 86_400;
const ADMIN = "pemilik@example.com";
const PASSWORD = process.env["NYX_UJI_PASSWORD"]!;
const home = (page: Page) => page.getByRole("heading", { level: 1, name: "Beranda" });
const waiting = (page: Page) => page.getByRole("heading", { name: "Akun trading Anda belum disiapkan" });
const enter = (page: Page) => page.getByRole("button", { name: "Masuk", exact: true });
const alert = (page: Page) => page.locator("main").getByRole("alert");
const cookie = async (context: BrowserContext) => (await context.cookies()).find((c) => c.name === "nx_rt");

/** Setiap browser datang dari alamat sendiri, supaya pembatas per IP satu test tidak mengenai test lain. */
let address = 0;
const open = (browser: Browser) =>
  browser.newContext({
    baseURL: "http://localhost:3100",
    locale: "id-ID",
    extraHTTPHeaders: { "CF-Connecting-IP": `192.0.2.${++address}` },
  });
async function login(page: Page, email = ADMIN, password = PASSWORD, keep = true): Promise<void> {
  await page.goto(at("/login"));
  await expect(enter(page)).toBeEnabled();
  await page.getByRole("checkbox", { name: "Ingat perangkat ini" }).setChecked(keep);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await enter(page).click();
}
/** Admin membuat pengguna lewat halaman Pengguna, seperti yang dilakukan pemilik. */
async function invite(admin: Page, name: string): Promise<{ email: string; password: string }> {
  await admin.goto(at("/pengguna"));
  const form = admin.getByRole("form", { name: "Tambah pengguna" });
  const email = `${name.toLowerCase()}@example.com`;
  await form.getByLabel("Nama").fill(name);
  await form.getByLabel("Email").fill(email);
  await form.getByRole("button", { name: "Buat password acak" }).click();
  const password = await form.getByLabel("Password", { exact: true }).inputValue();
  await form.getByRole("button", { name: "Buat akun" }).click();
  await expect(form.getByRole("status")).toContainText(`Akun untuk ${email} dibuat.`);
  return { email, password };
}

test("login, umur sesi, muat ulang, dan token hanya di memori", async ({ browser }) => {
  for (const [keep, days] of [
    [true, 30],
    [false, 7],
  ] as const) {
    const context = await open(browser);
    const page = await context.newPage();
    await page.goto(at());
    await expect(page).toHaveURL(url("/login"));
    const answer = page.waitForResponse("**/v1/auth/login");
    await login(page, ADMIN, PASSWORD, keep);
    const { accessToken } = (await (await answer).json()) as { accessToken: string };
    await expect(home(page)).toBeVisible();
    await expect(page).toHaveURL(url());

    const c = (await cookie(context))!;
    expect(c).toMatchObject({ httpOnly: true, secure: true, sameSite: "Strict", path: "/v1/auth" });
    const left = c.expires - Date.now() / 1000;
    expect(left).toBeGreaterThan((days - 1) * DAY);
    expect(left).toBeLessThanOrEqual(days * DAY);
    expect(accessToken.length).toBeGreaterThan(20);
    const dump = await storageDump(page);
    for (const secret of [accessToken, c.value, PASSWORD]) expect(dump).not.toContain(secret);

    await page.reload();
    await expect(home(page)).toBeVisible();
    await page.goto(at("/login"));
    await expect(home(page)).toBeVisible();
    await context.close();
  }
});

test("dua tab dimuat ulang bersamaan tanpa kehilangan sesi, juga saat refresh bertabrakan", async ({ browser, request }) => {
  test.setTimeout(120_000);
  const context = await open(browser);
  const [a, b] = [await context.newPage(), await context.newPage()];
  await login(a);
  await expect(home(a)).toBeVisible();
  await b.goto(at());
  await expect(home(b)).toBeVisible();
  const visited: string[] = [];
  for (const p of [a, b]) p.on("framenavigated", (f) => visited.push(new URL(f.url()).pathname));
  for (let i = 0; i < 12; i++) {
    await Promise.all([a.reload(), b.reload()]);
    await Promise.all([a, b].map((p) => expect(home(p)).toBeVisible()));
  }
  expect(visited.filter((p) => p.endsWith("/login"))).toEqual([]);

  /* Server sudah memutar cookie, tetapi jawabannya hilang karena tab ditutup. Tab lain mencoba lagi. */
  await request.post("/__tunda?ms=1800");
  const first = a.waitForRequest("**/v1/auth/refresh");
  void a.reload().catch(() => undefined);
  await first;
  await b.waitForTimeout(200);
  await b.reload();
  await expect(home(b)).toBeVisible();
  await expect(home(a)).toBeVisible();
  await context.close();
});

test("keluar berlaku di semua tab, dan masuk di satu tab memulihkan yang lain", async ({ browser }) => {
  const context = await open(browser);
  const [a, b] = [await context.newPage(), await context.newPage()];
  await login(a);
  await expect(home(a)).toBeVisible();
  await b.goto(at());
  await expect(home(b)).toBeVisible();
  await a.locator(".nx-profile-btn").click();
  await a.getByRole("button", { name: "Keluar", exact: true }).click();
  for (const p of [a, b]) await expect(p).toHaveURL(url("/login"));
  expect(await cookie(context)).toBeUndefined();
  await login(a);
  await expect(home(a)).toBeVisible();
  await expect(home(b)).toBeVisible();
  await context.close();
});

test("admin membuat pengguna, pengguna itu masuk, lalu dinonaktifkan dan langsung keluar", async ({ browser }) => {
  const [mine, his] = [await open(browser), await open(browser)];
  const [admin, friend] = [await mine.newPage(), await his.newPage()];
  await login(admin);
  await expect(home(admin)).toBeVisible();
  const made = await invite(admin, "Budi");

  await login(friend, made.email, made.password);
  await expect(waiting(friend)).toBeVisible();
  /* Yang menolak adalah gateway, bukan hanya layar yang disembunyikan. */
  const status = await friend.evaluate(async () => {
    const r = await fetch("/v1/auth/refresh", { method: "POST" });
    const { accessToken } = (await r.json()) as { accessToken: string };
    const at = async (path: string) => (await fetch(path, { headers: { Authorization: `Bearer ${accessToken}` } })).status;
    return { users: await at("/v1/users"), ai: await at("/v1/trading/autopilot/state"), positions: await at("/v1/trading/positions") };
  });
  expect(status).toEqual({ users: 403, ai: 403, positions: 409 });

  await admin.reload();
  const card = admin.getByRole("region", { name: "Budi", exact: true });
  await card.getByRole("button", { name: "Nonaktifkan" }).click();
  await card.getByRole("button", { name: "Nonaktifkan Budi" }).click();
  await expect(card.locator(".nx-pill")).toHaveText("Nonaktif");
  await friend.reload();
  await expect(friend).toHaveURL(url("/login"));
  await login(friend, made.email, made.password);
  await expect(alert(friend)).toHaveText("Email atau password salah.");

  await card.getByRole("button", { name: "Aktifkan" }).click();
  await expect(card.locator(".nx-pill")).toHaveText("Aktif");
  await login(friend, made.email, made.password);
  await expect(waiting(friend)).toBeVisible();
  await mine.close();
  await his.close();
});

test("ganti password dan reset oleh admin memutus sesi yang lama", async ({ browser }) => {
  const [mine, laptop, phone] = [await open(browser), await open(browser), await open(browser)];
  const [admin, one, two] = [await mine.newPage(), await laptop.newPage(), await phone.newPage()];
  await login(admin);
  await expect(home(admin)).toBeVisible();
  const made = await invite(admin, "Citra");
  for (const p of [one, two]) {
    await login(p, made.email, made.password);
    await expect(waiting(p)).toBeVisible();
  }
  await one.goto(at("/akun"));
  await expect(one.getByRole("region", { name: "Perangkat yang masuk" }).getByRole("button", { name: /^Keluarkan .+, masuk/ })).toHaveCount(1);
  const form = one.getByRole("form", { name: "Ganti password" });
  await form.getByLabel("Password sekarang").fill(made.password);
  await form.getByLabel("Password baru").fill("password-pilihan-citra");
  await form.getByRole("button", { name: "Simpan password baru" }).click();
  await expect(form.getByRole("status")).toContainText("Password diganti.");
  await two.reload();
  await expect(two).toHaveURL(url("/login"));
  await one.reload();
  await expect(form).toBeVisible();

  await admin.reload();
  const card = admin.getByRole("region", { name: "Citra", exact: true });
  await card.getByRole("button", { name: "Reset password" }).click();
  await card.getByLabel("Password", { exact: true }).fill("password-dari-admin");
  await card.getByRole("button", { name: "Simpan password baru" }).click();
  await expect(card.getByRole("status")).toContainText("Password diganti.");
  await one.reload();
  await expect(one).toHaveURL(url("/login"));
  await login(one, made.email, "password-pilihan-citra");
  await expect(alert(one)).toHaveText("Email atau password salah.");
  await login(one, made.email, "password-dari-admin");
  await expect(waiting(one)).toBeVisible();
  for (const c of [mine, laptop, phone]) await c.close();
});

test("salah lima kali dikunci dengan jeda, dan jawabannya sama untuk email yang tidak terdaftar", async ({ browser }) => {
  for (const email of [ADMIN, "tidak-ada@example.com"]) {
    const context = await open(browser);
    const page = await context.newPage();
    await login(page, email, "password-yang-salah");
    for (let i = 0; i < 4; i++) {
      await expect(alert(page)).toHaveText("Email atau password salah.");
      await expect(enter(page)).toBeEnabled();
      const answer = page.waitForResponse("**/v1/auth/login");
      await enter(page).click();
      expect((await answer).status()).toBe(401);
    }
    await expect(enter(page)).toBeEnabled();
    await enter(page).click();
    await expect(alert(page)).toHaveText(/^Terlalu banyak percobaan\. Coba lagi dalam (\d+ detik|1 menit)\.$/);
    await context.close();
  }
});

/* Nama ini selalu menuju komputer sendiri, lewat IPv4 atau IPv6 mana pun yang dipakai `localhost`. */
test("host yang tidak diterima gateway: tetap ke /login, dan alasannya disebut", async ({ page }) => {
  const refresh = page.waitForResponse("**/v1/auth/refresh");
  await page.goto(`http://lain.localhost:3100${at()}`);
  expect((await refresh).status()).toBe(403);
  await expect(page).toHaveURL(`http://lain.localhost:3100${at("/login")}`);
  await expect(alert(page)).toHaveText("Server Nyxholm belum menerima login dari alamat ini.");
});
