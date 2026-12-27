import { mkdir, writeFile } from "node:fs/promises";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { at, url } from "./base";
import { storageDump } from "./storage";

/* Mock dipakai bersama semua test, jadi keadaan "belum masuk" dipasang per halaman lewat route. */
const answer = (status: number, body: unknown) => ({ status, contentType: "application/json", body: JSON.stringify(body) });
const USER = { id: "u1", email: "pemilik@example.com", name: "Pemilik", role: "admin", bots: [], tradingReady: true };
const tokens = () => ({ accessToken: "token-rahasia-uji", expiresAt: new Date(Date.now() + 900_000).toISOString(), user: USER });
const signedOut = (page: Page) =>
  page.route("**/v1/auth/refresh", (r) => r.fulfill(answer(401, { title: "Authentication required", code: "unauthenticated" })));
const enter = (page: Page) => page.getByRole("button", { name: "Masuk", exact: true });
const fill = async (page: Page, password = "password-contoh") => {
  await page.getByLabel("Email").fill("pemilik@example.com");
  await page.getByLabel("Password", { exact: true }).fill(password);
};

const SIZES = [
  ["Masuk", 390, 844],
  ["TMasuk", 834, 1194],
  ["TLMasuk", 1194, 834],
  ["DMasuk", 1440, 900],
] as const;

for (const [name, width, height] of SIZES)
  /* Formnya berbeda dari desain: email dan password menggantikan passkey. Panel pasar tetap harus sama. */
  test(`panel pasar di layar masuk sama dengan desain ${name}`, async ({ page, browser }) => {
    /* Desain dirender dari berkas aslinya, lalu data contohnya dipakai sebagai jawaban chart publik. */
    const design = await browser.newPage({ viewport: { width, height }, reducedMotion: "reduce", locale: "id-ID" });
    await design.goto(`http://127.0.0.1:4400/desain/ui/${name}.dc.html`);
    await expect(design.getByText("Masuk dengan passkey")).toBeVisible();
    const closes = await design.evaluate(() =>
      (window as unknown as { NyxDemo: { spec: { XAUUSD: { candles: { c: number }[] } } } }).NyxDemo.spec.XAUUSD.candles.map(
        (c) => c.c,
      ),
    );
    const items = closes.map((c, i) => ({ time: i * 300, open: `${c}`, high: `${c}`, low: `${c}`, close: `${c}` }));
    await page.route("**/v1/public/trading/chart", (r) =>
      r.fulfill(answer(200, { instrument: "XAUUSD", items, quote: { bid: "4482.15", isStale: false } })),
    );
    await signedOut(page);
    await page.setViewportSize({ width, height });
    await page.goto(at("/login"));
    await expect(enter(page)).toBeEnabled();
    await expect(page.getByText("4.482,15")).toBeVisible();

    /* Yang memang berbeda: instrumen lain tidak ada di chart publik. */
    const tame = (p: Page) =>
      p.evaluate(async () => {
        const css = document.createElement("style");
        css.textContent = "*{caret-color:transparent!important}";
        document.head.append(css);
        const all = [...document.querySelectorAll<HTMLElement>("body *")];
        const own = (e: HTMLElement) =>
          [...e.childNodes]
            .filter((n) => n.nodeType === 3)
            .map((n) => n.nodeValue)
            .join("");
        for (const e of all) {
          if (["BTCUSD", "ETHUSD", "EURUSD", "XAGUSD", "GBPUSD", "USDJPY"].includes(own(e)))
            e.closest<HTMLElement>(".caption")!.parentElement!.style.visibility = "hidden";
        }
        await document.fonts.ready;
      });
    await Promise.all([tame(page), tame(design)]);
    const clip = (await page.locator("div:has(> main) + div, div:has(+ div > main)").first().boundingBox())!;
    expect(clip.height).toBeGreaterThan(300);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
    const [a, b] = [await design.screenshot({ clip }), await page.screenshot({ clip })];
    const off = await page.evaluate(
      async ([x, y]) => {
        const load = async (s: string) => {
          const i = new Image();
          i.src = `data:image/png;base64,${s}`;
          await i.decode();
          const c = new OffscreenCanvas(i.width, i.height).getContext("2d")!;
          c.drawImage(i, 0, 0);
          return c.getImageData(0, 0, i.width, i.height).data;
        };
        const [p, q] = [await load(x!), await load(y!)];
        let n = 0;
        for (let i = 0; i < p.length; i += 4)
          if (Math.max(Math.abs(p[i]! - q[i]!), Math.abs(p[i + 1]! - q[i + 1]!), Math.abs(p[i + 2]! - q[i + 2]!)) > 24) n++;
        return (n * 400) / p.length;
      },
      [a.toString("base64"), b.toString("base64")],
    );
    const out = process.env["GALERI_OUT"];
    if (out) {
      await mkdir(out, { recursive: true });
      await writeFile(`${out}/${name}-desain.png`, a);
      await writeFile(`${out}/${name}-app.png`, b);
    }
    console.log(`${name}: ${off.toFixed(3)}% piksel berbeda`);
    expect(off).toBeLessThan(0.5);
    await design.close();
  });

test("masuk dengan email dan password, dan token tidak tersimpan di browser", async ({ page }) => {
  await signedOut(page);
  let sent: unknown;
  await page.route("**/v1/auth/login", (r) => {
    sent = r.request().postDataJSON();
    return r.fulfill(answer(200, tokens()));
  });
  await page.goto(at());
  await expect(page).toHaveURL(url("/login"));
  await expect(enter(page)).toBeEnabled();
  await fill(page);
  await page.getByLabel("Password", { exact: true }).press("Enter");
  await expect(page).toHaveURL(url());
  await expect(page.getByRole("heading", { name: "Beranda" })).toBeVisible();
  expect(sent).toEqual({ email: "pemilik@example.com", password: "password-contoh", remember: true });
  const dump = await storageDump(page);
  for (const secret of ["token-rahasia-uji", "password-contoh"]) expect(dump).not.toContain(secret);
});

test("password bisa dilihat dan disembunyikan, dan kolomnya dikenali pengelola password", async ({ page }) => {
  await signedOut(page);
  await page.goto(at("/login"));
  await fill(page);
  const box = page.getByLabel("Password", { exact: true });
  await expect(page.getByLabel("Email")).toHaveAttribute("autocomplete", "username");
  await expect(box).toHaveAttribute("autocomplete", "current-password");
  await expect(box).toHaveAttribute("type", "password");
  await page.getByRole("button", { name: "Lihat password" }).click();
  await expect(box).toHaveAttribute("type", "text");
  await page.getByRole("button", { name: "Sembunyikan password" }).click();
  await expect(box).toHaveAttribute("type", "password");
});

test("pesan kesalahan login, dan emailnya tidak hilang", async ({ page }) => {
  await signedOut(page);
  await page.goto(at("/login"));
  await fill(page, "salah");
  const say = async (status: number, body: unknown, text: string, headers = {}) => {
    await page.unroute("**/v1/auth/login");
    await page.route("**/v1/auth/login", (r) => r.fulfill({ ...answer(status, body), headers }));
    await enter(page).click();
    await expect(page.locator("main").getByRole("alert")).toHaveText(text);
    await expect(enter(page)).toBeEnabled();
    await expect(page.getByLabel("Email")).toHaveValue("pemilik@example.com");
  };
  await say(401, { code: "invalid_credentials", title: "Email atau password salah." }, "Email atau password salah.");
  await say(429, { code: "temporarily_locked", title: "x" }, "Terlalu banyak percobaan. Coba lagi dalam 30 detik.", {
    "Retry-After": "30",
  });
  await say(502, {}, "Server Nyxholm tidak menjawab. Coba lagi.");
});

test("server tidak menjawab, lalu pulih", async ({ page }) => {
  await page.route("**/v1/auth/refresh", (r) => r.abort());
  await page.goto(at());
  await expect(page.locator("main").getByRole("alert")).toHaveText("Server Nyxholm tidak menjawab.");
  await page.unroute("**/v1/auth/refresh");
  await page.getByRole("button", { name: "Coba lagi" }).click();
  await expect(page.getByRole("heading", { name: "Beranda" })).toBeVisible();
});

test("origin yang ditolak gateway langsung dijelaskan", async ({ page }) => {
  await signedOut(page);
  await page.route("**/v1/auth/refresh", (r) => r.fulfill(answer(403, { code: "cross_origin_denied" })));
  await page.goto(at("/login"));
  await expect(page.locator("main").getByRole("alert")).toHaveText("Server Nyxholm belum menerima login dari alamat ini.");
});

test("token diperbarui sebelum kedaluwarsa, dan gangguan sesaat tidak mengeluarkan pengguna", async ({ page }) => {
  let calls = 0;
  let down = false;
  await page.route("**/v1/auth/refresh", (r) => {
    calls++;
    return down ? r.abort() : r.fulfill(answer(200, tokens()));
  });
  await page.clock.install();
  await page.goto(at());
  await expect(page.getByRole("heading", { name: "Beranda" })).toBeVisible();
  const first = calls;
  await page.clock.fastForward("11:30");
  expect(calls).toBe(first);
  down = true;
  await page.clock.fastForward("01:00");
  await expect.poll(() => calls).toBe(first + 1);
  await expect(page.getByRole("heading", { name: "Beranda" })).toBeVisible();
  down = false;
  await page.clock.fastForward("00:06");
  await expect.poll(() => calls).toBe(first + 2);
  await expect(page).toHaveURL(url());
});

for (const theme of ["dark", "light", "exness"])
  test(`axe, layar masuk di tema ${theme}`, async ({ page }) => {
    await signedOut(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(at("/login"));
    await page.evaluate((t) => (document.documentElement.dataset["theme"] = t), theme);
    const check = async () => {
      const r = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]).analyze();
      expect(r.violations.map((v) => `${v.id} ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
    };
    await expect(enter(page)).toBeEnabled();
    await check();
    await page.route("**/v1/auth/login", (r) => r.fulfill(answer(401, { title: "Email atau password salah." })));
    await fill(page);
    await enter(page).click();
    await expect(page.locator("main").getByRole("alert")).toBeVisible();
    await check();
  });
