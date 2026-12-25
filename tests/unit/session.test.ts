import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loginMessage } from "@/components/masuk/login-message";
import { curve } from "@/components/masuk/market-hero";
import { AccessExpiredError, ApiError, NoAnswerError } from "@/lib/api/http";
import { token } from "@/lib/api/token";

const calls: string[] = [];
let answers: Record<string, (() => Response | Promise<Response>)[]> = {};
const json = (status: number, body: unknown) => () => new Response(JSON.stringify(body), { status });
const good =
  (ttl = 900_000) =>
  () =>
    new Response(JSON.stringify({ accessToken: `t${calls.length}`, expiresAt: new Date(Date.now() + ttl).toISOString() }));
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
  answers = { "/auth/status": [json(200, { hasPasskey: true })] };
  vi.stubGlobal("fetch", async (url: string) => {
    const path = url.replace("/v1", "");
    calls.push(path);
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

  it("401 juga di status berarti host belum masuk aplikasi Access", async () => {
    answers["/auth/refresh"] = [denied];
    answers["/auth/status"] = [denied];
    const s = await load();
    expect(await s.renew()).toBe(false);
    expect(s.sessionState().phase).toBe("no-access");
  });

  it("401 menghapus token dan membaca status passkey", async () => {
    answers["/auth/refresh"] = [good(), denied];
    answers["/auth/status"] = [json(200, { hasPasskey: false })];
    const s = await load();
    await s.renew();
    expect(s.token.get()).toBeTruthy();
    await s.renew();
    expect(s.token.get()).toBeUndefined();
    expect(s.sessionState()).toEqual({ phase: "anonymous", hasPasskey: false, refused: false });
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
  expect(loginMessage(new ApiError("x", 409, "no_passkey"))).toContain("Daftarkan");
  expect(loginMessage(new NoAnswerError("x", 0))).toContain("tidak menjawab");
  expect(loginMessage(new AccessExpiredError("Sesi habis", 302))).toBe("Sesi habis");
  expect(loginMessage(new DOMException("x", "NotAllowedError"))).toContain("dibatalkan");
  expect(loginMessage(new DOMException("x", "SecurityError"))).toContain("perangkat lain");
});

it("garis harga memenuhi kotaknya, juga saat harga datar atau kosong", () => {
  expect(curve([1, 3, 2])).toBe("M0.00 100.00L50.00 0.00L100.00 50.00");
  expect(curve([5, 5])).toBe("M0.00 100.00L100.00 100.00");
  expect(curve([5])).toBe("");
});
