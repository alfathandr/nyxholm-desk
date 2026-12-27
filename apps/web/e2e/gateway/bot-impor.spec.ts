import { expect, test } from "@playwright/test";
import { at } from "../base";
import { call, connect, home, invite, items, login, open } from "./bantu";

/** Aturan yang selalu terpenuhi, dan menutup posisinya sendiri satu candle kemudian. BTCUSD karena pasarnya buka setiap hari. */
const RULES = {
  versi: 1,
  nama: "Bot Teman",
  instrumen: ["BTCUSD"],
  timeframe: "M1",
  buy: [{ kiri: "close", op: ">", kanan: 0 }],
  stopLoss: { atr: 1.5 },
  takeProfit: { rr: 2 },
  jaga: { maksCandle: 1 },
};
interface Bots {
  items: { botId: string; botName: string; enabled: boolean; openPositionsCount: number; todayTrades: number; activeHoursWib: string[] }[];
}

/** Alur lengkap di gateway, engine, dan Exness tiruan: izin admin, impor, nyala, order, sampai admin melihat hasilnya. */
test("bot impor milik teman trading di akunnya sendiri, dan hanya admin yang bisa melihatnya", async ({ browser }) => {
  test.setTimeout(300_000);
  const contexts = [await open(browser), await open(browser)];
  const [admin, friend] = [await contexts[0]!.newPage(), await contexts[1]!.newPage()];
  await login(admin);
  await expect(home(admin)).toBeVisible();
  const made = await invite(admin, "Wulan");
  await login(friend, made.email, made.password);
  await connect(friend, "10010007");
  await expect(home(friend)).toBeAttached({ timeout: 60_000 });
  await admin.goto(at("/pengguna"));
  const card = admin.getByRole("region", { name: "Wulan", exact: true });

  await test.step("tanpa izin admin, impor ditolak server dan bagiannya tidak tampil", async () => {
    expect((await call(friend, "POST", "/trading/python-bots/custom", { text: JSON.stringify(RULES) })).status).toBe(403);
    await friend.goto(at("/bot"));
    await expect(friend.getByText("Belum ada bot yang diizinkan untuk akun Anda.").first()).toBeVisible();
    await expect(friend.getByRole("region", { name: "Bot buatan sendiri" })).toHaveCount(0);
    await card.getByRole("switch", { name: "Impor bot sendiri" }).click();
    await expect(card.getByRole("switch", { name: "Impor bot sendiri" })).toBeChecked();
    await expect.poll(async () => (await call(friend, "GET", "/trading/python-bots/custom")).status, { timeout: 30_000 }).toBe(200);
  });

  await test.step("teman mengimpor dari layar, dan JSON yang salah dijelaskan engine", async () => {
    await friend.reload();
    await friend.getByRole("button", { name: "Impor bot JSON" }).click();
    const box = friend.getByRole("dialog", { name: "Impor bot JSON" });
    await box.getByLabel("JSON bot").fill(JSON.stringify({ ...RULES, stopLoss: undefined, timeframe: "M2" }));
    await box.getByRole("button", { name: "Periksa" }).click();
    await expect(box.getByRole("alert")).toContainText("stopLoss: wajib diisi");
    await expect(box.getByRole("alert")).toContainText("timeframe: harus salah satu dari");
    await expect(box.getByRole("button", { name: "Salin pesan untuk AI" })).toBeVisible();
    await box.getByLabel("JSON bot").fill(JSON.stringify(RULES));
    await box.getByRole("button", { name: "Periksa" }).click();
    await expect(box.getByRole("status")).toContainText("Posisi ditutup setelah 1 candle M1");
    await box.getByRole("button", { name: "Simpan bot" }).click();
    const risk = friend.getByRole("dialog", { name: "Lot dan risiko Bot Teman" });
    await risk.getByRole("button", { name: "$100" }).click();
    await risk.getByRole("switch", { name: "Batasi risiko per trade" }).click();
    await risk.getByRole("button", { name: "Simpan lot dan risiko" }).click();
    await expect(friend.locator(".ly-toast")).toHaveText("Lot dan risiko Bot Teman tersimpan.");
    await risk.getByRole("button", { name: "Tutup panel" }).click();
  });

  const mine = async () => (await call<Bots>(friend, "GET", "/trading/python-bots")).body.items.find((b) => b.botName === "Bot Teman")!;
  await test.step("jadwal tersimpan dan bisa dimatikan lagi", async () => {
    await friend.getByRole("button", { name: "Pengaturan Bot Teman" }).click();
    await friend.getByRole("button", { name: "Jadwal", exact: true }).click();
    const box = friend.getByRole("dialog", { name: "Jadwal Bot Teman" });
    await box.getByRole("switch", { name: "Pakai jadwal" }).click();
    await box.getByRole("button", { name: "Simpan jadwal" }).click();
    await expect.poll(async () => (await mine()).activeHoursWib).toEqual(["Mon-Fri 14:00-23:00"]);
    await box.getByRole("switch", { name: "Pakai jadwal" }).click();
    await box.getByRole("button", { name: "Simpan jadwal" }).click();
    await expect.poll(async () => (await mine()).activeHoursWib).toEqual([]);
    await box.getByRole("button", { name: "Tutup panel" }).click();
  });

  await test.step("bot dinyalakan dan mengirim order di akun teman", async () => {
    expect((await call(friend, "PUT", "/trading/instrument", { instrument: "BTCUSD" })).status).toBe(200);
    await friend.getByRole("switch", { name: "Nyalakan Bot Teman" }).first().click();
    await friend.getByRole("alertdialog", { name: "Jalankan Bot Teman?" }).getByRole("button", { name: "Jalankan" }).click();
    await expect.poll(async () => (await mine()).enabled).toBe(true);
    await expect
      .poll(async () => (await mine()).openPositionsCount + (await mine()).todayTrades, { timeout: 150_000, intervals: [2000] })
      .toBeGreaterThan(0);
    expect((await items(friend, "/trading/history")).length).toBeGreaterThan(0);
  });

  await test.step("admin melihat bot dan PnL-nya, pengguna lain tidak, dan izin yang dicabut mematikan bot", async () => {
    await card.getByRole("link", { name: "Lihat akun Wulan" }).click();
    const row = admin.getByRole("group", { name: "Bot Teman" });
    await expect(row).toContainText("PnL hari ini");
    await row.getByRole("button", { name: "Aturan bot" }).click();
    await expect(row).toContainText("Posisi ditutup setelah 1 candle M1");
    const own = await call<Bots>(admin, "GET", "/trading/python-bots");
    expect((own.body.items ?? []).map((b) => b.botName)).not.toContain("Bot Teman");
    await admin.goto(at("/pengguna"));
    await card.getByRole("switch", { name: "Impor bot sendiri" }).click();
    await expect.poll(async () => (await call(friend, "GET", "/trading/python-bots/custom")).status, { timeout: 30_000 }).toBe(403);
    const { body } = await call<{ items: { id: string; email: string }[] }>(admin, "GET", "/users");
    const id = body.items.find((u) => u.email === made.email)!.id;
    await expect
      .poll(async () => (await call<Bots>(admin, "GET", `/users/${id}/trading/python-bots`)).body.items.find((b) => b.botName === "Bot Teman")?.enabled, {
        timeout: 30_000,
      })
      .toBe(false);
  });
  for (const c of contexts) await c.close();
});
