import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { expect, test, type Page } from "@playwright/test";
import { at } from "../base";
import { buy, call, connect, home, invite, items, login, open, waiting } from "./bantu";

/** OpenWA dan Hermes tiruan. Yang dicatat hanya permintaan yang membawa kunci yang benar. */
const KEY = "kunci-contoh-uji";
interface Fake {
  url: string;
  server: Server;
  seen: { path: string; body: Record<string, unknown> }[];
}
async function serve(answer: (path: string) => unknown): Promise<Fake> {
  const seen: Fake["seen"] = [];
  const server = createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      const path = req.url!.split("?")[0]!;
      const allowed = path === "/api/health" || req.headers["x-api-key"] === KEY || req.headers.authorization === `Bearer ${KEY}`;
      if (allowed) seen.push({ path, body: raw ? JSON.parse(raw) : {} });
      const body = allowed ? answer(path) : { message: "invalid api key" };
      res.writeHead(allowed ? (body ? 200 : 404) : 401, { "Content-Type": "application/json" }).end(JSON.stringify(body ?? {}));
    });
  });
  await new Promise<void>((done) => server.listen(0, "127.0.0.1", done));
  return { url: `http://127.0.0.1:${(server.address() as AddressInfo).port}`, server, seen };
}
const region = (page: Page, name: string) => page.getByRole("region", { name, exact: true });

/** Posisi ditutup broker karena Stop Loss atau Take Profit kena, bukan oleh pengguna. */
const hit = async (account: string, position: string, reason: "sl" | "tp") =>
  expect((await fetch(`http://127.0.0.1:4600/__uji/close/${account}/${position}/${reason}`, { method: "POST" })).status).toBe(200);
const close = (page: Page, id: string) =>
  expect.poll(async () => (await call(page, "DELETE", `/trading/positions/${id}`)).status, { timeout: 30_000, intervals: [2000] }).toBe(202);

test("admin menyambungkan OpenWA dan Hermes, lalu notifikasi hanya sampai ke pemilik akun", async ({ browser }) => {
  test.setTimeout(240_000);
  const wa = await serve((p) =>
    p === "/api/health"
      ? { status: "ok", version: "0.10.6" }
      : p === "/api/auth/validate"
        ? { valid: true, role: "operator" }
        : p === "/api/sessions"
          ? [{ id: "main", name: "Nomor meja", status: "ready", phone: "6281234567890", engineLoaded: true }]
          : /^\/api\/sessions\/main\/messages/.test(p)
            ? { id: "m1" }
            : null,
  );
  const hermes = await serve((p) => (p.endsWith("/v1/models") ? { data: [{ id: "hermes-agent" }] } : null));
  /** Nomor tujuan dan isi setiap pesan yang benar-benar dikirim gateway. */
  const sent = () => wa.seen.filter((c) => c.path.includes("/messages")).map((c) => [String(c.body["chatId"]), JSON.stringify(c.body)] as const);
  const [mine, his] = [await open(browser), await open(browser)];
  const [admin, friend] = [await mine.newPage(), await his.newPage()];

  await login(admin);
  await expect(home(admin).or(waiting(admin))).toBeVisible();
  const made = await invite(admin, "Rani");
  await login(friend, made.email, made.password);
  await expect(waiting(friend)).toBeVisible();

  await test.step("admin menyambungkan keduanya dari layar", async () => {
    await admin.goto(at("/koneksi"));
    const box = region(admin, "OpenWA");
    await box.getByLabel("Alamat").fill(wa.url);
    await box.getByRole("switch", { name: /Jaringan privat/ }).click();
    await box.getByLabel("API key", { exact: true }).fill("salah");
    await box.getByRole("button", { name: "Tes dan simpan" }).click();
    await expect(box.getByRole("alert")).toHaveText("API key ditolak OpenWA.");
    await box.getByLabel("API key", { exact: true }).fill(KEY);
    await box.getByRole("button", { name: "Tes dan simpan" }).click();
    await box.getByRole("button", { name: "Pakai sesi Nomor meja" }).click();
    await expect(box.getByRole("group", { name: "Nomor meja" })).toContainText("Dipakai");

    const form = admin.getByRole("form", { name: "Tambah profil Hermes" });
    await form.getByLabel("Nama").fill("Utama");
    await form.getByLabel("Alamat").fill(hermes.url);
    await form.getByRole("switch", { name: /Jaringan privat/ }).click();
    await form.getByLabel("API key", { exact: true }).fill("salah");
    await form.getByRole("button", { name: "Tes dan simpan" }).click();
    await expect(form.getByRole("alert")).toContainText("API key ditolak Hermes.");
    await form.getByLabel("API key", { exact: true }).fill(KEY);
    await form.getByRole("button", { name: "Tes dan simpan" }).click();
    await expect(region(admin, "Hermes").getByRole("group", { name: "Utama" })).toContainText("Dipakai");
    /* Kunci tidak pernah kembali ke browser. */
    for (const path of ["/wa/connection", "/hermes/profiles"]) expect(JSON.stringify((await call(admin, "GET", path)).body)).not.toContain(KEY);
  });

  const notify = async (page: Page, number: string) => {
    await page.goto(at("/akun"));
    const box = region(page, "Notifikasi WhatsApp");
    await box.getByRole("switch", { name: /Kirim notifikasi ke WhatsApp/ }).click();
    await box.getByLabel("Nomor WhatsApp Anda").fill(number);
    await box.getByRole("button", { name: "Simpan notifikasi" }).click();
    await expect(box.getByRole("status")).toHaveText("Pengaturan notifikasi tersimpan.");
    return box;
  };
  const [ownerChat, friendChat] = ["6281100000001@c.us", "6281100000002@c.us"];
  await test.step("masing-masing mengisi nomornya sendiri, dan pesan uji sampai ke nomor itu", async () => {
    /* Akun admin sudah ada bila test lain di database yang sama berjalan lebih dulu. */
    const { body } = await call<{ accounts: unknown[] | null }>(admin, "GET", "/trading/accounts");
    await admin.goto(at("/akun"));
    if (!body.accounts?.length) await connect(admin, "10010001");
    await expect(admin.getByRole("group", { name: "Akun 10010001" })).toContainText("Dipakai", { timeout: 60_000 });
    for (const x of await items(admin, "/trading/positions")) await close(admin, x.id);
    await connect(friend, "10010004");
    await expect(home(friend)).toBeAttached({ timeout: 60_000 });
    await notify(admin, "0811 0000 0001");
    const box = await notify(friend, "+62 811-0000-0002");
    await box.getByRole("button", { name: "Kirim pesan uji" }).click();
    await expect(box.getByRole("status")).toHaveText("Pesan uji dikirim ke +6281100000002.");
    expect(sent().map(([to]) => to)).toEqual([friendChat]);
  });

  await test.step("daftar sendiri menjadi pengguna biasa, lalu password diganti dengan kode dari WhatsApp", async () => {
    const theirs = await open(browser);
    const page = await theirs.newPage();
    await page.goto(at("/daftar"));
    await page.getByLabel("Nama").fill("Sari");
    await page.getByLabel("Email").fill("sari@example.com");
    await page.getByLabel("Nomor WhatsApp").fill("0811 0000 0003");
    await page.getByLabel("Password", { exact: true }).fill("password-pertama-sari");
    await page.getByRole("button", { name: "Daftar" }).click();
    await expect(waiting(page)).toBeVisible();
    const { body } = await call<{ items: { email: string; role: string }[] }>(admin, "GET", "/users");
    expect(body.items.find((u) => u.email === "sari@example.com")?.role).toBe("user");
    expect((await call(page, "GET", "/users")).status).toBe(403);

    const other = await open(browser);
    const forgot = await other.newPage();
    await forgot.goto(at("/lupa-password"));
    await forgot.getByLabel("Email").fill("sari@example.com");
    const before = sent().length;
    await forgot.getByRole("button", { name: "Kirim kode" }).click();
    await expect.poll(() => sent().length, { timeout: 20_000 }).toBe(before + 1);
    const [to, text] = sent()[before]!;
    expect(to).toBe("6281100000003@c.us");
    const code = /\b\d{6}\b/.exec(text.replace(to, ""))![0];
    await forgot.getByLabel("Kode dari WhatsApp").fill(code);
    await forgot.getByLabel("Password baru").fill("password-kedua-sari");
    await forgot.getByRole("button", { name: "Simpan dan masuk" }).click();
    await expect(waiting(forgot)).toBeVisible();
    /* Perangkat yang masuk dengan password lama ikut keluar. */
    await page.goto(at());
    await expect(page.getByRole("heading", { name: "Masuk" })).toBeVisible();
    for (const c of [theirs, other]) await c.close();
  });

  await test.step("order manual pengguna tidak mengirim pesan, Stop Loss yang kena baru mengirim, tanpa memanggil Hermes", async () => {
    const calls = hermes.seen.length;
    const before = sent().length;
    const opened = await buy(friend);
    const levels = async () => {
      const p = (await call<{ items: { id: string; stopLoss?: string | null; takeProfit?: string | null }[] }>(friend, "GET", "/trading/positions")).body.items.find((x) => x.id === opened);
      return [Number(p?.stopLoss ?? 0), Number(p?.takeProfit ?? 0)];
    };
    expect(await levels()).toEqual([0, 0]);
    const put = { instrument: "BTCUSD", orderType: "sltp", positionId: opened };
    expect((await call(friend, "POST", "/trading/orders", { ...put, stopLoss: "90000" })).status).toBe(202);
    await expect.poll(levels).toEqual([90000, 0]);
    const order = async () => (await items(friend, "/trading/orders")).find((x) => x.positionId === opened)?.id;
    await expect.poll(order).toBeTruthy();
    const level = async (body: unknown) => expect((await call(friend, "PATCH", `/trading/orders/${await order()}`, body)).status).toBe(202);
    await level({ takeProfit: "99000" });
    await expect.poll(levels).toEqual([90000, 99000]);
    await level({ stopLoss: "90500" });
    await expect.poll(levels).toEqual([90500, 99000]);
    await level({ stopLoss: null, takeProfit: null });
    await expect.poll(levels).toEqual([0, 0]);
    expect((await call(friend, "POST", "/trading/orders", { ...put, stopLoss: "90000" })).status).toBe(202);
    const second = await buy(friend);
    const all = await call<unknown>(friend, "POST", "/trading/positions/close-many", { which: "all" });
    expect(all.status, JSON.stringify(all.body)).toBeLessThan(300);
    await expect.poll(() => items(friend, "/trading/positions")).toEqual([]);
    expect(second).not.toBe(opened);
    const kept = await buy(friend);
    await friend.waitForTimeout(5_000);
    expect(sent().length).toBe(before);
    await hit("10010004", kept, "sl");
    await expect.poll(() => sent().length, { timeout: 60_000 }).toBeGreaterThan(before);
    expect(sent().slice(before).map(([to]) => to)).toEqual([friendChat]);
    expect(sent()[before]![1]).toMatch(/Manual Kena (Stop Loss|SL\+|Break Even) Buy BTC\/USD/); // tergantung harga saat itu
    expect(hermes.seen.length).toBe(calls);
    for (const path of ["/wa/connection", "/wa/sessions", "/hermes/profiles", "/trading/ai/config", "/trading/events/settings"])
      expect((await call(friend, "GET", path)).status, path).toBe(403);
    expect((await call(friend, "POST", "/trading/chat/stream", { message: "halo" })).status).toBe(403);
    expect(hermes.seen.length).toBe(calls);
  });

  await test.step("order admin memberi tahu admin saja, dan lonceng masing-masing berbeda", async () => {
    const before = sent().length;
    await hit("10010001", await buy(admin), "tp");
    await expect.poll(() => sent().length, { timeout: 60_000 }).toBeGreaterThan(before);
    expect(new Set(sent().slice(before).map(([to]) => to))).toEqual(new Set([ownerChat]));
    /* Kontrol: Hermes tiruan memang mencatat panggilan dari akun admin. */
    expect(hermes.seen.length).toBeGreaterThan(0);
    const events = async (page: Page) => (await call<{ events: { id: string }[] }>(page, "GET", "/trading/events")).body.events.map((e) => e.id);
    const [a, b] = [await events(admin), await events(friend)];
    expect(b.length).toBeGreaterThan(0);
    expect(a.filter((id) => b.includes(id))).toEqual([]);
  });

  await test.step("OpenWA mati: posisi tetap bisa ditutup, dan kegagalannya tercatat", async () => {
    const [opened, last] = [await buy(friend), await buy(friend)];
    wa.server.closeAllConnections();
    await new Promise((done) => wa.server.close(done));
    await close(friend, opened);
    await hit("10010004", last, "sl");
    await expect.poll(() => items(friend, "/trading/positions"), { timeout: 40_000 }).toEqual([]);
    await expect
      .poll(async () => (await call<{ events: { waDeliveryStatus?: string }[] }>(friend, "GET", "/trading/events")).body.events.some((e) => e.waDeliveryStatus === "failed"), {
        timeout: 60_000,
      })
      .toBe(true);
    await friend.goto(at());
    await friend.getByRole("button", { name: "Notifikasi", exact: true }).click();
    await expect(friend.getByText("Tidak terkirim ke WhatsApp").first()).toBeVisible();
  });
  hermes.server.close();
  for (const c of [mine, his]) await c.close();
});
