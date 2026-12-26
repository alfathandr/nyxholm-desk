import { generateKeyPairSync } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";
import { at } from "../base";
import { home, invite, login, open, waiting } from "./bantu";

/**
 * Dua pengguna dengan dua akun Exness tiruan berjalan bersamaan: gateway, pengawas, dan dua proses engine asli.
 * Order memakai BTCUSD karena pasarnya buka setiap hari.
 */
interface Item {
  id: string;
  instrument: string;
  kind?: string;
  positionId?: string | null;
}
interface Answer<T> {
  status: number;
  body: T;
}
/** Panggilan dari dalam halaman memakai sesi browser itu sendiri, jadi pemiliknya ditentukan gateway. */
const call = <T>(page: Page, method: string, path: string, body?: unknown): Promise<Answer<T>> =>
  page.evaluate(
    async ([m, p, b]) => {
      const w = window as unknown as { uji?: { token: string; until: number } };
      if (!w.uji || w.uji.until < Date.now()) {
        const r = await fetch("/v1/auth/refresh", { method: "POST" });
        w.uji = { token: ((await r.json()) as { accessToken: string }).accessToken, until: Date.now() + 60_000 };
      }
      const r = await fetch(`/v1${p}`, {
        method: m!,
        headers: { Authorization: `Bearer ${w.uji.token}`, "Content-Type": "application/json", "Idempotency-Key": crypto.randomUUID() },
        ...(b ? { body: b } : {}),
      });
      return { status: r.status, body: r.status === 204 ? null : await r.json() };
    },
    [method, path, body === undefined ? "" : JSON.stringify(body)] as const,
  ) as Promise<Answer<T>>;
const items = async (page: Page, path: string) => (await call<{ items: Item[] }>(page, "GET", path)).body.items ?? [];

/** Kunci PEM ditempel ke kolom satu baris, seperti yang dilakukan pengguna. */
async function connect(page: Page, number: string): Promise<void> {
  const form = page.getByRole("form", { name: "Tambah akun Exness" });
  await form.getByLabel("Nomor akun").fill(number);
  await form.getByLabel("Nama tampilan").fill(`Akun ${number}`);
  await form.getByLabel("API key", { exact: true }).fill(`kunci-${number}`);
  const pem = generateKeyPairSync("ed25519").privateKey.export({ type: "pkcs8", format: "pem" }).toString();
  await form.getByLabel("API secret", { exact: true }).fill(pem);
  await form.getByRole("button", { name: "Hubungkan" }).click();
}
async function buy(page: Page): Promise<string> {
  expect((await call(page, "PUT", "/trading/instrument", { instrument: "BTCUSD" })).status).toBe(200);
  let bid = 0;
  await expect
    .poll(async () => {
      const s = await call<{ quote?: { bid: string; instrument: string } | null }>(page, "GET", "/trading/status");
      bid = Number(s.body.quote?.instrument.startsWith("BTC") ? s.body.quote.bid : 0);
      return bid;
    }, { timeout: 20_000 })
    .toBeGreaterThan(0);
  const r = await call<{ positionId: string }>(page, "POST", "/trading/positions", {
    instrument: "BTCUSD",
    side: "buy",
    volume: "0.01",
    stopLoss: (bid - 200).toFixed(2),
  });
  expect(r, JSON.stringify(r.body)).toMatchObject({ status: 202, body: { status: "confirmed" } });
  return r.body.positionId;
}

test("dua pengguna dengan dua akun berjalan bersamaan tanpa data tercampur", async ({ browser }) => {
  test.setTimeout(240_000);
  const [mine, his] = [await open(browser), await open(browser)];
  const [admin, friend] = [await mine.newPage(), await his.newPage()];
  await login(admin);
  await expect(home(admin)).toBeVisible();
  const made = await invite(admin, "Dewi");
  await login(friend, made.email, made.password);
  await expect(waiting(friend)).toBeVisible();

  let [own, other] = ["", ""];
  await test.step("masing-masing menghubungkan akunnya sendiri dari layar", async () => {
    await admin.goto(at("/akun"));
    await connect(admin, "10010001");
    await expect(admin.getByRole("group", { name: "Akun 10010001" })).toContainText("Dipakai", { timeout: 60_000 });
    /* Nomor yang sudah dipakai admin ditolak untuk pengguna lain. */
    await connect(friend, "10010001");
    const form = friend.getByRole("form", { name: "Tambah akun Exness" });
    await expect(form.getByRole("alert")).toHaveText("Nomor akun Exness ini sudah terdaftar.");
    await connect(friend, "10010002");
    await expect(home(friend)).toBeAttached({ timeout: 60_000 });
    await admin.goto(at());
    await expect(admin.locator(".nx-hero")).toContainText("5.000");
    await expect(friend.locator(".nx-hero")).toContainText("70.000");
    await expect(friend.locator(".nx-hero")).toContainText("USC");
    for (const p of [admin, friend]) await expect(p.locator(".nx-mode").filter({ hasText: "Demo" }).first()).toBeVisible();
  });

  await test.step("order masuk ke akun masing-masing, dan tidak terlihat oleh yang lain", async () => {
    [own, other] = await Promise.all([buy(admin), buy(friend)]);
    expect(own).toContain("10010001");
    expect(other).toContain("10010002");
    for (const [p, id] of [
      [admin, own],
      [friend, other],
    ] as const) {
      expect((await items(p, "/trading/positions")).map((x) => x.id)).toEqual([id]);
      await expect.poll(async () => (await items(p, "/trading/history")).map((x) => x.positionId)).toEqual([id]);
    }
    /* Menutup posisi milik orang lain tidak mungkin, walaupun nomornya diketahui. */
    expect((await call(friend, "DELETE", `/trading/positions/${own}`)).status).toBeGreaterThanOrEqual(400);
    expect((await items(admin, "/trading/positions")).map((x) => x.id)).toEqual([own]);
  });

  const { body: people } = await call<{ items: { id: string; email: string }[] }>(admin, "GET", "/users");
  const id = people.items.find((u) => u.email === made.email)!.id;
  await test.step("admin melihat akun pengguna, pengguna tidak melihat akun siapa pun", async () => {
    await admin.goto(at("/pengguna"));
    const card = admin.getByRole("region", { name: "Dewi", exact: true });
    await expect(card).toContainText("Engine: Berjalan");
    await expect(card.locator("dl")).toContainText("70.000,00 USC");
    await card.getByRole("link", { name: "Lihat akun Dewi" }).click();
    await expect(admin.locator(".nx-pos")).toHaveCount(1);
    await expect(admin.locator(".nx-pos")).toContainText("BTCUSD");
    expect((await call(admin, "DELETE", `/users/${id}/trading/positions/${other}`)).status).toBeGreaterThanOrEqual(400);
    expect((await call(friend, "GET", "/users/trading")).status).toBe(403);
    expect((await call(friend, "GET", `/users/${id}/trading/positions`)).status).toBe(403);
    expect((await call(friend, "GET", "/trading/autopilot/state")).status).toBe(403);
  });

  await test.step("satu engine dimatikan, yang lain tetap jalan", async () => {
    const started = () => [...readFileSync(process.env["NYX_UJI_SUP_LOG"]!, "utf8").matchAll(new RegExp(`engine ${id} started on port \\d+ \\(pid (\\d+)\\)`, "g"))];
    expect(started()).toHaveLength(1);
    process.kill(Number(started()[0]![1]), "SIGKILL");
    expect((await call(friend, "GET", "/trading/positions")).status).toBe(502);
    expect((await items(admin, "/trading/positions")).map((x) => x.id)).toEqual([own]);
    await expect.poll(async () => (await call(friend, "GET", "/trading/positions")).status, { timeout: 60_000 }).toBe(200);
    expect(started()).toHaveLength(2);
    expect((await items(friend, "/trading/positions")).map((x) => x.id)).toEqual([other]);
    /* Menyala ulang tidak mengunci trading. */
    expect((await call<{ haltActive: boolean }>(friend, "GET", "/trading/status")).body.haltActive).toBe(false);
  });

  await test.step("ganti akun mengganti riwayat, dan kembali memunculkannya lagi", async () => {
    await expect
      .poll(async () => (await call(friend, "DELETE", `/trading/positions/${other}`)).status, { timeout: 30_000, intervals: [2000] })
      .toBe(202);
    await expect.poll(async () => (await items(friend, "/trading/history")).length).toBe(2);
    const before = (await items(friend, "/trading/history")).map((x) => x.id);

    await friend.goto(at("/akun"));
    await friend.getByRole("button", { name: "Tambah akun Exness" }).click();
    await connect(friend, "10010003");
    const [first, second] = ["Akun 10010002", "Akun 10010003"].map((name) => friend.getByRole("group", { name })) as [
      ReturnType<Page["getByRole"]>,
      ReturnType<Page["getByRole"]>,
    ];
    await expect(second).toContainText("Dipakai", { timeout: 30_000 });
    await expect(first).not.toContainText("Dipakai");
    expect(await items(friend, "/trading/history")).toEqual([]);
    expect(await items(friend, "/trading/positions")).toEqual([]);
    expect((await call<{ balance: string }>(friend, "GET", "/trading/account")).body.balance).toBe("900.00");

    await first.getByRole("button", { name: "Pakai akun ini" }).click();
    await first.getByRole("button", { name: "Pakai Akun 10010002" }).click();
    await expect(first).toContainText("Dipakai", { timeout: 30_000 });
    expect((await items(friend, "/trading/history")).map((x) => x.id)).toEqual(before);
    await friend.goto(at());
    await expect(friend.getByText("BTCUSD").first()).toBeVisible();
    /* Riwayat dan posisi admin tidak berubah selama semua itu. */
    expect((await items(admin, "/trading/history")).map((x) => x.positionId)).toEqual([own]);
    expect((await items(admin, "/trading/positions")).map((x) => x.id)).toEqual([own]);
  });

  let left = "";
  await test.step("izin bot dicabut: bot berhenti, posisi yang terbuka tidak ditutup", async () => {
    left = await buy(friend);
    const bots = async () => (await call<{ items: { botId: string; enabled: boolean }[] }>(friend, "GET", "/trading/python-bots")).body.items;
    expect(await bots()).toEqual([]);
    const start = () => call(friend, "POST", "/trading/python-bots/mm_hunter/start", { executionMode: "live", confirmLive: true });
    expect((await start()).status).toBe(403);
    const grant = (list: string[]) => call(admin, "PATCH", `/users/${id}`, { bots: list });
    expect((await grant(["mm_hunter"])).status).toBe(200);
    expect((await start()).status).toBe(200);
    expect((await bots()).map((b) => [b.botId, b.enabled])).toEqual([["mm_hunter", true]]);
    const seen = async () =>
      (await call<{ items: { botId: string; enabled: boolean }[] }>(admin, "GET", `/users/${id}/trading/python-bots`)).body.items;
    expect((await seen()).find((b) => b.botId === "mm_hunter")!.enabled).toBe(true);
    expect((await grant([])).status).toBe(200);
    expect((await seen()).every((b) => !b.enabled)).toBe(true);
    expect((await items(friend, "/trading/positions")).map((x) => x.id)).toEqual([left]);
  });

  await test.step("pengguna dinonaktifkan: keluar, posisinya tetap ada, admin diperingatkan", async () => {
    await admin.goto(at("/pengguna"));
    const card = admin.getByRole("region", { name: "Dewi", exact: true });
    await card.getByRole("button", { name: "Nonaktifkan" }).click();
    await card.getByRole("button", { name: "Nonaktifkan Dewi" }).click();
    await expect(card.locator(".nx-pill")).toHaveText("Nonaktif");
    await expect(card).toContainText("masih punya 1 posisi terbuka", { timeout: 30_000 });
    expect((await items(admin, `/users/${id}/trading/positions`)).map((x) => x.id)).toEqual([left]);
    await friend.goto(at());
    await expect(friend).toHaveURL(/\/login$/);
  });
  for (const c of [mine, his]) await c.close();
});
