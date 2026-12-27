import { generateKeyPairSync } from "node:crypto";
import { expect, type Browser, type Page } from "@playwright/test";
import { at } from "../base";

export const ADMIN = "pemilik@example.com";
export const PASSWORD = process.env["NYX_UJI_PASSWORD"]!;
export const home = (page: Page) => page.getByRole("heading", { level: 1, name: "Beranda" });
export const waiting = (page: Page) => page.getByRole("heading", { name: "Belum ada akun Exness" });
export const enter = (page: Page) => page.getByRole("button", { name: "Masuk", exact: true });

/** Setiap browser datang dari alamat sendiri, supaya pembatas per IP satu test tidak mengenai test lain. */
let address = 0;
export const open = (browser: Browser) =>
  browser.newContext({
    baseURL: "http://localhost:3100",
    locale: "id-ID",
    extraHTTPHeaders: { "CF-Connecting-IP": `192.0.2.${++address}` },
  });
export async function login(page: Page, email = ADMIN, password = PASSWORD, keep = true): Promise<void> {
  await page.goto(at("/login"));
  await expect(enter(page)).toBeEnabled();
  await page.getByRole("checkbox", { name: "Ingat perangkat ini" }).setChecked(keep);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await enter(page).click();
}
/** Admin membuat pengguna lewat halaman Pengguna, seperti yang dilakukan pemilik. */
export async function invite(admin: Page, name: string): Promise<{ email: string; password: string }> {
  await admin.goto(at("/pengguna"));
  const form = admin.getByRole("form", { name: "Tambah pengguna" });
  const email = `${name.toLowerCase()}@example.com`;
  await form.getByLabel("Nama").fill(name);
  await form.getByLabel("Email").fill(email);
  await form.getByRole("button", { name: "Buat password acak" }).click();
  const password = await form.getByLabel("Password", { exact: true }).inputValue();
  await form.getByRole("button", { name: "Buat akun" }).click();
  await expect(form.getByRole("status")).toContainText(`Akun untuk ${email} dibuat.`);
  return { email, password };
}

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
export const call = <T>(page: Page, method: string, path: string, body?: unknown): Promise<Answer<T>> =>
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
export const items = async (page: Page, path: string) => (await call<{ items: Item[] }>(page, "GET", path)).body.items ?? [];

/** Kunci PEM ditempel ke kolom satu baris, seperti yang dilakukan pengguna. */
export async function connect(page: Page, number: string): Promise<void> {
  const form = page.getByRole("form", { name: "Tambah akun Exness" });
  await form.getByLabel("Nomor akun").fill(number);
  await form.getByLabel("Nama tampilan").fill(`Akun ${number}`);
  await form.getByLabel("API key", { exact: true }).fill(`kunci-${number}`);
  const pem = generateKeyPairSync("ed25519").privateKey.export({ type: "pkcs8", format: "pem" }).toString();
  await form.getByLabel("API secret", { exact: true }).fill(pem);
  await form.getByRole("button", { name: "Hubungkan" }).click();
}
/** Order manual tanpa Stop Loss, seperti bawaan tombol Buy cepat, kecuali diminta. */
export async function buy(page: Page, stopLoss = false): Promise<string> {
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
    ...(stopLoss ? { stopLoss: (bid - 200).toFixed(2) } : {}),
  });
  expect(r, JSON.stringify(r.body)).toMatchObject({ status: 202, body: { status: "confirmed" } });
  return r.body.positionId;
}
