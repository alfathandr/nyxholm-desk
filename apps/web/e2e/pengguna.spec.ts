import AxeBuilder from "@axe-core/playwright";
import { expect, test as base, type Page } from "@playwright/test";
import type { MockServer } from "../tests/mock/server";
import { at, url } from "./base";
import { lampOn } from "./lampu";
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
const FORBIDDEN = /^\/(users|system|wa|hermes|trading\/(autopilot|chat|ai|ai-router|events\/settings)|trading\/python-bots\/[^/]+\/ai-autopilot)(\/|$)/;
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

  test("menghapus pengguna meminta persetujuan kedua bila posisinya masih terbuka", async ({ page, mock }) => {
    await page.goto(at("/pengguna"));
    const one = card(page, "Teman Satu");
    await one.getByRole("button", { name: "Hapus akun" }).click();
    await expect(one).toContainText("Posisi dan order di Exness tidak ditutup.");
    await one.getByRole("button", { name: "Batal" }).click();
    expect(mock.calls().filter((c) => c.method === "DELETE")).toHaveLength(0);
    await one.getByRole("button", { name: "Hapus akun" }).click();
    await one.getByRole("button", { name: "Hapus Teman Satu" }).click();
    await expect(one.getByRole("alert")).toHaveText("Pengguna ini masih punya 1 posisi terbuka di Exness.");
    await axe(page);
    if (process.env["GALERI_OUT"]) await one.screenshot({ path: `${process.env["GALERI_OUT"]}/hapus-akun.png` });
    await one.getByRole("button", { name: "Tetap hapus" }).click();
    await expect(one).toHaveCount(0);
    /* Admin tidak punya tombol ini. */
    await expect(card(page, "Pemilik").getByRole("button", { name: "Hapus akun" })).toHaveCount(0);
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

test("admin melihat saldo, PnL, engine, dan akun pengguna, tanpa satu pun tombol order", async ({ page, mock }) => {
  mock.edit((s) => (s.trading[1]!.openPositionsCount = 2));
  await page.goto(at("/pengguna"));
  const one = card(page, "Teman Satu");
  await expect(one).toContainText("Exness Teman");
  await expect(one.locator(".nx-mode")).toHaveText("Demo");
  await expect(one.locator("dl")).toContainText(/Saldo.*70\.000,00.*Ekuitas.*69\.940,00.*PnL hari ini.*\+.*200,00.*Posisi terbuka1/);
  await expect(one).toContainText("Engine: Berjalan, 96 MB, menyala ulang 1 kali");
  await expect(page.getByText("Memori server yang masih tersedia: 3,1 GB.")).toBeVisible();
  /* Yang tidak dikirim engine tampil sebagai "-", dan pengguna nonaktif dengan posisi terbuka ditandai. */
  const two = card(page, "Teman Dua");
  await expect(two).toContainText("Engine: Tidak menyala, memori server tidak cukup");
  await expect(two.locator("dd").first()).toHaveText("-");
  await expect(two.getByRole("status")).toHaveText("Pengguna ini nonaktif, tetapi masih punya 2 posisi terbuka.");
  await expect(card(page, "Pemilik").getByRole("link")).toHaveCount(0);

  await one.getByRole("link", { name: "Lihat akun Teman Satu" }).click();
  await expect(page).toHaveURL(url("/pengguna/u-2"));
  await expect(page.locator(".nx-hero")).toContainText("69.940");
  await expect(page.locator(".nx-pos")).toHaveCount(1);
  await expect(page.locator(".nx-pos")).toContainText("BTCUSD");
  await expect(card(page, "Bot")).toContainText("MM Hunter");
  await expect(card(page, "Bot")).not.toContainText("Trend Runner");
  await expect(page.locator(".nx-pos-act")).toHaveCount(0);
  await expect(page.locator(".ly-narrow").getByRole("button", { name: /Tutup|Atur|Buy|Sell|SL|Batalkan/ })).toHaveCount(0);
  const asked = mock.calls().filter((c) => c.path.startsWith("/users/u-2/"));
  expect(asked.length).toBeGreaterThan(0);
  expect(asked.filter((c) => c.method !== "GET")).toEqual([]);
  await page.getByRole("button", { name: "Kembali" }).click();
  await expect(page).toHaveURL(url("/pengguna"));
});

test.describe("akun Exness", () => {
  const fill = async (page: Page, number: string, key: string) => {
    const form = page.getByRole("form", { name: "Tambah akun Exness" });
    await form.getByLabel("Nomor akun").fill(number);
    await form.getByLabel("API key", { exact: true }).fill(key);
    await form.getByLabel("API secret", { exact: true }).fill("rahasia-contoh");
    return form;
  };

  test("pengguna baru menghubungkan akun pertamanya, yang salah tidak ditinggalkan di server", async ({ page, mock }) => {
    friend(mock, { tradingReady: false });
    mock.edit((s) => Object.assign(s, { accounts: [], mode: "none" }));
    await page.goto(at());
    const form = await fill(page, "10010001", "kunci");
    await expect(form).toContainText("Admin bisa melihat saldo, posisi, dan riwayat akun ini");
    await expect(form.getByLabel("API secret", { exact: true })).toHaveAttribute("type", "password");
    const go = form.getByRole("button", { name: "Hubungkan" });
    await go.click();
    await expect(form.getByRole("alert")).toHaveText("Nomor akun Exness ini sudah terdaftar.");
    await fill(page, "1001 0002", "salah");
    await go.click();
    await expect(form.getByRole("alert")).toHaveText("Autentikasi Exness gagal: API key/secret ditolak.");
    mock.edit((s) => expect(s.accounts).toEqual([]));
    /* Isian tetap ada, jadi cukup kuncinya yang diperbaiki. */
    await expect(form.getByLabel("Nomor akun")).toHaveValue("1001 0002");
    await form.getByLabel("API key", { exact: true }).fill("kunci");
    await go.click();
    await expect(title(page, "Beranda")).toBeAttached();
    await expect(page.locator(".nx-mode").filter({ hasText: "Demo" }).first()).toBeVisible();
    const sent = mock.calls().filter((c) => c.method === "POST" && c.path === "/trading/accounts");
    expect(sent[sent.length - 1]!.body).toEqual({
      platform: "exness_api",
      accountType: "auto",
      alias: "Exness 0002",
      accountId: "10010002",
      mode: "demo",
      apiKey: "kunci",
      apiSecret: "rahasia-contoh",
    });
    expect(forbidden(mock)).toEqual([]);
  });

  test("ganti akun, tes, ganti API key, dan hapus", async ({ page, mock }) => {
    await page.goto(at("/akun"));
    const list = card(page, "Akun Exness");
    const [raw, std] = ["Exness Raw", "Exness Standard"].map((name) => list.getByRole("group", { name, exact: true })) as [
      ReturnType<Page["getByRole"]>,
      ReturnType<Page["getByRole"]>,
    ];
    await expect(raw).toContainText("Dipakai");
    await expect(raw.getByRole("button", { name: "Pakai akun ini" })).toHaveCount(0);
    await expect(std).toContainText("Koneksi ditolak");
    /* Admin tidak diberi tahu bahwa admin bisa melihat akunnya sendiri. */
    await expect(list).not.toContainText("Admin bisa melihat");

    await std.getByRole("button", { name: "Tes koneksi" }).click();
    await expect(std.getByRole("status")).toHaveText("Koneksi berhasil.");
    await std.getByRole("button", { name: "Ganti API key" }).click();
    const form = std.getByRole("form");
    await form.getByLabel("API key", { exact: true }).fill("salah");
    await form.getByLabel("API secret", { exact: true }).fill("rahasia-contoh");
    await form.getByRole("button", { name: "Simpan API key" }).click();
    await expect(std.getByRole("alert")).toHaveText("Autentikasi Exness gagal: API key/secret ditolak.");
    await form.getByLabel("API key", { exact: true }).fill("kunci-baru");
    await form.getByRole("button", { name: "Simpan API key" }).click();
    await expect(std.getByRole("status")).toHaveText("API key diganti, koneksi berhasil.");
    expect(mock.calls().filter((c) => c.method === "PUT")[1]!.body).toMatchObject({ alias: "Exness Standard", mode: "real", apiKey: "kunci-baru" });

    await std.getByRole("button", { name: "Pakai akun ini" }).click();
    await expect(std).toContainText("Bot yang aktif di akun Exness lain tetap berjalan di latar belakang.");
    await std.getByRole("button", { name: "Pakai Exness Standard" }).click();
    await expect(std).toContainText("Dipakai");
    await expect(raw).not.toContainText("Dipakai");

    await raw.getByRole("button", { name: "Hapus" }).click();
    await expect(raw).toContainText("Riwayatnya muncul lagi bila nomor akun ini ditambahkan kembali.");
    await raw.getByRole("button", { name: "Hapus Exness Raw" }).click();
    await expect(raw).toHaveCount(0);
    await page.getByRole("button", { name: "Tambah akun Exness" }).click();
    await expect(page.getByRole("form", { name: "Tambah akun Exness" })).toBeVisible();
    const out = process.env["GALERI_OUT"];
    if (out) await page.screenshot({ path: `${out}/akun-exness.png`, fullPage: true });
  });

  test("label mengikuti jenis akun di setiap layar", async ({ page, mock }) => {
    mock.edit((s) => s.accounts.forEach((a) => (a.mode = "demo")));
    for (const [w, h] of [SIZES[0], SIZES[3]])
      for (const path of ["", "/pasar", "/terminal", "/ai", "/bot"]) {
        await page.setViewportSize({ width: w, height: h });
        await page.goto(at(path));
        await expect(page.locator(".nx-mode").filter({ hasText: "Demo" }).filter({ visible: true }).first()).toBeVisible();
        await expect(page.locator(".nx-mode").filter({ hasText: "Real" })).toHaveCount(0);
      }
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
    await form.getByRole("radio", { name: "Password sekarang" }).click();
    await form.getByLabel("Password sekarang", { exact: true }).last().fill("bukan-password-saya");
    await form.getByLabel("Password baru").fill("password-baru-saya");
    await save.click();
    await expect(form.getByRole("alert")).toHaveText("Password sekarang salah.");
    await form.getByLabel("Password sekarang", { exact: true }).last().fill("password-contoh");
    await save.click();
    await expect(form.getByRole("status")).toContainText("Password diganti.");
    await expect(form.getByLabel("Password baru")).toHaveValue("");
    await expect(card(page, "Perangkat yang masuk")).not.toContainText("Safari di iPhone");
  });
});

test.describe("daftar dan kode WhatsApp", () => {
  test("daftar sendiri lalu langsung masuk, dan emailnya tidak bisa dipakai dua kali", async ({ page, mock }) => {
    mock.scenario("belum-masuk");
    await page.goto(at("/login"));
    await page.getByRole("link", { name: "Buat akun" }).click();
    await expect(page).toHaveURL(url("/daftar"));
    const go = page.getByRole("button", { name: "Daftar" });
    await expect(go).toBeDisabled();
    await page.getByLabel("Nama").fill("Teman Baru");
    await page.getByLabel("Email").fill("teman@example.com");
    await page.getByLabel("Nomor WhatsApp").fill("0812 3456 7890");
    await page.getByLabel("Password", { exact: true }).fill("password-saya-1");
    await axe(page);
    await page.screenshot({ path: "test-results/daftar.png" });
    await go.click();
    await expect(page.locator("main").getByRole("alert")).toHaveText("Email ini sudah dipakai.");
    await page.getByLabel("Email").fill("baru@example.com");
    await go.click();
    await expect(page).toHaveURL(url());
    expect(mock.calls().filter((c) => c.path === "/auth/register").at(-1)!.body).toEqual({
      name: "Teman Baru",
      email: "baru@example.com",
      phone: "0812 3456 7890",
      password: "password-saya-1",
    });
  });

  test("lupa password: kode dari WhatsApp, lalu masuk dengan password baru", async ({ page, mock }) => {
    mock.scenario("belum-masuk");
    await page.goto(at("/login"));
    await page.getByRole("link", { name: "Lupa password" }).click();
    /* Halaman masuk juga punya kolom Email. */
    await expect(page).toHaveURL(url("/lupa-password"));
    await page.getByLabel("Email").fill("pemilik@example.com");
    await page.getByRole("button", { name: "Kirim kode" }).click();
    await expect(page.getByRole("status")).toContainText("Bila email ini terdaftar");
    await page.getByLabel("Kode dari WhatsApp").fill("000000");
    await page.getByLabel("Password baru").fill("password-baru-saya");
    await axe(page);
    const save = page.getByRole("button", { name: "Simpan dan masuk" });
    await save.click();
    await expect(page.locator("main").getByRole("alert")).toContainText("Kode salah");
    await page.getByLabel("Kode dari WhatsApp").fill("123456");
    await save.click();
    await expect(page).toHaveURL(url());
    expect(mock.calls().find((c) => c.path === "/auth/password/code")!.body).toEqual({ email: "pemilik@example.com" });
  });

  test("di halaman akun: ganti password dengan kode, dan ganti nomor", async ({ page, mock }) => {
    await page.goto(at("/akun"));
    const form = page.getByRole("form", { name: "Ganti password" });
    await form.getByRole("button", { name: "Kirim kode ke WhatsApp" }).click();
    await expect(form.getByRole("status")).toContainText("Kode dikirim ke WhatsApp •••••••7890.");
    await form.getByLabel("Kode dari WhatsApp").fill("123456");
    await form.getByLabel("Password baru").fill("password-baru-saya");
    await form.getByRole("button", { name: "Simpan password baru" }).click();
    await expect(form.getByRole("status")).toContainText("Password diganti.");
    expect(mock.calls().filter((c) => c.path === "/auth/password").at(-1)!.body).toEqual({ code: "123456", newPassword: "password-baru-saya" });
    const phone = page.getByRole("form", { name: "Nomor WhatsApp" });
    await phone.getByLabel("Nomor baru").fill("081299998888");
    await phone.getByLabel("Password sekarang").fill("password-baru-saya");
    await phone.getByRole("button", { name: "Simpan nomor" }).click();
    await expect(phone).toContainText("•••••••8888");
  });

  test("pengaturan akun Exness: leverage, tipe eksekusi, dan deposit demo", async ({ page, mock }) => {
    await page.goto(at("/akun"));
    await page.getByRole("button", { name: "Pengaturan akun Exness" }).click();
    const box = card(page, "Pengaturan akun Exness");
    await expect(box).toContainText("1:500");
    await expect(box.getByRole("textbox", { name: /^Deposit demo/ })).toHaveCount(0);
    await box.getByLabel("Leverage baru").fill("200");
    await box.getByRole("button", { name: "Simpan leverage" }).click();
    await expect(box).toContainText("1:200");
    await box.getByRole("radio", { name: "Instant" }).click();
    await expect(box.getByRole("radio", { name: "Instant" })).toBeChecked();
    await box.getByText("Batas permintaan dari Exness").click();
    await expect(box).toContainText("10 per 1 detik");
    await axe(page);
    mock.edit((s) => void (s.exness.isDemo = true));
    await page.reload();
    await page.getByRole("button", { name: "Pengaturan akun Exness" }).click();
    await box.getByRole("textbox", { name: /^Deposit demo/ }).fill("100,25");
    await page.screenshot({ path: "test-results/akun-setelan.png", fullPage: true });
    await box.getByRole("button", { name: "Tambah saldo demo" }).click();
    await expect(box.getByRole("status")).toContainText("Deposit demo 100,25");
    expect(mock.calls().filter((c) => c.method !== "GET" && c.path.includes("exness-account")).map((c) => c.body)).toEqual([
      { leverage: 200 },
      { executionType: "INSTANT" },
      { amount: "100.25" },
    ]);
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
        await expect(page.getByRole("button", { name: "Notifikasi", exact: true })).toHaveCount(size[0] < 768 && path ? 0 : 1);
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
    await lampOn(page);
    await page.goto(at("/bot"));
    await expect(page.getByText("Belum ada bot yang diizinkan untuk akun Anda.").first()).toBeVisible();
    const answer = page.waitForResponse((r) => r.url().endsWith("/mm_hunter/backtest"));
    await page.goto(at("/terminal"));
    expect((await answer).status()).toBe(200);
  });

  test("halaman admin dialihkan ke Beranda", async ({ page, mock }) => {
    friend(mock);
    for (const path of ["/pengguna", "/pengguna/u-3", "/koneksi", "/kesehatan", "/ai"]) {
      await page.goto(at(path));
      await expect(page).toHaveURL(url());
      await expect(title(page, "Beranda")).toBeVisible();
    }
    await page.locator(".nx-profile-btn").click();
    await expect(page.getByRole("button", { name: "Akun dan perangkat" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Pengguna", exact: true })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Koneksi", exact: true })).toHaveCount(0);
    expect(forbidden(mock)).toEqual([]);
  });
});

for (const size of SIZES)
  test(`belum ada akun Exness: dijelaskan, dari trading hanya daftar akun yang diminta, ${size[0]} px`, async ({ page, mock }) => {
    friend(mock, { tradingReady: false });
    mock.edit((s) => (s.accounts = []));
    await page.setViewportSize({ width: size[0], height: size[1] });
    for (const path of ["", "/terminal", "/ai"]) {
      await page.goto(at(path));
      await expect(title(page, "Belum ada akun Exness")).toBeVisible();
    }
    await expect(page.getByRole("form", { name: "Tambah akun Exness" })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
    await axe(page);
    const out = process.env["GALERI_OUT"];
    if (out) await page.screenshot({ path: `${out}/belum-${size[0]}.png`, fullPage: true });
    await page.getByRole("link", { name: "Akun dan perangkat" }).click();
    await expect(title(page, "Akun")).toBeVisible();
    await axe(page);
    await page.getByRole("button", { name: "Kembali" }).click();
    await expect(title(page, "Belum ada akun Exness")).toBeVisible();
    expect(new Set(mock.calls().filter((c) => c.path.startsWith("/trading")).map((c) => `${c.method} ${c.path}`))).toEqual(new Set(["GET /trading/accounts"]));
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
        ["/pengguna/u-2", w < 768 ? "Teman Satu" : "Akun pengguna"],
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
        if (out && theme === "dark") await page.screenshot({ path: `${out}${path.replace("/u-2", "-detail")}-${w}.png`, fullPage: true });
      }
  });
