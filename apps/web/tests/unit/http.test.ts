import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AccessExpiredError, ApiError, NoAnswerError, onUnauthorized, problem, request } from "@/lib/api/http";
import { token } from "@/lib/api/token";

const reply = (status: number, body?: unknown) => new Response(body === undefined ? null : JSON.stringify(body), { status });
const fetchMock = vi.fn<(url: string, init: RequestInit) => Promise<Response>>();
const headers = (call: number) => fetchMock.mock.calls[call]![1].headers as Record<string, string>;

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  onUnauthorized(null);
  token.clear();
  vi.unstubAllGlobals();
});

describe("problem", () => {
  it.each([
    [{ errors: ["a", "b"], detail: "c", title: "d" }, "a"],
    [{ detail: "alasan engine", title: "judul" }, "alasan engine"],
    [{ title: "alasan yang dipindah gateway", error: "x" }, "alasan yang dipindah gateway"],
    [{ error: "terakhir" }, "terakhir"],
    [{ detail: [{ loc: ["body", "volume"], msg: "wajib" }] }, "body.volume: wajib"],
    [null, "Permintaan gagal (HTTP 422)"],
  ])("membaca %j", (body, message) => expect(problem(422, body).message).toBe(message));

  it("menandai 502 dan 504 sebagai hasil yang tidak diketahui", () => {
    expect(problem(504, null)).toBeInstanceOf(NoAnswerError);
    expect(problem(503, { code: "database_unavailable" })).toBeInstanceOf(NoAnswerError);
    expect(problem(503, null)).not.toBeInstanceOf(NoAnswerError);
    expect(problem(422, null)).not.toBeInstanceOf(NoAnswerError);
  });
});

describe("request", () => {
  it("memakai path relatif, token dari memori, dan membuang query kosong", async () => {
    token.set("abc", Date.now() + 1000);
    fetchMock.mockResolvedValue(reply(200, { ok: 1 }));
    await expect(request("/trading/history", { query: { limit: 5, cursor: undefined } })).resolves.toEqual({ ok: 1 });
    expect(fetchMock.mock.calls[0]![0]).toBe("/v1/trading/history?limit=5");
    expect(headers(0)["Authorization"]).toBe("Bearer abc");
    expect(headers(0)["Idempotency-Key"]).toBeUndefined();
  });

  it("tidak mengirim token yang sudah lewat masa berlakunya", async () => {
    token.set("abc", Date.now() - 1);
    fetchMock.mockResolvedValue(reply(204));
    await expect(request("/x")).resolves.toBeUndefined();
    expect(headers(0)["Authorization"]).toBeUndefined();
  });

  it("setelah 401 mengulang sekali dengan Idempotency-Key yang sama", async () => {
    fetchMock.mockResolvedValueOnce(reply(401)).mockResolvedValueOnce(reply(200, {}));
    onUnauthorized(async () => true);
    await request("/trading/positions", { method: "POST", body: {} });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(headers(0)["Idempotency-Key"]).toBeTruthy();
    expect(headers(1)["Idempotency-Key"]).toBe(headers(0)["Idempotency-Key"]);
  });

  it("tidak mengulang bila sesi tidak bisa dipulihkan", async () => {
    fetchMock.mockResolvedValue(reply(401, { title: "Sesi berakhir" }));
    onUnauthorized(async () => false);
    await expect(request("/x")).rejects.toMatchObject({ status: 401, message: "Sesi berakhir" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it.each([[() => Promise.reject(new TypeError("putus"))], [async () => reply(504)]])(
    "tidak pernah mengirim ulang aksi yang hasilnya tidak pasti",
    async (answer) => {
      fetchMock.mockImplementation(answer);
      await expect(request("/trading/positions", { method: "POST", body: {} })).rejects.toBeInstanceOf(NoAnswerError);
      expect(fetchMock).toHaveBeenCalledTimes(1);
    },
  );

  it("mengenali pengalihan Cloudflare Access", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 302, headers: { location: "https://login.example" } }));
    await expect(request("/x")).rejects.toBeInstanceOf(AccessExpiredError);
    expect(fetchMock.mock.calls[0]![1].redirect).toBe("manual");
  });

  it("meneruskan pembatalan apa adanya", async () => {
    const abort = new AbortController();
    abort.abort();
    fetchMock.mockRejectedValue(new DOMException("batal", "AbortError"));
    const e = await request("/x", { signal: abort.signal }).catch((x: unknown) => x);
    expect(e).not.toBeInstanceOf(ApiError);
  });
});
