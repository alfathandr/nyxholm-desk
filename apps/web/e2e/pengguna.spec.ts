import AxeBuilder from "@axe-core/playwright";
import { expect, test as base, type Page } from "@playwright/test";
import type { MockServer } from "../tests/mock/server";
import { at, url } from "./base";
import { ownServer } from "./server";

const test = base.extend<{ mock: MockServer }>({
  mock: async ({ page }, give) => {
    const mock = await ownServer(page);
    await give(mock);
    await mock.close();
  },
});
const SIZES = [
  [390, 844],
  [834, 1194],
  [1194, 834],
  [1440, 900],
] as const;
const SCREENS = [
  ["", "Beranda"],
  ["/pasar", "Pasar"],
  ["/terminal", "Terminal"],
  ["/bot", "Bot"],
] as const;
const title = (page: Page, name: string) => page.getByRole("heading", { level: 1, name });
const card = (page: Page, name: string) => page.getByRole("region", { name, exact: true });
/** Akun pengguna biasa tidak pernah berisi order dari AI Autopilot, jadi contohnya dianggap order manual. */
const friend = (mock: MockServer, over = {}) =>
  mock.edit((s) => {
    Object.assign(s.user, { id: "u-2", name: "Teman Satu", role: "user", bots: ["mm_hunter"], ...over });
    for (const x of [...s.positions, ...s.history]) if (x.botId === "ai_autopilot") x.botId = "manual";
  });
/** Panggilan yang ditolak gateway untuk pengguna biasa. Layar tidak boleh memintanya sama sekali. */
const FORBIDDEN = /^\/(users|trading\/(autopilot|chat|events)|trading\/python-bots\/[^/]+\/ai-autopilot)(\/|$)/;
const forbidden = (mock: MockServer) => mock.calls().filter((c) => FORBIDDEN.test(c.path));
const axe = async (page: Page) => {
  const r = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
  expect(r.violations.map((v) => `${v.id} ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
};

test.describe("admin", () => {
  test("membuat pengguna dengan password acak dan izin bot", async ({ page, mock }) => {
    await page.goto(at());
    await page.locator(".nx-profile-btn").click();
    await page.getByRole("button", { name: "Pengguna", exact: true }).click();
    await expect(page).toHaveURL(url("/pengguna"));
    const form = page.getByRole("form", { name: "Tambah pengguna" });
    await form.getByLabel("Nama").fill("Teman Baru");
    await form.getByLabel("Email").fill("baru@example.com");
    const save = form.getByRole("button", { name: "Buat akun" });
    await form.getByLabel("Password", { exact: true }).fill("pendek");
    await expect(save).toBeDisabled();
    await form.getByRole("button", { name: "Buat password acak" }).click();
    const password = await form.getByLabel("Password", { exact: true }).inputValue();
    expect(password).toMatch(/^[A-Za-z2-9]{16}$/);
    await form.getByRole("switch", { name: "Trend Runner" }).click();
    await save.click();
    await expect(form.getByRole("status")).toContainText("Akun untuk baru@example.com dibuat.");
    await expect(card(page, "Teman Baru")).toContainText("Aktif");
    await expect(card(page, "Teman Baru").getByRole("switch", { name: "Trend Runner" })).toBeChecked();
    const sent = mock.calls().filter((c) => c.path === "/users" && c.method === "POST");
    expect(sent.map((c) => c.body)).toEqual([{ email: "baru@example.com", name: "Teman Baru", password, bots: ["trend_runner"] }]);

    /* Email yang sama ditolak server, dan alasannya tampil. */
    await form.getByLabel("Email").fill("baru@example.com");
    await save.click();
    await expect(form.getByRole("alert")).toHaveText("Email ini sudah dipakai.");
  });

  test("mengatur bot, mereset password, menonaktifkan, dan mengaktifkan lagi", async ({ page, mock }) => {
    await page.goto(at("/pengguna"));
    const one = card(page, "Teman Satu");
    await one.getByRole("switch", { name: "Trend Runner" }).click();
    await expect(one.getByRole("status")).toHaveText("Izin bot tersimpan.");
    expect(mock.calls().find((c) => c.method === "PATCH")).toMatchObject({
      path: "/users/u-2",
      body: { bots: ["mm_hunter", "trend_runner"] },
    });

    await one.getByRole("button", { name: "Reset password" }).click();
    await one.getByRole("button", { name: "Buat password acak" }).click();
    await one.getByRole("button", { name: "Simpan password baru" }).click();
    await expect(one.getByRole("status")).toContainText("Password diganti.");
    expect(mock.calls().filter((c) => c.path === "/users/u-2/password")).toHaveLength(1);

    await one.getByRole("button", { name: "Nonaktifkan" }).click();
    await expect(one).toContainText("Posisi yang terbuka tidak ditutup.");
    await one.getByRole("button", { name: "Batal" }).click();
    await one.getByRole("button", { name: "Nonaktifkan" }).click();
    await one.getByRole("button", { name: "Nonaktifkan Teman Satu" }).click();
    await expect(one.locator(".nx-pill")).toHaveText("Nonaktif");
    await one.getByRole("button", { name: "Aktifkan" }).click();
    await expect(one.locator(".nx-pill")).toHaveText("Aktif");

    /* Admin tidak bisa diubah dari aplikasi. */
    await expect(card(page, "Pemilik").getByRole("button")).toHaveCount(0);
    await expect(card(page, "Pemilik").getByRole("switch")).toHaveCount(0);
  });

  test("saat offline semua perubahan terkunci", async ({ page, context, mock }) => {
    void mock;
    await page.goto(at("/pengguna"));
    const one = card(page, "Teman Satu");
    await expect(one.getByRole("switch", { name: "MM Hunter" })).toBeEnabled();
    await context.setOffline(true);
    for (const s of await page.getByRole("switch").all()) await expect(s).toBeDisabled();
    await expect(one.getByRole("button", { name: "Nonaktifkan" })).toBeDisabled();
    await context.setOffline(false);
  });
});

test.describe("akun sendiri", () => {
  test("perangkat yang masuk: cabut satu, cabut lainnya, lalu keluar dari semua", async ({ page, mock }) => {
    await page.goto(at("/akun"));
    const list = card(page, "Perangkat yang masuk");
    await expect(list).toContainText("Perangkat ini");
    await list.getByRole("button", { name: /^Keluarkan Safari di iPhone/ }).click();
    await expect(list).not.toContainText("Safari di iPhone");
    await list.getByRole("button", { name: "Keluarkan perangkat lain" }).click();
    await expect(list).not.toContainText("Firefox di Linux");
    await expect(list.getByRole("button", { name: "Keluarkan perangkat lain" })).toHaveCount(0);
    await list.getByRole("button", { name: "Keluar dari semua perangkat" }).click();
    await expect(page).toHaveURL(url("/login"));
    expect(
      mock
        .calls()
        .filter((c) => c.path.startsWith("/auth/") && c.method === "DELETE")
        .map((c) => c.path),
    ).toEqual(["/auth/sessions/s-2", "/auth/sessions", "/auth/sessions"]);
  });

  test("ganti password: yang salah ditolak, yang benar mengeluarkan perangkat lain", async ({ page, mock }) => {
    void mock;
    await page.goto(at("/akun"));
    const form = page.getByRole("form", { name: "Ganti password" });
    const save = form.getByRole("button", { name: "Simpan password baru" });
    await form.getByLabel("Password sekarang").fill("bukan-password-saya");
    await form.getByLabel("Password baru").fill("password-baru-saya");
    await save.click();
    await expect(form.getByRole("alert")).toHaveText("Password sekarang salah.");
    await form.getByLabel("Password sekarang").fill("password-contoh");
    await save.click();
    await expect(form.getByRole("status")).toContainText("Password diganti.");
    await expect(form.getByLabel("Password baru")).toHaveValue("");
    await expect(card(page, "Perangkat yang masuk")).not.toContainText("Safari di iPhone");
  });
});

test.describe("pengguna biasa", () => {
  for (const size of SIZES)
    test(`tidak ada fitur AI dan tidak ada panggilan yang ditolak, ${size[0]} px`, async ({ page, mock }) => {
      friend(mock);
      await page.setViewportSize({ width: size[0], height: size[1] });
      for (const [path, name] of SCREENS) {
        await page.goto(at(path));
        await expect(title(page, name)).toBeAttached();
        await expect(page.locator(".nx-sk")).toHaveCount(0);
        await expect(page.getByRole("navigation", { name: "Navigasi utama" }).getByRole("link", { name: "AI" })).toHaveCount(0);
        await expect(page.getByText(/Keputusan AI|Analisa AI|AI Autopilot|Rencana AI/)).toHaveCount(0);
        await expect(page.getByRole("button", { name: "Notifikasi" })).toHaveCount(0);
        expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
        await axe(page);
        const out = process.env["GALERI_OUT"];
        if (out) await page.screenshot({ path: `${out}/user${path.replace("/", "-")}-${size[0]}.png` });
      }
      expect(forbidden(mock)).toEqual([]);
    });

  test("hanya bot yang diizinkan, dan hentikan bot tidak menyentuh AI", async ({ page, mock }) => {
    friend(mock);
    await page.goto(at("/bot"));
    await expect(page.getByText("MM Hunter").first()).toBeVisible();
    await expect(page.getByText("Trend Runner")).toHaveCount(0);
    await page.goto(at());
    await page.getByRole("button", { name: "Hentikan semua bot" }).click();
    const box = page.getByRole("alertdialog", { name: "Hentikan bot" });
    await expect(box).not.toContainText("AI");
    await box.getByRole("button", { name: "Hentikan bot saja" }).click();
    await expect(box).toHaveCount(0);
    expect(
      mock
        .calls()
        .filter((c) => c.method !== "GET" && !/ws-ticket|auth|backtest/.test(c.path))
        .map((c) => c.path),
    ).toEqual(["/trading/python-bots/pause-all"]);
    expect(forbidden(mock)).toEqual([]);
  });

  test("tanpa izin bot, halaman Bot menjelaskannya, dan Rekomendasi Entry tetap ada", async ({ page, mock }) => {
    friend(mock, { bots: [] });
    await page.goto(at("/bot"));
    await expect(page.getByText("Belum ada bot yang diizinkan untuk akun Anda.").first()).toBeVisible();
    const answer = page.waitForResponse((r) => r.url().endsWith("/mm_hunter/backtest"));
    await page.goto(at("/terminal"));
    expect((await answer).status()).toBe(200);
  });

  test("halaman admin dialihkan ke Beranda", async ({ page, mock }) => {
    friend(mock);
    for (const path of ["/pengguna", "/ai"]) {
      await page.goto(at(path));
      await expect(page).toHaveURL(url());
      await expect(title(page, "Beranda")).toBeVisible();
    }
    await page.locator(".nx-profile-btn").click();
    await expect(page.getByRole("button", { name: "Akun dan perangkat" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Pengguna", exact: true })).toHaveCount(0);
    expect(forbidden(mock)).toEqual([]);
  });
});

for (const size of SIZES)
  test(`akun trading belum disiapkan: dijelaskan, tanpa memanggil trading, ${size[0]} px`, async ({ page, mock }) => {
    friend(mock, { tradingReady: false });
    await page.setViewportSize({ width: size[0], height: size[1] });
    for (const path of ["", "/terminal", "/ai"]) {
      await page.goto(at(path));
      await expect(title(page, "Akun trading Anda belum disiapkan")).toBeVisible();
    }
    await axe(page);
    const out = process.env["GALERI_OUT"];
    if (out) await page.screenshot({ path: `${out}/belum-${size[0]}.png` });
    await page.getByRole("link", { name: "Akun dan perangkat" }).click();
    await expect(title(page, "Akun")).toBeVisible();
    await axe(page);
    await page.getByRole("button", { name: "Kembali" }).click();
    await expect(title(page, "Akun trading Anda belum disiapkan")).toBeVisible();
    expect(mock.calls().filter((c) => c.path.startsWith("/trading"))).toEqual([]);
    await page.getByRole("button", { name: "Keluar", exact: true }).click();
    await expect(page).toHaveURL(url("/login"));
  });

for (const theme of ["dark", "light", "exness"])
  test(`axe, Akun dan Pengguna di tema ${theme}`, async ({ page, mock }) => {
    void mock;
    for (const [w, h] of SIZES)
      for (const [path, name] of [
        ["/akun", "Akun"],
        ["/pengguna", "Pengguna"],
      ] as const) {
        await page.setViewportSize({ width: w, height: h });
        await page.goto(at(path));
        await page.evaluate((t) => (document.documentElement.dataset["theme"] = t), theme);
        await expect(title(page, name)).toBeVisible();
        await expect(page.locator(".nx-sk")).toHaveCount(0);
        expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
        const small = await page.evaluate(() =>
          [...document.querySelectorAll<HTMLElement>("main button, main input, .ly-narrow button, .ly-narrow input")]
            .filter((e) => e.checkVisibility() && e.getBoundingClientRect().height < 40)
            .map((e) => `${e.textContent || e.getAttribute("aria-label")} ${e.getBoundingClientRect().height}`),
        );
        expect(w < 768 ? small : []).toEqual([]);
        await axe(page);
        const out = process.env["GALERI_OUT"];
        if (out && theme === "dark") await page.screenshot({ path: `${out}${path}-${w}.png` });
      }
  });
