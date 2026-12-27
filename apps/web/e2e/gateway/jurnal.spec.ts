import { expect, test, type Page } from "@playwright/test";
import type { Journal, JournalDetail } from "../../src/lib/api/types/journal";
import { at } from "../base";
import { buy, call, connect, home, invite, login, open } from "./bantu";

const read = async (page: Page, path = "/trading/journal") => (await call<Journal>(page, "GET", path)).body;

/** BTCUSD karena pasarnya buka setiap hari. */
test("jurnal: trade tercatat sendiri, terpisah per akun Exness, dan admin hanya bisa membaca", async ({ browser }) => {
  test.setTimeout(240_000);
  const contexts = [await open(browser), await open(browser)];
  const [admin, friend] = [await contexts[0]!.newPage(), await contexts[1]!.newPage()];
  await login(admin);
  await expect(home(admin)).toBeVisible();
  const made = await invite(admin, "Gita");
  await login(friend, made.email, made.password);
  await connect(friend, "10010005");
  await expect(home(friend)).toBeAttached({ timeout: 60_000 });
  let position = "";

  await test.step("posisi dibuka tanpa SL, dipasangi SL, lalu ditutup", async () => {
    position = await buy(friend);
    const p = (await call<{ items: { openPrice: string }[] }>(friend, "GET", "/trading/positions")).body.items[0]!;
    expect((await read(friend)).items).toEqual([]);
    /* Perekam membaca posisi tiap detik. */
    await friend.waitForTimeout(2500);
    const sl = (Number(p.openPrice) - 500).toFixed(2);
    expect((await call(friend, "POST", "/trading/orders", { orderType: "sltp", positionId: position, stopLoss: sl })).status).toBe(202);
    await friend.waitForTimeout(6000);
    expect((await call(friend, "DELETE", `/trading/positions/${position}`)).status).toBeLessThan(300);
    await expect.poll(async () => (await read(friend)).items.map((t) => t.positionId), { timeout: 60_000, intervals: [2000] }).toEqual([position]);
    const { body } = await call<JournalDetail>(friend, "GET", `/trading/journal/${position}`);
    expect(body).toMatchObject({ instrument: "BTCUSD", side: "buy", botId: "manual", exitReason: "MANUAL_CLOSE", watched: true });
    expect(Number(body.firstStopLoss)).toBe(Number(sl));
    expect(body.changes.map((c) => [c.field, c.from, Number(c.to)])).toEqual([["sl", null, Number(sl)]]);
    expect(body.best).not.toBeNull();
  });

  await test.step("teman membaca jurnalnya dan menulis catatan dari layar", async () => {
    await friend.goto(at("/jurnal"));
    await expect(friend.getByRole("region", { name: "Ringkasan jurnal" })).toContainText("1 trade");
    await friend.getByRole("button", { name: /BTCUSD.*Buy/ }).click();
    const box = friend.getByRole("dialog", { name: "Detail trade" });
    await expect(box).toContainText("Ditutup manual di");
    await expect(box).toContainText("Stop Loss dipasang di");
    await box.getByRole("button", { name: "FOMO" }).click();
    await box.getByLabel("Catatan", { exact: true }).fill("Catatan Gita");
    await box.getByRole("button", { name: "Simpan catatan" }).click();
    await expect(box.getByRole("status")).toHaveText("Catatan disimpan.");
  });

  await test.step("admin membaca lewat akun Gita, dan tidak ada rute untuk mengubahnya", async () => {
    const { body } = await call<{ items: { id: string; email: string }[] }>(admin, "GET", "/users");
    const id = body.items.find((u) => u.email === made.email)!.id;
    await admin.goto(at(`/pengguna/${id}/jurnal`));
    await expect(admin.getByRole("button", { name: /BTCUSD.*FOMO/ })).toBeVisible();
    expect((await call(admin, "PUT", `/users/${id}/trading/journal/${position}`, { note: "x" })).status).toBe(405);
    expect((await call(friend, "GET", `/users/${id}/trading/journal`)).status).toBe(403);
    /* Jurnal admin sendiri tidak memuat trade Gita. */
    expect(((await read(admin)).items ?? []).map((t) => t.positionId)).not.toContain(position);
  });

  await test.step("akun Exness lain punya jurnal sendiri, dan yang lama kembali saat akunnya dipakai lagi", async () => {
    await friend.goto(at("/akun"));
    await friend.getByRole("button", { name: "Tambah akun Exness" }).click();
    await connect(friend, "10010006");
    const card = (n: string) => friend.getByRole("group", { name: `Akun ${n}` });
    await expect(card("10010006")).toContainText("Dipakai", { timeout: 30_000 });
    expect((await read(friend)).items).toEqual([]);
    expect((await call(friend, "GET", `/trading/journal/${position}`)).status).toBe(404);
    await card("10010005").getByRole("button", { name: "Pakai akun ini" }).click();
    await card("10010005").getByRole("button", { name: "Pakai Akun 10010005" }).click();
    await expect(card("10010005")).toContainText("Dipakai", { timeout: 30_000 });
    expect((await read(friend)).items.map((t) => [t.positionId, t.note])).toEqual([[position, "Catatan Gita"]]);
  });
  for (const c of contexts) await c.close();
});
