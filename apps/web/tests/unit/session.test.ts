import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loginMessage } from "@/components/masuk/login-message";
import { curve } from "@/components/masuk/market-hero";
import { ApiError, NoAnswerError } from "@/lib/api/http";
import { token } from "@/lib/api/token";

const calls: string[] = [];
const sent: unknown[] = [];
const user = { id: "u1", email: "a@example.com", name: "A", role: "admin", bots: [], tradingReady: true };
let answers: Record<string, (() => Response | Promise<Response>)[]> = {};
const json = (status: number, body: unknown) => () => new Response(JSON.stringify(body), { status });
const good =
  (ttl = 900_000) =>
  () =>
    new Response(JSON.stringify({ accessToken: `t${calls.length}`, expiresAt: new Date(Date.now() + ttl).toISOString(), user }));
const race = json(409, { code: "refresh_race" });
const denied = json(401, { code: "unauthenticated" });
const count = (path: string) => calls.filter((c) => c === path).length;

/** Modul sesi baru untuk tiap test, karena keadaannya global per tab. */
async function load() {
  vi.resetModules();
  const [session, t] = await Promise.all([import("@/lib/session"), import("@/lib/api/token")]);
  return { ...session, token: t.token };
}

beforeEach(() => {
  vi.useFakeTimers();
  calls.length = 0;
  sent.length = 0;
  answers = {};
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    const path = url.replace("/v1", "");
    calls.push(path);
    sent.push(typeof init.body === "string" ? JSON.parse(init.body) : undefined);
    const list = answers[path] ?? [];
    const next = list.length > 1 ? list.shift() : list[0];
    if (!next) throw new TypeError("putus");
    return next();
  });
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  token.clear();
});

describe("sesi", () => {
  it("panggilan bersamaan berbagi satu refresh", async () => {
    answers["/auth/refresh"] = [good()];
    const s = await load();
    expect(await Promise.all([s.renew(), s.renew(), s.renew()])).toEqual([true, true, true]);
    expect(count("/auth/refresh")).toBe(1);
    expect(s.sessionState().phase).toBe("authenticated");
  });

  it("origin yang belum diterima gateway mengarah ke login, bukan ke server tidak menjawab", async () => {
    const refused = json(403, { code: "cross_origin_denied", title: "Cross-origin request denied" });
    answers["/auth/refresh"] = [refused];
    const s = await load();
    expect(await s.renew()).toBe(false);
    expect(s.sessionState().phase).toBe("anonymous");
    expect(loginMessage(new ApiError("x", 403, "cross_origin_denied"))).toBe(
      "Server Nyxholm belum menerima login dari alamat ini.",
    );
  });

  it("refresh_race dicoba lagi, dan total jedanya di bawah tenggang 10 detik milik server", async () => {
    answers["/auth/refresh"] = [race, race, good()];
    const s = await load();
    const ok = s.renew();
    await vi.advanceTimersByTimeAsync(1000);
    expect(await ok).toBe(true);

    answers["/auth/refresh"] = [race];
    const stuck = s.renew();
    const start = Date.now();
    void stuck.then(() => calls.push(`selesai ${Date.now() - start}`));
    await vi.advanceTimersByTimeAsync(20_000);
    expect(await stuck).toBe(false);
    expect(Number(calls.at(-1)!.split(" ")[1])).toBeLessThan(8000);
    expect(s.sessionState().phase).toBe("anonymous");
  });

  it("401 menghapus token dan identitas pengguna", async () => {
    answers["/auth/refresh"] = [good(), denied];
    const s = await load();
    await s.renew();
    expect(s.token.get()).toBeTruthy();
    expect(s.sessionState().user).toEqual(user);
    await s.renew();
    expect(s.token.get()).toBeUndefined();
    expect(s.sessionState()).toEqual({ phase: "anonymous", user: null, refused: false });
  });

  it("memperbarui di 80% umur token, dan tidak keluar saat server tidak menjawab", async () => {
    answers["/auth/refresh"] = [good()];
    const s = await load();
    await s.renew();
    await vi.advanceTimersByTimeAsync(719_000);
    expect(count("/auth/refresh")).toBe(1);
    answers["/auth/refresh"] = [];
    await vi.advanceTimersByTimeAsync(1500);
    expect(count("/auth/refresh")).toBe(2);
    expect(s.sessionState().phase).toBe("authenticated");
    answers["/auth/refresh"] = [good()];
    await vi.advanceTimersByTimeAsync(5000);
    expect(count("/auth/refresh")).toBe(3);
  });

  it("server tidak menjawab saat dibuka berarti belum diketahui, bukan keluar", async () => {
    const s = await load();
    expect(await s.renew()).toBe(false);
    expect(s.sessionState().phase).toBe("unreachable");
  });

  it("login mengirim email, password, dan pilihan ingat, lalu sesi berlaku", async () => {
    answers["/auth/login"] = [good()];
    const s = await load();
    await s.login("a@example.com", "password-contoh", false);
    expect(sent.at(-1)).toEqual({ email: "a@example.com", password: "password-contoh", remember: false });
    expect(s.sessionState()).toEqual({ phase: "authenticated", user, refused: false });
  });

  it("login yang ditolak tidak mencoba refresh dan tidak membuka sesi", async () => {
    answers["/auth/login"] = [json(401, { code: "invalid_credentials", title: "Email atau password salah." })];
    const s = await load();
    await expect(s.login("a@example.com", "salah", true)).rejects.toMatchObject({ code: "invalid_credentials" });
    expect(calls).toEqual(["/auth/login"]);
    expect(s.sessionState().phase).not.toBe("authenticated");
  });

  it("keluar dari semua perangkat mencabut sesi lain dulu, baru sesi ini", async () => {
    answers["/auth/refresh"] = [good()];
    const s = await load();
    await s.renew();
    /* Sesi lain gagal dicabut: jangan mengaku sudah keluar dari semuanya. */
    await expect(s.logoutEverywhere()).rejects.toMatchObject({ name: "NoAnswerError" });
    expect(s.sessionState().phase).toBe("authenticated");
    const gone = () => new Response(null, { status: 204 });
    Object.assign(answers, { "/auth/sessions": [gone], "/auth/logout": [gone] });
    await s.logoutEverywhere();
    expect(calls.slice(-2)).toEqual(["/auth/sessions", "/auth/logout"]);
    expect(s.sessionState()).toMatchObject({ phase: "anonymous", user: null });
  });

  it("logout yang gagal tidak mengaku berhasil", async () => {
    answers["/auth/refresh"] = [good()];
    answers["/auth/logout"] = [];
    const s = await load();
    await s.renew();
    await expect(s.logout()).rejects.toMatchObject({ name: "NoAnswerError" });
    expect(s.sessionState().phase).toBe("authenticated");
    answers["/auth/logout"] = [() => new Response(null, { status: 204 })];
    await s.logout();
    expect(s.sessionState().phase).toBe("anonymous");
    expect(s.token.get()).toBeUndefined();
  });
});

it("pesan login", () => {
  expect(loginMessage(new ApiError("x", 429, "temporarily_locked", [], 61))).toContain("2 menit");
  expect(loginMessage(new ApiError("x", 429, "temporarily_locked", [], 30))).toContain("30 detik");
  expect(loginMessage(new ApiError("x", 429, "temporarily_locked"))).toContain("nanti");
  expect(loginMessage(new ApiError("Email atau password salah.", 401, "invalid_credentials"))).toBe("Email atau password salah.");
  expect(loginMessage(new NoAnswerError("x", 0))).toContain("tidak menjawab");
});

it("garis harga memenuhi kotaknya, juga saat harga datar atau kosong", () => {
  expect(curve([1, 3, 2])).toBe("M0.00 100.00L50.00 0.00L100.00 50.00");
  expect(curve([5, 5])).toBe("M0.00 100.00L100.00 100.00");
  expect(curve([5])).toBe("");
});
