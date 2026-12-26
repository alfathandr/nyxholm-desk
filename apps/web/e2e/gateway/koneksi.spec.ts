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

  let opened = "";
  await test.step("order pengguna memberi tahu pengguna itu saja, tanpa memanggil Hermes", async () => {
    const calls = hermes.seen.length;
    const before = sent().length;
    opened = await buy(friend);
    await expect.poll(() => sent().length, { timeout: 60_000 }).toBeGreaterThan(before);
    expect(sent().slice(before).map(([to]) => to)).toEqual([friendChat]);
    expect(sent()[before]![1]).toContain("BTCUSD");
    expect(hermes.seen.length).toBe(calls);
    for (const path of ["/wa/connection", "/wa/sessions", "/hermes/profiles", "/trading/ai/config", "/trading/events/settings"])
      expect((await call(friend, "GET", path)).status, path).toBe(403);
    expect((await call(friend, "POST", "/trading/chat/stream", { message: "halo" })).status).toBe(403);
    expect(hermes.seen.length).toBe(calls);
  });

  await test.step("order admin memberi tahu admin saja, dan lonceng masing-masing berbeda", async () => {
    const before = sent().length;
    await buy(admin);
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
    wa.server.closeAllConnections();
    await new Promise((done) => wa.server.close(done));
    await close(friend, opened);
    expect(await items(friend, "/trading/positions")).toEqual([]);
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
