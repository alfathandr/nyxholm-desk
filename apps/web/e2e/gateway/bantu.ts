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
