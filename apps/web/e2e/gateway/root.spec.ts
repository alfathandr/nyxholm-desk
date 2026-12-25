import { expect, test, type Page } from "@playwright/test";
import { addPasskeyDevice } from "../passkey";

/**
 * Aplikasi di root hostnya sendiri, di depan gateway asli tanpa web lama. Gateway menerima http://localhost:3100.
 * Dijalankan bila build tidak memakai NYXTRADE_BASE_PATH.
 */
const home = (page: Page) => page.getByRole("heading", { name: "Beranda" });
const enter = (page: Page) => page.getByRole("button", { name: "Masuk dengan passkey" });

/** Pendaftaran passkey ada di Nyxholm lama, jadi di sini lewat API gateway langsung. */
async function register(page: Page): Promise<void> {
  await addPasskeyDevice(page.context(), page);
  /* Aplikasi melarang pembuatan passkey lewat Permissions-Policy, jadi pendaftaran memakai halaman kosong. */
  await page.route("**/__daftar", (r) => r.fulfill({ contentType: "text/html", body: "<title>Daftar</title>" }));
  await page.goto("/__daftar");
  await page.evaluate(async () => {
    const post = async (path: string, body?: unknown) => {
      const r = await fetch(`/v1/auth/passkey/register/${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        ...(body ? { body: JSON.stringify(body) } : {}),
      });
      if (!r.ok) throw new Error(`${path} ${r.status} ${await r.text()}`);
      return r.json();
    };
    const { publicKey } = await post("begin", { deviceLabel: "Uji" });
    const made = (await navigator.credentials.create({
      publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(publicKey),
    })) as PublicKeyCredential;
    await post("finish", { deviceLabel: "Uji", credential: made.toJSON() });
  });
  await page.context().clearCookies();
}

test.beforeEach(async ({ request }) => {
  expect((await request.post("/__e2e/reset")).status()).toBe(204);
});

test("belum masuk ke /login, setelah masuk ke /, dan kunjungan berikutnya langsung ke /", async ({ page }) => {
  await register(page);
  await page.goto("/");
  await expect(page).toHaveURL("http://localhost:3100/login");
  await enter(page).click();
  await expect(home(page)).toBeVisible();
  await expect(page).toHaveURL("http://localhost:3100/");

  await page.reload();
  await expect(home(page)).toBeVisible();
  await expect(page).toHaveURL("http://localhost:3100/");
  await page.goto("/login");
  await expect(home(page)).toBeVisible();
  await expect(page).toHaveURL("http://localhost:3100/");

  await page.locator(".nx-profile-btn").click();
  await page.getByRole("button", { name: "Keluar" }).click();
  await expect(page).toHaveURL("http://localhost:3100/login");
});

test("host yang belum diterima gateway: tetap ke /login, dan alasannya disebut", async ({ page }) => {
  await register(page);
  const refresh = page.waitForResponse("**/v1/auth/refresh");
  await page.goto("http://127.0.0.1:3100/");
  expect((await refresh).status()).toBe(403);
  await expect(page).toHaveURL("http://127.0.0.1:3100/login");
  const alert = page.locator("main").getByRole("alert");
  await enter(page).click();
  await expect(alert).toHaveText("Server Nyxholm belum menerima login dari alamat ini.");
  await page.getByRole("button", { name: "Masuk dari perangkat lain" }).click();
  await expect(alert).toHaveText("Server Nyxholm belum menerima login dari alamat ini.");
});
