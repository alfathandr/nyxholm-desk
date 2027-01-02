import AxeBuilder from "@axe-core/playwright";
import { expect, test as base, type Page } from "@playwright/test";
import { CONNECTION_KEY, type MockServer } from "../tests/mock/server";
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
  [1440, 900],
] as const;
const card = (page: Page, name: string) => page.getByRole("region", { name, exact: true });
const writes = (mock: MockServer, path: RegExp) =>
  mock
    .calls()
    .filter((c) => c.method !== "GET" && path.test(c.path))
    .map((c) => [c.method, c.path, c.body]);
const friend = (mock: MockServer) => mock.edit((s) => Object.assign(s.user, { id: "u-2", name: "Teman Satu", role: "user", bots: ["mm_hunter"] }));
const connect = (mock: MockServer) =>
  mock.edit((s) => {
    s.wa = { connected: true, url: "http://openwa:2785", allowPrivate: true, session: "main" };
    s.hermes = ["Utama", "Cadangan"].map((name, i) => ({
      id: `h-${i + 1}`,
      name,
      slug: i ? "trading" : "",
      description: "catatan lama",
      color: "cyan",
      baseUrl: "https://hermes.example.com",
      allowPrivate: false,
      defaultProvider: "",
      defaultModel: "hermes-agent",
      reasoningEffort: "high",
      serviceTier: "",
      systemPrompt: "Tetap singkat.",
      isDefault: i === 0,
    }));
  });

test("OpenWA: kunci salah ditolak, lalu disambungkan, sesi dipilih, dan diputus", async ({ page, mock }) => {
  await page.goto(at());
  await page.locator(".nx-profile-btn").click();
  await page.getByRole("button", { name: "Koneksi", exact: true }).click();
  await expect(page).toHaveURL(url("/koneksi"));
  const wa = card(page, "OpenWA");
  await expect(wa).toContainText("Belum disambungkan");
  await wa.getByLabel("Alamat").fill("http://openwa:2785");
  await wa.getByLabel("API key", { exact: true }).fill("salah");
  const save = wa.getByRole("button", { name: "Tes dan simpan" });
  await save.click();
  await expect(wa.getByRole("alert")).toContainText("harus https, atau http bila jaringan privat dinyalakan");
  await wa.getByRole("switch", { name: /Jaringan privat/ }).click();
  await save.click();
  await expect(wa.getByRole("alert")).toHaveText("API key ditolak OpenWA.");
  await wa.getByLabel("API key", { exact: true }).fill(CONNECTION_KEY);
  await save.click();
  await expect(wa).toContainText("Pilih satu sesi supaya notifikasi bisa dikirim.");
  await expect(wa.getByRole("group", { name: "Cadangan" })).toContainText("Menunggu kode QR dipindai di OpenWA");
  /* Kunci yang tersimpan tidak tampil di mana pun. */
  expect(await page.content()).not.toContain(CONNECTION_KEY);
  await wa.getByRole("button", { name: "Pakai sesi Nomor meja" }).click();
  await expect(wa.getByRole("group", { name: "Nomor meja" })).toContainText("Dipakai");
  await wa.getByRole("button", { name: "Tes OpenWA" }).click();
  await expect(wa.getByText("OpenWA menjawab, API key diterima.")).toBeVisible();
  await wa.getByRole("button", { name: "Putuskan", exact: true }).click();
  await expect(wa).toContainText("Semua pengguna berhenti menerima notifikasi WhatsApp");
  await wa.getByRole("button", { name: "Putuskan OpenWA" }).click();
  await expect(wa).toContainText("Belum disambungkan");
  expect(writes(mock, /^\/wa/).slice(-4)).toEqual([
    ["PUT", "/wa/connection", { url: "http://openwa:2785", apiKey: CONNECTION_KEY, allowPrivate: true }],
    ["PUT", "/wa/session", { session: "main" }],
    ["POST", "/wa/connection/test", {}],
    ["DELETE", "/wa/connection", expect.anything()],
  ]);
});

test("Hermes: yang gagal dites tidak disimpan, profil pertama langsung dipakai", async ({ page, mock }) => {
  await page.goto(at("/koneksi"));
  const form = page.getByRole("form", { name: "Tambah profil Hermes" });
  await form.getByLabel("Nama").fill("Utama");
  await form.getByLabel("Alamat").fill("https://hermes.example.com");
  await form.getByLabel("API key", { exact: true }).fill("salah");
  await form.getByRole("button", { name: "Tes dan simpan" }).click();
  await expect(form.getByRole("alert")).toHaveText("API key ditolak Hermes. Periksa apakah kuncinya milik profil ini.");
  mock.edit((s) => expect(s.hermes).toEqual([]));
  await form.getByLabel("API key", { exact: true }).fill(CONNECTION_KEY);
  await form.getByRole("button", { name: "Tes dan simpan" }).click();
  await expect(card(page, "Hermes").getByRole("group", { name: "Utama" })).toContainText("Dipakai");
  expect(await page.content()).not.toContain(CONNECTION_KEY);
});

test("Hermes: ubah model tanpa menghapus setelan lain atau kunci, pilih profil, dan hapus", async ({ page, mock }) => {
  connect(mock);
  await page.goto(at("/koneksi"));
  const one = card(page, "Hermes").getByRole("group", { name: "Utama" });
  const two = card(page, "Hermes").getByRole("group", { name: "Cadangan" });
  await one.getByRole("button", { name: "Ubah" }).click();
  await one.getByLabel("Model").fill("hermes-lite");
  await one.getByRole("button", { name: "Simpan dan tes" }).click();
  await expect(one).toContainText("Model hermes-lite");
  expect(writes(mock, /profiles\/h-1$/)[0]![2]).toMatchObject({
    apiKey: "",
    defaultModel: "hermes-lite",
    description: "catatan lama",
    reasoningEffort: "high",
    systemPrompt: "Tetap singkat.",
    isDefault: true,
  });
  /* Kunci baru yang salah: perubahannya sudah tersimpan, jadi pesannya harus mengatakan itu. */
  await expect(one.getByRole("button", { name: "Ubah" })).toBeVisible();
  mock.edit((s) => (s.badHermes = true));
  await one.getByRole("button", { name: "Ubah" }).click();
  await one.getByLabel("API key", { exact: true }).fill("salah");
  await one.getByRole("button", { name: "Simpan dan tes" }).click();
  await expect(one.getByRole("alert")).toContainText("Perubahan tersimpan, tetapi tesnya gagal. API key ditolak Hermes.");
  await one.getByRole("button", { name: "Batal" }).click();
  await two.getByRole("button", { name: "Pakai", exact: true }).click();
  await expect(two.getByText("Dipakai", { exact: true })).toBeVisible();
  await expect(one.getByText("Dipakai", { exact: true })).toHaveCount(0);
  await one.getByRole("button", { name: "Hapus", exact: true }).click();
  await one.getByRole("button", { name: "Hapus Utama" }).click();
  await expect(one).toHaveCount(0);
});

test("pengguna mengatur nomornya sendiri dan mengirim pesan uji, tanpa menyentuh rute admin", async ({ page, mock }) => {
  friend(mock);
  await page.goto(at("/akun"));
  const box = card(page, "Notifikasi WhatsApp");
  await expect(box).toContainText("Pengiriman WhatsApp belum disiapkan admin.");
  await expect(box.getByRole("button", { name: "Kirim pesan uji" })).toBeDisabled();
  connect(mock);
  await page.reload();
  await expect(box).not.toContainText("belum disiapkan admin");
  await expect(box.getByText("Laporan harian AI Autopilot")).toHaveCount(0);
  await box.getByRole("switch", { name: /Kirim notifikasi ke WhatsApp/ }).click();
  const save = box.getByRole("button", { name: "Simpan notifikasi" });
  await expect(save).toBeDisabled();
  const add = box.getByRole("button", { name: "Tambah nomor" });
  await box.getByLabel("Tambah nomor WhatsApp").fill("0812");
  await add.click();
  await expect(box.getByRole("alert")).toHaveText("Nomor harus berisi 8 sampai 15 digit. Contoh: 081234567890.");
  await box.getByLabel("Tambah nomor WhatsApp").fill("0812 0000 1111");
  await add.click();
  await box.getByRole("switch", { name: "Jeda bot setelah rugi" }).click();
  await save.click();
  await expect(box.getByRole("status")).toHaveText("Pengaturan notifikasi tersimpan.");
  await expect(box.getByRole("listitem")).toContainText("+6281200001111");
  await box.getByRole("button", { name: "Kirim pesan uji" }).click();
  await expect(box.getByRole("status")).toHaveText("Pesan uji dikirim ke 1 nomor.");
  expect(writes(mock, /notifications/).slice(-2)).toEqual([
    ["PUT", "/trading/notifications/config", { accountId: expect.any(String), enabled: true, numbers: ["6281200001111"], number: "6281200001111", categories: ["execution", "ratchet", "system_health", "alarm"] }],
    ["POST", "/trading/notifications/test", expect.anything()],
  ]);
  expect(mock.calls().filter((c) => /^\/(users|wa|hermes|trading\/ai)(\/|$)/.test(c.path))).toEqual([]);
});

test("lonceng pengguna memuat event akunnya dan menandai yang gagal dikirim", async ({ page, mock }) => {
  friend(mock);
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(at());
  await page.getByRole("button", { name: "Notifikasi", exact: true }).click();
  await expect(page.getByText("Tidak terkirim ke WhatsApp")).toHaveCount(1);
});

test("saat offline sambungan dan notifikasi terkunci", async ({ page, context, mock }) => {
  connect(mock);
  await page.goto(at("/koneksi"));
  await expect(page.getByRole("button", { name: "Tes OpenWA" })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Tes Hermes" })).toHaveCount(2);
  await context.setOffline(true);
  for (const name of [/^Tes /, /^Ubah/, "Putuskan", "Hapus", /^Pakai/])
    for (const b of await page.locator("main").getByRole("button", { name }).all()) await expect(b).toBeDisabled();
  await context.setOffline(false);
});

for (const theme of ["dark", "light", "exness"])
  test(`rapi dan lolos axe di tema ${theme}`, async ({ page, mock }) => {
    connect(mock);
    for (const [w, h] of SIZES)
      for (const path of ["/koneksi", "/akun"]) {
        await page.setViewportSize({ width: w, height: h });
        await page.goto(at(path));
        await page.evaluate((t) => (document.documentElement.dataset["theme"] = t), theme);
        await expect(page.getByRole("heading", { name: path === "/akun" ? "Notifikasi WhatsApp" : "OpenWA" })).toBeVisible();
        await expect(page.locator(".nx-sk")).toHaveCount(0);
        if (path === "/koneksi") await page.getByRole("button", { name: "Ubah", exact: true }).first().click();
        expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
        const small = await page.evaluate(() =>
          [...document.querySelectorAll<HTMLElement>("main button, main input, .ly-narrow button, .ly-narrow input")]
            .filter((e) => e.checkVisibility() && e.getBoundingClientRect().height < 40)
            .map((e) => `${e.textContent || e.getAttribute("aria-label")} ${e.getBoundingClientRect().height}`),
        );
        expect(w < 768 ? small : []).toEqual([]);
        const r = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
        expect(r.violations.map((v) => `${v.id} ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
        const out = process.env["GALERI_OUT"];
        if (out && theme === "dark") await page.setViewportSize({ width: w, height: 1900 });
        if (out && theme === "dark") await page.screenshot({ path: `${out}/f6${path.replace("/", "-")}-${w}.png`, fullPage: true });
      }
  });
