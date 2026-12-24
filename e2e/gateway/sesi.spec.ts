import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import { addPasskeyDevice, storageDump } from "../passkey";

/**
 * Aplikasi ini dan Nyxholm lama di satu origin, di depan gateway asli (mode e2e).
 * Dijalankan hanya bila NYX_GATEWAY_BIN dan NYX_LAMA_DIR diisi, lihat scripts/satu-origin.mjs.
 */
const DAY = 86_400;
const home = (page: Page) => page.getByRole("heading", { name: "Beranda" });
const enter = (page: Page) => page.getByRole("button", { name: "Masuk dengan passkey" });
const cookie = async (context: BrowserContext) => (await context.cookies()).find((c) => c.name === "nx_rt");

/** Daftarkan passkey pertama lewat onboarding Nyxholm lama. Setelah ini browser sudah punya sesi. */
async function register(page: Page): Promise<void> {
  await addPasskeyDevice(page.context(), page);
  await page.goto("/onboarding");
  await page.getByLabel("Device name").fill("Uji");
  await page.getByRole("button", { name: "Register passkey" }).click();
  await expect(page.getByRole("heading", { name: "Connect your Google account" })).toBeVisible();
}

test.beforeEach(async ({ request }) => {
  expect((await request.post("/__e2e/reset")).status()).toBe(204);
});

test("belum ada passkey: arahkan ke Nyxholm, lalu sesi dari sana langsung berlaku", async ({ page }) => {
  await page.goto("/nyxtrade");
  await expect(page.getByRole("link", { name: "Buka Nyxholm" })).toBeVisible();
  await register(page);
  await page.goto("/nyxtrade/masuk");
  await expect(home(page)).toBeVisible();
});

test("login passkey, umur sesi, muat ulang, dan token hanya di memori", async ({ page, context }) => {
  await register(page);
  for (const [keep, days] of [
    [true, 30],
    [false, 7],
  ] as const) {
    await context.clearCookies();
    await page.goto("/nyxtrade");
    await expect(page).toHaveURL(/\/nyxtrade\/masuk$/);
    await expect(enter(page)).toBeEnabled();
    await page.getByRole("checkbox", { name: "Ingat perangkat ini" }).setChecked(keep);
    const answer = page.waitForResponse("**/v1/auth/passkey/login/finish");
    await enter(page).click();
    const { accessToken } = (await (await answer).json()) as { accessToken: string };
    await expect(home(page)).toBeVisible();

    const c = (await cookie(context))!;
    expect(c).toMatchObject({ httpOnly: true, secure: true, sameSite: "Strict", path: "/v1/auth" });
    const left = c.expires - Date.now() / 1000;
    expect(left).toBeGreaterThan((days - 1) * DAY);
    expect(left).toBeLessThanOrEqual(days * DAY);
    expect(accessToken.length).toBeGreaterThan(20);
    const dump = await storageDump(page);
    expect(dump).not.toContain(accessToken);
    expect(dump).not.toContain(c.value);

    await page.reload();
    await expect(home(page)).toBeVisible();
  }
});

test("passkey yang tidak dikenal ditolak, lalu dikunci setelah lima kali", async ({ page, context }) => {
  await register(page);
  await context.clearCookies();
  const cdp = await context.newCDPSession(page);
  await cdp.send("WebAuthn.enable");
  await page.goto("/nyxtrade/masuk");
  /* Tanda tangan dirusak di perjalanan, jadi gateway sendiri yang menolak. */
  await page.route("**/v1/auth/passkey/login/finish", async (r) => {
    const body = r.request().postDataJSON() as { credential: { response: { signature: string } } };
    const s = body.credential.response.signature;
    body.credential.response.signature = s.slice(0, -6) + (s.endsWith("AAAAAA") ? "BBBBBB" : "AAAAAA");
    await r.continue({ postData: JSON.stringify(body) });
  });
  const alert = page.locator("main").getByRole("alert");
  for (let i = 0; i < 5; i++) {
    const answer = page.waitForResponse("**/v1/auth/passkey/login/finish");
    await enter(page).click();
    expect((await answer).status()).toBe(401);
    await expect(alert).toHaveText("Passkey tidak dikenali.");
    await expect(enter(page)).toBeEnabled();
  }
  await enter(page).click();
  await expect(alert).toHaveText(/^Terlalu banyak percobaan\. Coba lagi dalam (\d+ detik|1 menit)\.$/);
});

test("dua aplikasi dan dua tab dimuat ulang bersamaan tanpa kehilangan sesi", async ({ page, context }) => {
  test.setTimeout(120_000);
  await register(page);
  const [a, b] = [await context.newPage(), await context.newPage()];
  await Promise.all([a.goto("/nyxtrade"), b.goto("/nyxtrade")]);
  await Promise.all([home(a), home(b)].map((h) => expect(h).toBeVisible()));

  const visited: string[] = [];
  for (const p of [a, b]) p.on("framenavigated", (f) => visited.push(new URL(f.url()).pathname));
  for (let i = 0; i < 12; i++) {
    await Promise.all([page.reload(), a.reload(), b.reload()]);
    await Promise.all([home(a), home(b)].map((h) => expect(h).toBeVisible()));
  }
  expect(visited.filter((p) => p.endsWith("/masuk"))).toEqual([]);
  /* Sesi tidak dicabut di server: aplikasi lama juga masih masuk. */
  await page.goto("/onboarding");
  await expect(page.getByRole("heading", { name: "Connect your Google account" })).toBeVisible();
});

test("refresh bertabrakan dengan aplikasi lama: dicoba lagi, sesi tidak dicabut", async ({ page, context, request }) => {
  await register(page);
  const a = await context.newPage();
  const statuses: number[] = [];
  a.on("response", (r) => {
    if (r.url().endsWith("/v1/auth/refresh")) statuses.push(r.status());
  });
  await request.post("/__tunda?ms=1800");
  /* Aplikasi lama memutar cookie lebih dulu, tetapi jawabannya tertahan. */
  const first = page.waitForRequest("**/v1/auth/refresh");
  const reloaded = page.reload();
  await first;
  await a.waitForTimeout(200);
  await a.goto("/nyxtrade");
  await expect(home(a)).toBeVisible();
  await reloaded;
  expect(statuses[0]).toBe(409);
  expect(statuses.at(-1)).toBe(200);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Connect your Google account" })).toBeVisible();
});

test("keluar berlaku untuk kedua aplikasi dan semua tab", async ({ page, context }) => {
  await register(page);
  const [a, b] = [await context.newPage(), await context.newPage()];
  await Promise.all([a.goto("/nyxtrade"), b.goto("/nyxtrade")]);
  await expect(home(b)).toBeVisible();
  await a.locator(".nx-profile-btn").click();
  await a.getByRole("button", { name: "Keluar" }).click();
  await expect(enter(a)).toBeEnabled();
  await expect(enter(b)).toBeEnabled();
  expect(await cookie(context)).toBeUndefined();
  await page.goto("/");
  await expect(page).toHaveURL(/\/login$/);

  /* Masuk di satu tab memulihkan tab lain dan aplikasi lama. */
  await addPasskeyDevice(context, a);
  await page.getByRole("button", { name: "Continue with passkey" }).click();
  await expect(page).not.toHaveURL(/\/login$/);
  await b.reload();
  await expect(home(b)).toBeVisible();

  /* Keluar dari aplikasi lama: permintaan berikutnya dari sini ditolak dan kembali ke layar masuk. */
  const token = page.waitForRequest((r) => r.url().includes("/v1/") && !!r.headers()["authorization"]);
  await page.reload();
  const bearer = (await token).headers()["authorization"]!;
  await page.evaluate((h) => fetch("/v1/auth/logout", { method: "POST", headers: { Authorization: h } }), bearer);
  await b.reload();
  await expect(enter(b)).toBeEnabled();
});

test("masuk dari perangkat lain: disetujui, ditolak, dan dibatalkan", async ({ page, browser }) => {
  await register(page);
  const other = await browser.newContext({ baseURL: "http://localhost:3100", locale: "id-ID" });
  const pc = await other.newPage();
  await pc.goto("/nyxtrade/masuk");
  const start = async () => {
    const answer = pc.waitForResponse("**/v1/auth/device/start");
    await pc.getByRole("button", { name: /Masuk dari perangkat lain|Buat kode baru/ }).click();
    const d = (await (await answer).json()) as { userCode: string; approveKey: string };
    await expect(pc.getByText(d.userCode)).toBeVisible();
    return d;
  };

  const refused = await start();
  await page.goto(`/login/approve?t=${refused.approveKey}`);
  await page.getByRole("button", { name: "Deny" }).click();
  await expect(pc.getByRole("alert").filter({ hasText: "Permintaan ditolak dari perangkat lain." })).toBeVisible();

  const dropped = await start();
  await pc.getByRole("button", { name: "Kembali" }).click();
  await expect(enter(pc)).toBeVisible();
  await expect.poll(async () => (await page.request.get(`/v1/auth/device/info?t=${dropped.approveKey}`)).status()).toBe(404);

  const ok = await start();
  await page.goto(`/login/approve?t=${ok.approveKey}`);
  await expect(page.getByTestId("approve-confirm-code")).toHaveText(ok.userCode);
  await page.getByRole("button", { name: "Approve with passkey" }).click();
  await expect(home(pc)).toBeVisible();
  const c = (await other.cookies()).find((x) => x.name === "nx_rt")!;
  expect(c.expires - Date.now() / 1000).toBeGreaterThan(29 * DAY);
  await other.close();
});
