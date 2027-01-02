import { expect, test } from "@playwright/test";
import { at } from "../base";
import { buy, call, connect, enter, home, invite, items, login, open } from "./bantu";

interface Alarms {
  items: { id: string; price: string; triggeredAt: string | null }[];
  marginLevelPct: number | null;
}
interface Replay {
  running: { progress: number } | null;
  result: { trades: number; instrument: string; note?: string } | null;
  error: string | null;
}

/** Alarm, jeda berita, uji data lampau, dan penghapusan akun, dari layar sampai engine asli. */
test("alarm berbunyi, bot diuji di data lampau, lalu akunnya dihapus admin", async ({ browser }) => {
  test.setTimeout(300_000);
  const contexts = [await open(browser), await open(browser)];
  const [admin, friend] = [await contexts[0]!.newPage(), await contexts[1]!.newPage()];
  await login(admin);
  await expect(home(admin)).toBeVisible();
  const made = await invite(admin, "Nadia");
  await login(friend, made.email, made.password);
  await connect(friend, "10010008");
  await expect(home(friend)).toBeAttached({ timeout: 60_000 });
  await buy(friend);

  await test.step("alarm di kedua sisi harga dipasang, dan yang tercapai berbunyi satu kali", async () => {
    const { body } = await call<{ quote: { bid: string } }>(friend, "GET", "/trading/status");
    const bid = Number(body.quote.bid);
    await friend.goto(at("/terminal"));
    await friend.getByRole("button", { name: "Alarm harga" }).click();
    const box = friend.getByRole("region", { name: "Alarm harga" });
    for (const d of [4, -4]) {
      await box.getByLabel("Harga alarm", { exact: true }).fill((bid + d).toFixed(2));
      await box.getByRole("button", { name: "Pasang alarm" }).click();
      await expect(box.getByRole("button", { name: "Pasang alarm" })).toBeEnabled();
    }
    const read = async () => (await call<Alarms>(friend, "GET", "/trading/alarms")).body;
    expect((await read()).items).toHaveLength(2);
    expect((await read()).marginLevelPct).toBe(150);
    await expect(friend.locator(".nx-alert").filter({ hasText: "tercapai" }).first()).toBeVisible({ timeout: 90_000 });
    expect((await read()).items.some((a) => a.triggeredAt)).toBe(true);
    /* Alarm orang lain tidak terlihat. */
    expect((await call<Alarms>(admin, "GET", "/trading/alarms")).body.items ?? []).toEqual([]);
  });

  await test.step("jeda berita tersimpan, dan uji 7 hari selesai tanpa order", async () => {
    await admin.goto(at("/pengguna"));
    const card = admin.getByRole("region", { name: "Nadia", exact: true });
    await card.getByRole("switch", { name: "MM Hunter" }).click();
    await expect(card.getByRole("switch", { name: "MM Hunter" })).toBeChecked();
    const before = (await items(friend, "/trading/positions")).map((p) => p.id);
    await friend.goto(at("/bot"));
    await friend.getByRole("button", { name: "Pengaturan MM Hunter" }).click({ timeout: 30_000 });
    await friend.getByRole("button", { name: "Jeda berita" }).click();
    await friend.getByRole("switch", { name: "Jeda saat berita besar" }).click();
    await friend.getByRole("button", { name: "Simpan jeda berita" }).click();
    await expect(friend.locator(".ly-toast")).toHaveText("Jeda berita MM Hunter tersimpan.");
    await friend.getByRole("dialog").getByRole("button", { name: "Tutup panel" }).click();

    await friend.getByRole("button", { name: "Pengaturan MM Hunter" }).click();
    await friend.getByRole("button", { name: "Uji di data lampau" }).click();
    const box = friend.getByRole("dialog", { name: "Uji data lampau MM Hunter" });
    await box.getByRole("radio", { name: "BTC" }).click();
    await box.getByRole("button", { name: "Mulai uji" }).click();
    await expect(box.getByRole("status")).toContainText("%");
    const read = async () => (await call<Replay>(friend, "GET", "/trading/python-bots/mm_hunter/replay")).body;
    await expect.poll(async () => (await read()).running, { timeout: 150_000, intervals: [1000] }).toBeNull();
    const done = await read();
    expect(done.error).toBeNull();
    expect(done.result?.instrument).toBe("BTCUSD");
    expect(done.result?.note ?? "").not.toMatch(/candle|Harga belum/);
    expect((await items(friend, "/trading/positions")).map((p) => p.id)).toEqual(before);
  });

  await test.step("rapor sinyal dihitung engine asli, setelah biaya, tanpa order", async () => {
    const before = (await items(friend, "/trading/positions")).map((p) => p.id);
    await friend.goto(at("/rapor"));
    await friend.getByRole("radio", { name: "BTC" }).click();
    await friend.getByRole("radio", { name: "7 hari" }).click();
    await friend.getByRole("button", { name: "Hitung rapor" }).click();
    for (const name of ["Rekomendasi Entry", "Pola candle A dan A+"])
      await expect(friend.getByRole("region", { name, exact: true })).toBeVisible({ timeout: 90_000 });
    await expect(friend.getByRole("region", { name: "Cara menghitung" })).toContainText("jadi spread saat laporan dibuat dipakai terus");
    expect((await items(friend, "/trading/positions")).map((p) => p.id)).toEqual(before);
  });

  await test.step("halaman kesehatan membaca engine dan cadangan yang sebenarnya, hanya untuk admin", async () => {
    await admin.goto(at("/kesehatan"));
    const engine = admin.getByRole("region", { name: /^Engine Nadia/ });
    await expect(engine).toContainText("Tersambung", { timeout: 30_000 });
    await expect(engine).toContainText("MB");
    await expect(admin.getByRole("region", { name: "Cadangan database" })).toContainText("Belum ada cadangan yang tercatat.");
    expect((await call(friend, "GET", "/system/health")).status).toBe(403);
  });

  await test.step("admin menghapus akunnya setelah menyetujui posisi yang masih terbuka", async () => {
    await admin.goto(at("/pengguna"));
    const card = admin.getByRole("region", { name: "Nadia", exact: true });
    await card.getByRole("button", { name: "Hapus akun" }).click();
    await card.getByRole("button", { name: "Hapus Nadia" }).click();
    await expect(card.getByRole("alert")).toHaveText("Pengguna ini masih punya 1 posisi terbuka di Exness.");
    await card.getByRole("button", { name: "Tetap hapus" }).click();
    await expect(card).toHaveCount(0);
    await friend.goto(at("/login"));
    await expect(enter(friend)).toBeEnabled();
    await friend.getByLabel("Email").fill(made.email);
    await friend.getByLabel("Password", { exact: true }).fill(made.password);
    await enter(friend).click();
    await expect(friend.getByRole("alert").first()).toContainText("salah");
    const { body } = await call<{ items: { email: string }[] }>(admin, "GET", "/users");
    expect(body.items.map((u) => u.email)).not.toContain(made.email);
  });
  for (const c of contexts) await c.close();
});
