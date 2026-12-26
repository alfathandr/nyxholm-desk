import { expect, test as base, type Page } from "@playwright/test";
import type { MockServer } from "../tests/mock/server";
import { at } from "./base";
import { ownServer } from "./server";

const test = base.extend<{ mock: MockServer }>({
  mock: async ({ page }, give) => {
    const mock = await ownServer(page);
    await give(mock);
    await mock.close();
  },
});
const DESK = [1440, 900] as const;
const PHONE = [390, 844] as const;
const open = async (page: Page, path: string, size: readonly [number, number] = DESK) => {
  await page.setViewportSize({ width: size[0], height: size[1] });
  await page.goto(at(path));
};
const quick = (page: Page, side: "Buy" | "Sell") =>
  page.getByRole("group", { name: "Order cepat" }).getByRole("button", { name: new RegExp(`^${side}`) });
const toast = (page: Page) => page.locator(".ly-toast");
/** Semua permintaan yang mengubah keadaan, tanpa tiket WebSocket, sesi, dan hitungan rekomendasi yang hanya membaca. */
const writes = (m: MockServer) =>
  m
    .calls()
    .filter((c) => c.method !== "GET" && c.path.startsWith("/trading") && !/\/(ws-ticket|mm_hunter\/backtest)$/.test(c.path));
const num = (s: string) => Number(s.replaceAll(".", "").replace(",", "."));

test.describe("akun Exness", () => {
  test("klik ganda mengirim satu order dengan SL yang tampil di layar", async ({ page, mock }) => {
    await open(page, "/terminal");
    await expect(quick(page, "Buy")).toBeEnabled();
    mock.scenario("basi");
    mock.edit((s) => void (s.observedAt = Date.now()));
    await page.waitForTimeout(700);
    const note = (await page.locator(".nx-quick-note").textContent())!;
    const shown = num(/Buy ([\d.,]+)/.exec(note)![1]!);
    await quick(page, "Buy").dblclick();
    await expect(toast(page)).toHaveText("Buy 0,01 lot XAUUSD terisi.");
    const sent = writes(mock);
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ path: "/trading/positions", body: { side: "buy", volume: "0.01", instrument: "XAUUSD" } });
    expect(sent[0]!.key).toMatch(/^[0-9a-f-]{36}$/);
    expect(sent[0]!.body["stopLoss"]).toBe(shown.toFixed(2));
    expect(typeof sent[0]!.body["takeProfit"]).toBe("string");
    await expect(page.getByRole("region", { name: "Posisi terbuka" }).getByText("Manual")).toBeVisible();
  });

  test("tutup posisi, ubah SL dan TP, SL ke entry, batalkan order", async ({ page, mock }) => {
    await open(page, "/terminal", PHONE);
    const card = page.locator("article.nx-pos").first();
    await card.getByRole("button", { name: "SL ke entry" }).click();
    await expect(toast(page)).toHaveText("SL XAUUSD dipindah ke entry.");
    expect(writes(mock).at(-1)).toMatchObject({
      method: "PATCH",
      path: "/trading/orders/sltp-5001",
      body: { stopLoss: "4478.95", takeProfit: "4498.00" },
    });
    await expect(card).toContainText("BE");
    await card.getByRole("button", { name: "SL ke entry" }).click();
    await expect(toast(page)).toHaveText("SL XAUUSD sudah di titik entry.");
    expect(writes(mock)).toHaveLength(1);

    await card.getByRole("button", { name: "Atur SL/TP" }).click();
    const box = page.getByRole("dialog", { name: "Atur SL dan TP" });
    await expect(box.getByRole("button", { name: "Simpan SL dan TP" })).toBeDisabled();
    await box.getByLabel("Stop Loss", { exact: true }).fill("4.470,55");
    await box.getByLabel("Take Profit", { exact: true }).fill("4500,1");
    await box.getByRole("button", { name: "Simpan SL dan TP" }).click();
    await expect(box).toHaveCount(0);
    expect(writes(mock).at(-1)!.body).toEqual({ stopLoss: "4470.55", takeProfit: "4500.10" });

    await card.getByRole("button", { name: "Tutup", exact: true }).click();
    const ask = page.getByRole("alertdialog", { name: "Tutup posisi XAUUSD?" });
    await expect(ask).toContainText("Posisi ini dibuka oleh MM Hunter.");
    expect(writes(mock)).toHaveLength(2);
    await ask.getByRole("button", { name: "Tutup posisi" }).click();
    await expect(toast(page)).toHaveText("Posisi XAUUSD ditutup.");
    expect(writes(mock).at(-1)).toMatchObject({ method: "DELETE", path: "/trading/positions/5001" });
    await expect(ask).toHaveCount(0);

    await page.getByText("Order", { exact: true }).click();
    await page.getByRole("button", { name: "Batalkan" }).click();
    await expect(toast(page)).toHaveText("Order BTCUSD dibatalkan.");
    expect(writes(mock).at(-1)).toMatchObject({ method: "DELETE", path: "/trading/orders/7001" });
  });

  test("tiket: order market dengan SL dan TP sendiri, lalu limit di BTCUSD", async ({ page, mock }) => {
    mock.edit((s) => {
      s.positions = [];
      s.orders = [];
    });
    await open(page, "/terminal", PHONE);
    await page.getByRole("button", { name: "Order lengkap" }).click();
    const box = page.getByRole("dialog", { name: "Order baru" });
    await box.getByRole("radio", { name: "Sell" }).click();
    await box.getByLabel("Stop Loss", { exact: true }).fill("4490,5");
    await box.getByRole("button", { name: /^Sell 0,01 lot XAUUSD/ }).click();
    await expect(box).toHaveCount(0);
    expect(writes(mock).at(-1)!.body).toMatchObject({ side: "sell", stopLoss: "4490.50" });

    mock.edit((s) => {
      s.positions = [];
      s.instrument = "BTCUSD";
      s.price = 96420.5;
    });
    await page.reload();
    await page.getByRole("button", { name: "Order lengkap" }).click();
    await box.getByText("Limit", { exact: true }).click();
    await box.getByLabel("Harga entry", { exact: true }).fill("96000");
    await expect(box.getByLabel("Stop Loss", { exact: true })).toHaveValue("95.840,00");
    await box.getByRole("button", { name: /^Buy 0,01 lot BTCUSD/ }).click();
    await expect(toast(page)).toHaveText("Buy Limit 0,01 lot BTCUSD dipasang.");
    expect(writes(mock).at(-1)).toMatchObject({
      path: "/trading/orders",
      body: { orderType: "limit", side: "buy", price: "96000.00", stopLoss: "95840.00", takeProfit: "96320.00" },
    });
  });

  test("chat mengirim pesan, menulis jawaban, dan bertahan saat pindah layar", async ({ page, mock }) => {
    await open(page, "/ai");
    const input = page.getByLabel("Pesan ke AI");
    await input.fill("Buy 0.01 XAUUSD");
    await input.press("Enter");
    await page.getByRole("navigation").getByRole("link", { name: "Bot" }).click();
    await page.getByRole("navigation").getByRole("link", { name: "AI", exact: true }).click();
    await expect(page.locator(".nx-msg.is-assistant")).toContainText("Jawaban contoh dari mock untuk: Buy 0.01 XAUUSD");
    expect(writes(mock)).toHaveLength(1);
    expect(writes(mock)[0]).toMatchObject({ path: "/trading/chat/stream", body: { message: "Buy 0.01 XAUUSD" } });
    await input.fill("/status");
    await input.press("Enter");
    await expect(page.locator(".nx-msg.is-assistant").last()).toContainText(
      "Akun: Exness (Live)",
    );
    await input.fill("Lanjut");
    await input.press("Enter");
    await expect.poll(() => writes(mock).length).toBe(2);
    expect(writes(mock)[1]!.body["history"]).toHaveLength(2);
    await input.fill("/new");
    await input.press("Enter");
    await expect(page.locator(".nx-msg")).toHaveCount(0);
  });

  test("AI Autopilot: saklar, scan, dan interval", async ({ page, mock }) => {
    await open(page, "/bot");
    const card = page.locator("article.nx-bot").filter({ hasText: "AI Autopilot" }).first();
    await card.getByRole("button", { name: "Pengaturan AI Autopilot" }).click();
    const box = page.getByRole("region", { name: "Pengaturan AI Autopilot" });
    await expect(box.getByRole("button", { name: "Simpan interval" })).toBeDisabled();
    await box.getByLabel("Entry Scan Interval", { exact: true }).fill("90");
    await box.getByLabel("Entry Scan Interval", { exact: true }).press("Enter");
    await box.getByRole("button", { name: "Simpan interval" }).click();
    await expect(toast(page)).toHaveText("Interval AI Autopilot tersimpan.");
    expect(writes(mock).at(-1)!.body).toMatchObject({ intervalSeconds: 90 });
    await expect(box.getByRole("button", { name: "Simpan interval" })).toBeDisabled();
    await box.getByRole("switch", { name: "Matikan AI Autopilot" }).click();
    await expect(box.getByRole("switch", { name: "Nyalakan AI Autopilot" })).not.toBeChecked();
    await box.getByRole("switch", { name: "Nyalakan AI Autopilot" }).click();
    await expect(toast(page)).toHaveText("AI Autopilot menyala.");
    await page.getByRole("navigation").getByRole("link", { name: "AI", exact: true }).click();
    await page.getByRole("button", { name: "Scan sekarang" }).first().click();
    await expect.poll(() => writes(mock).at(-1)!.path).toBe("/trading/autopilot/run-now");
  });

  test("hentikan bot saja, tutup semua, lalu buka kunci", async ({ page, mock }) => {
    await open(page, "");
    await page.getByRole("button", { name: "Hentikan semua bot" }).click();
    const box = page.getByRole("alertdialog", { name: "Hentikan bot" });
    await expect(box).toContainText("semua posisi ditutup di harga pasar");
    expect(writes(mock)).toHaveLength(0);
    await box.getByRole("button", { name: "Hentikan bot saja" }).click();
    await expect(box).toHaveCount(0);
    expect(
      writes(mock)
        .map((c) => c.path)
        .sort(),
    ).toEqual(["/trading/autopilot/stop", "/trading/python-bots/pause-all"]);

    await page.getByRole("button", { name: "Hentikan semua bot" }).click();
    await box.getByRole("button", { name: "Tutup semua posisi" }).click();
    await expect(toast(page)).toContainText("Trading terkunci. 2 posisi ditutup, 1 order dibatalkan.");
    await expect(page.getByText("Tidak ada posisi terbuka").first()).toBeVisible();

    await page.getByRole("navigation").getByRole("link", { name: "Terminal" }).click();
    await expect(quick(page, "Buy")).toBeDisabled();
    await expect(page.locator(".nx-quick-note")).toHaveText("Kill switch aktif. Buka kunci trading dulu.");
    await page.getByRole("button", { name: "Buka kunci trading" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Buka kunci" }).click();
    await expect(quick(page, "Buy")).toBeEnabled();
  });
});

test("tombol order terkunci saat offline, harga basi, dan sambungan putus", async ({ page, context, mock }) => {
  await open(page, "/terminal");
  const table = page.getByRole("region", { name: "Posisi terbuka" });
  const close = table.getByRole("button", { name: "Tutup posisi XAUUSD" });
  await expect(quick(page, "Buy")).toBeEnabled();

  mock.scenario("basi");
  await expect(quick(page, "Buy")).toBeDisabled({ timeout: 15_000 });
  await expect(quick(page, "Sell")).toBeDisabled();
  /* Menutup posisi tetap bisa: menunggu harga segar hanya menambah risiko. */
  await expect(close).toBeEnabled();
  mock.scenario("normal");
  await expect(quick(page, "Buy")).toBeEnabled();

  mock.scenario("putus");
  await expect(quick(page, "Buy")).toBeDisabled();
  await expect(page.locator(".nx-quick-note")).toHaveText("Harga langsung terputus. Menyambung ulang.");
  const before = mock.calls().length;
  mock.scenario("normal");
  await expect(quick(page, "Buy")).toBeEnabled({ timeout: 20_000 });
  const again = mock.calls().slice(before);
  for (const p of ["status", "positions", "orders"]) expect(again.some((c) => c.path === `/trading/${p}`)).toBe(true);

  await context.setOffline(true);
  await expect(quick(page, "Buy")).toBeDisabled();
  await expect(close).toBeDisabled();
  await expect(page.getByRole("button", { name: "Hentikan semua bot" })).toBeDisabled();
  await expect(page.getByLabel("Pesan ke AI")).toBeDisabled();
  await page.getByRole("navigation").getByRole("link", { name: "Bot" }).click();
  for (const s of await page.getByRole("switch").all()) await expect(s).toBeDisabled();
  expect(writes(mock)).toHaveLength(0);
  await context.setOffline(false);
  await expect(page.getByRole("switch").first()).toBeEnabled();
  await page.waitForTimeout(1500);
  expect(writes(mock)).toHaveLength(0);
});

test("penolakan risk guard, broker, dan batas permintaan tampil jelas", async ({ page, mock }) => {
  await open(page, "/terminal");
  for (const [scenario, text] of [
    ["ditolak", "Risiko ke Stop Loss $15,50 melebihi sisa batas harian $10,00. Spread 0,42 melebihi batas 0,35."],
    ["requote", "Harga berubah sebelum order terisi. Coba lagi dengan harga baru."],
    ["batas", "Terlalu banyak perintah trading. Coba lagi dalam 42 detik."],
  ] as const) {
    mock.scenario(scenario);
    await expect(quick(page, "Sell")).toBeEnabled();
    await quick(page, "Sell").click();
    await expect(toast(page)).toHaveText(text);
  }
  expect(writes(mock)).toHaveLength(3);
});

test("jawaban hilang: tidak dikirim ulang, posisi dimuat ulang, dan niat yang sama memakai kunci yang sama", async ({
  page,
  mock,
}) => {
  await open(page, "/terminal");
  await expect(quick(page, "Buy")).toBeEnabled();
  mock.scenario("hilang");
  await quick(page, "Buy").click();
  await expect(toast(page)).toHaveText("Jawaban server terputus, tetapi aksi ini sudah berlaku.");
  expect(writes(mock)).toHaveLength(1);
  await expect(page.getByRole("region", { name: "Posisi terbuka" }).getByText("Manual")).toBeVisible();

  /* Order tidak pernah sampai ke server. */
  let cut = true;
  const keys: (string | undefined)[] = [];
  mock.scenario("normal");
  await page.route("**/v1/trading/positions", (r) => {
    if (r.request().method() !== "POST") return r.fallback();
    keys.push(r.request().headers()["idempotency-key"]);
    return cut ? r.abort() : r.fallback();
  });
  await expect(quick(page, "Sell")).toBeEnabled();
  await quick(page, "Sell").click();
  await expect(toast(page)).toHaveText(
    "Server tidak menjawab, jadi hasilnya belum pasti. Periksa daftar posisi dan order sebelum menekan lagi.",
  );
  await page.waitForTimeout(1500);
  expect(keys).toHaveLength(1);
  cut = false;
  await quick(page, "Sell").click();
  await expect(toast(page)).toHaveText("Sell 0,01 lot XAUUSD terisi.");
  expect(keys).toHaveLength(2);
  expect(keys[1]).toBe(keys[0]);
});

test("bot baru menyala setelah konfirmasi, dan confirmLive ikut terkirim", async ({ page, mock }) => {
  mock.edit((s) => void (s.bots = s.bots.map((b) => ({ ...b, enabled: false, executionMode: "off", status: "OFF" }))));
  await open(page, "/bot");
  const box = page.getByRole("region", { name: "Pengaturan MM Hunter" });
  const on = box.getByRole("switch", { name: "Nyalakan MM Hunter" });
  await on.click();
  const ask = page.getByRole("alertdialog", { name: "Jalankan MM Hunter?" });
  await expect(ask).toContainText("Exness Raw");
  await expect(ask.getByRole("button", { name: "Jalankan" })).toBeDisabled();
  await ask.getByRole("button", { name: "Batal" }).click();
  expect(writes(mock)).toHaveLength(0);
  await on.click();
  await ask.getByRole("checkbox").check();
  await ask.getByRole("button", { name: "Jalankan" }).click();
  await expect(toast(page)).toHaveText("MM Hunter berjalan.");
  expect(writes(mock)).toHaveLength(1);
  expect(writes(mock)[0]!.body).toEqual({ executionMode: "live", confirmLive: true });
});

test("pengaturan bot: instrumen, AI Autopilot per bot, jeda, dan mati", async ({ page, mock }) => {
  await open(page, "/bot", PHONE);
  await page.getByRole("button", { name: "Pengaturan MM Hunter" }).click();
  const box = page.getByRole("dialog", { name: "Pengaturan MM Hunter" });
  await box.getByRole("switch", { name: "MM Hunter di EURUSD" }).click();
  await expect(box.getByRole("switch", { name: "MM Hunter di EURUSD" })).toBeChecked();
  expect(writes(mock).at(-1)).toMatchObject({
    path: "/trading/python-bots/mm_hunter/instruments/EURUSD",
    body: { enabled: true, updatedBy: "user" },
  });
  await box.getByRole("switch", { name: "AI Autopilot" }).click();
  await expect(toast(page)).toHaveText("AI Autopilot mengawal posisi MM Hunter.");
  await box.getByRole("button", { name: "Jeda" }).click();
  await expect(box.getByRole("button", { name: "Lanjut" })).toBeEnabled();
  await box.getByRole("switch", { name: "Matikan MM Hunter" }).click();
  await expect(toast(page)).toHaveText("MM Hunter dimatikan. Posisi terbuka tetap ada.");
  expect(writes(mock).at(-1)).toMatchObject({ path: "/trading/python-bots/mm_hunter/stop", body: { closeOpenPositions: false } });
  for (const c of writes(mock)) expect(c.body["confirmLive"] ?? false).toBe(false);
});

test("menjadikan instrumen aktif: konfirmasi, penolakan, lalu berhasil", async ({ page, mock }) => {
  await open(page, "/terminal", PHONE);
  await page.locator(".ly-pick").click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: /BTCUSD/ })
    .click();
  await expect(quick(page, "Buy")).toBeDisabled();
  const go = async () => {
    await page.getByRole("button", { name: "Jadikan BTCUSD aktif" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Jadikan aktif" }).click();
  };
  await go();
  await expect(toast(page)).toHaveText("Instrumen belum bisa diganti. Tutup semua posisi dan batalkan pending order dulu.");
  mock.edit((s) => {
    s.positions = [];
    s.orders = [];
  });
  await go();
  await expect(toast(page)).toHaveText("Instrumen aktif: BTCUSD.");
  await expect(quick(page, "Buy")).toBeEnabled();
  await quick(page, "Buy").click();
  await expect.poll(() => writes(mock).at(-1)!.body["instrument"]).toBe("BTCUSD");
});

test("ganti akun Exness: akun real minta persetujuan, akun demo Exness tidak", async ({ page, mock }) => {
  mock.edit((s) => void (s.accounts[1]!.mode = "demo"));
  await open(page, "");
  const menu = page.locator(".nx-profile-btn");
  const pick = async (name: string) => {
    await menu.click();
    await page.getByRole("radio", { name: new RegExp(`^${name}`) }).click();
  };
  const ask = page.getByRole("alertdialog");
  await expect(menu).toContainText("Exness Raw");
  await pick("Exness Standard");
  await expect(ask.getByRole("checkbox")).toHaveCount(0);
  await ask.getByRole("button", { name: "Ganti profile" }).click();
  await expect(toast(page)).toHaveText("Profile aktif: Exness Standard.");
  await expect(menu).toContainText("Exness Standard");
  await pick("Exness Raw");
  await expect(ask.getByRole("button", { name: "Ganti profile" })).toBeDisabled();
  await ask.getByRole("checkbox").check();
  await ask.getByRole("button", { name: "Ganti profile" }).click();
  await expect(menu).toContainText("Exness Raw");
  expect(writes(mock).map((c) => `${c.method} ${c.path}`)).toEqual([
    "POST /trading/accounts/acc-std/activate",
    "POST /trading/accounts/acc-raw/activate",
  ]);
});

for (const [name, size] of [["ponsel", PHONE], ["desktop", undefined]] as const)
  test(`tanpa akun Exness, ${name}: order, chat, dan bot terkunci, chart tetap jalan, lalu akun dihubungkan`, async ({ page, mock }) => {
    mock.edit((s) => {
      s.mode = "none";
      s.positions = [];
      s.orders = [];
      s.history = [];
      s.accounts = s.accounts.map((a) => ({ ...a, isActive: false }));
    });
    const go = (path: string) => open(page, path, ...(size ? [size] : []));
    await go("/terminal");
    await expect(page.locator(".nx-chart canvas").first()).toBeVisible();
    await expect(quick(page, "Buy")).toBeDisabled();
    await expect(page.locator(".nx-quick-note")).toHaveText("Belum ada akun Exness yang terhubung.");
    await go("/ai");
    await expect(page.getByLabel("Pesan ke AI")).toBeDisabled();
    await go("/bot");
    await expect(page.getByRole("switch", { name: /MM Hunter/ }).first()).toBeDisabled();
    await expect(page.getByRole("region", { name: "Hubungkan akun Exness" })).toBeVisible();
    await go("");
    const card = page.getByRole("region", { name: "Hubungkan akun Exness" });
    await expect(card.getByRole("button")).toHaveCount(2);
    await expect(page.getByText(/gagal dimuat/)).toHaveCount(0);
    expect(writes(mock)).toHaveLength(0);
    await page.screenshot({ path: `test-results/tanpa-akun-${name}.png` });
    await card.getByRole("button", { name: "Hubungkan Exness Raw" }).click();
    const ask = page.getByRole("alertdialog", { name: "Hubungkan Exness Raw?" });
    await ask.getByRole("checkbox").check();
    await ask.getByRole("button", { name: "Hubungkan" }).click();
    await expect(toast(page)).toHaveText("Profile aktif: Exness Raw.");
    await expect(card).toHaveCount(0);
    await expect(page.getByRole("region", { name: "Ringkasan akun" })).toContainText("10.184");
    expect(writes(mock).map((c) => c.path)).toEqual(["/trading/accounts/acc-raw/activate"]);
  });

test("izin pending dicabut saat tiket Limit terbuka: tombol terkunci, tidak berubah menjadi market", async ({ page, mock }) => {
  mock.edit((s) => {
    s.positions = [];
    s.orders = [];
    s.instrument = "BTCUSD";
    s.price = 96420.5;
  });
  await open(page, "/terminal", PHONE);
  await page.getByRole("button", { name: "Order lengkap" }).click();
  const box = page.getByRole("dialog", { name: "Order baru" });
  await box.getByText("Limit", { exact: true }).click();
  await expect(box.getByRole("button", { name: /^Buy 0,01 lot BTCUSD/ })).toBeEnabled();
  await page.route("**/v1/trading/risk-limits", async (r) => {
    const res = await r.fetch({ url: `${mock.url}/v1/trading/risk-limits` });
    await r.fulfill({ response: res, json: { ...((await res.json()) as object), allowPendingOrders: false } });
  });
  /* Setelah tersambung lagi, semua data dimuat ulang termasuk batas risiko. */
  mock.scenario("putus");
  await expect(box.getByRole("button", { name: /^Buy 0,01 lot BTCUSD/ })).toBeDisabled();
  mock.scenario("normal");
  await expect(box.getByText("BTCUSD tidak menerima Limit dan Stop. Pilih Market.")).toBeVisible({ timeout: 20_000 });
  await expect(box.getByRole("button", { name: /^Buy 0,01 lot BTCUSD/ })).toBeDisabled();
  await box.getByText("Market", { exact: true }).click();
  await expect(box.getByRole("button", { name: /^Buy 0,01 lot BTCUSD/ })).toBeEnabled();
  expect(writes(mock)).toHaveLength(0);
});
