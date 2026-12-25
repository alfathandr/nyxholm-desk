import { mkdir, writeFile } from "node:fs/promises";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { addPasskeyDevice, storageDump } from "./passkey";
import { at, url } from "./base";

/* Mock dipakai bersama semua test, jadi keadaan "belum masuk" dipasang per halaman lewat route. */
const answer = (status: number, body: unknown) => ({ status, contentType: "application/json", body: JSON.stringify(body) });
const tokens = () => ({ accessToken: "token-rahasia-uji", expiresAt: new Date(Date.now() + 900_000).toISOString() });
const signedOut = async (page: Page, hasPasskey = true) => {
  await page.route("**/v1/auth/refresh", (r) =>
    r.fulfill(answer(401, { title: "Authentication required", code: "unauthenticated" })),
  );
  await page.route("**/v1/auth/status", (r) => r.fulfill(answer(200, { hasPasskey, authenticated: false })));
};
const passkey = (page: Page) => page.getByRole("button", { name: "Masuk dengan passkey" });

const SIZES = [
  ["Masuk", 390, 844],
  ["TMasuk", 834, 1194],
  ["TLMasuk", 1194, 834],
  ["DMasuk", 1440, 900],
] as const;

for (const [name, width, height] of SIZES)
  test(`layar masuk sama dengan desain ${name}`, async ({ page, browser }) => {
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
    await expect(passkey(page)).toBeEnabled();
    await expect(page.getByText("4.482,15")).toBeVisible();

    /* Yang memang berbeda: instrumen lain tidak ada di chart publik, dan halaman tamu belum dibuat (Fase 6). */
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
          if (["BTCUSD", "ETHUSD", "EURUSD"].includes(own(e)))
            e.closest<HTMLElement>(".caption")!.parentElement!.style.visibility = "hidden";
          if (own(e) === "Lihat sebagai tamu") (e.closest("a,button") as HTMLElement).style.visibility = "hidden";
          if (/tamu belum tersedia|tanpa akun/.test(own(e))) e.style.visibility = "hidden";
        }
        await document.fonts.ready;
      });
    await Promise.all([tame(page), tame(design)]);
    const [a, b] = [await design.screenshot(), await page.screenshot()];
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

test("masuk dengan passkey, dan token tidak tersimpan di browser", async ({ page, context }) => {
  await addPasskeyDevice(context, page, true);
  await signedOut(page);
  let sent: Record<string, unknown> = {};
  await page.route("**/v1/auth/passkey/login/finish", (r) => {
    sent = r.request().postDataJSON() as Record<string, unknown>;
    return r.fulfill(answer(200, tokens()));
  });
  await page.goto(at());
  await expect(page).toHaveURL(url("/login"));
  await passkey(page).click();
  await expect(page).toHaveURL(url());
  await expect(page.getByRole("heading", { name: "Beranda" })).toBeVisible();
  expect(sent["rememberDevice"]).toBe(true);
  expect(sent["credential"]).toMatchObject({ type: "public-key" });
  expect(await storageDump(page)).not.toContain("token-rahasia-uji");
});

test("pesan kesalahan login", async ({ page, context }) => {
  await signedOut(page);
  await page.goto(at("/login"));
  const say = async (status: number, body: unknown, text: string | RegExp, headers = {}) => {
    await page.route("**/v1/auth/passkey/login/begin", (r) => r.fulfill({ ...answer(status, body), headers }));
    await passkey(page).click();
    await expect(page.locator("main").getByRole("alert")).toHaveText(text);
    await expect(passkey(page)).toBeEnabled();
  };
  await say(429, { code: "temporarily_locked", title: "Too many" }, "Terlalu banyak percobaan. Coba lagi dalam 30 detik.", {
    "Retry-After": "30",
  });
  await say(502, {}, "Server Nyxholm tidak menjawab. Coba lagi.");
  await page.unroute("**/v1/auth/passkey/login/begin");
  /* Perangkat tanpa passkey yang cocok: browser membatalkan setelah batas waktu dari server. */
  await addPasskeyDevice(context, page, false);
  await page.route("**/v1/auth/passkey/login/begin", (r) =>
    r.fulfill(answer(200, { publicKey: { challenge: "AAAA", rpId: "localhost", timeout: 1000 } })),
  );
  await passkey(page).click();
  await expect(page.locator("main").getByRole("alert")).toHaveText("Login dibatalkan atau waktunya habis.");
});

test("belum punya passkey diarahkan ke Nyxholm", async ({ page }) => {
  await signedOut(page, false);
  await page.goto(at("/login"));
  await expect(page.getByRole("link", { name: "Buka Nyxholm" })).toHaveAttribute("href", "https://app.alfathandr.tech/onboarding");
  await expect(passkey(page)).toHaveCount(0);
});

test("server tidak menjawab, lalu pulih", async ({ page }) => {
  await page.route("**/v1/auth/refresh", (r) => r.abort());
  await page.goto(at());
  await expect(page.locator("main").getByRole("alert")).toHaveText("Server Nyxholm tidak menjawab.");
  await page.unroute("**/v1/auth/refresh");
  await page.getByRole("button", { name: "Coba lagi" }).click();
  await expect(page.getByRole("heading", { name: "Beranda" })).toBeVisible();
});

test("sesi Cloudflare Access habis menawarkan muat ulang", async ({ page }) => {
  await page.route("**/v1/auth/refresh", (r) =>
    r.fulfill({ status: 302, headers: { location: "https://contoh.cloudflareaccess.com/login" } }),
  );
  await page.goto(at());
  await expect(page.locator("main").getByRole("alert")).toContainText("Sesi Cloudflare Access habis");
  await expect(page.getByRole("button", { name: "Muat ulang" })).toBeVisible();
});

test("host yang belum masuk aplikasi Access dijelaskan", async ({ page }) => {
  const denied = answer(401, { title: "Authentication required", code: "unauthenticated" });
  for (const path of ["refresh", "status"]) await page.route(`**/v1/auth/${path}`, (r) => r.fulfill(denied));
  await page.goto(at("/login"));
  await expect(page.locator("main").getByRole("alert")).toContainText("belum diverifikasi Cloudflare Access");
  await expect(passkey(page)).toHaveCount(0);
});

test("origin yang ditolak gateway langsung dijelaskan", async ({ page }) => {
  await signedOut(page);
  await page.route("**/v1/auth/refresh", (r) => r.fulfill(answer(403, { code: "cross_origin_denied" })));
  await page.goto(at("/login"));
  await expect(page.locator("main").getByRole("alert")).toHaveText("Server Nyxholm belum menerima login dari alamat ini.");
});

test("passkey milik alamat lain diteruskan ke persetujuan di Nyxholm", async ({ page }) => {
  await signedOut(page);
  await page.route("**/v1/auth/passkey/login/begin", (r) =>
    r.fulfill(answer(200, { publicKey: { challenge: "AAAA", rpId: "nyxholm.invalid", timeout: 1000 } })),
  );
  let status: object = { status: "pending" };
  await page.route("**/v1/auth/device/poll", (r) => r.fulfill(answer(200, status)));
  await page.goto(at("/login"));
  await passkey(page).click();
  const link = page.getByRole("link", { name: "Setujui di perangkat ini" });
  await expect(link).toHaveAttribute("href", /^https:\/\/app\.alfathandr\.tech\/login\/approve\?t=.+/);
  await expect(link).toHaveAttribute("target", "_blank");
  status = { status: "approved", ...tokens() };
  await expect(page.getByRole("heading", { name: "Beranda" })).toBeVisible();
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
    await expect(passkey(page)).toBeEnabled();
    await check();
    await page.route("**/v1/auth/device/poll", (r) => r.fulfill(answer(200, { status: "pending" })));
    await page.getByRole("button", { name: "Masuk dari perangkat lain" }).click();
    await expect(page.getByText("7KQM-X4RT")).toBeVisible();
    await check();
  });
