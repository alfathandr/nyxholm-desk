import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { botsApi } from "@/lib/api/bots";
import { streamChat } from "@/lib/api/chat";
import { ApiError, NoAnswerError } from "@/lib/api/http";
import { autopilotApi, tradingApi } from "@/lib/api/trading";
import { openSocket, SILENCE_MS, type SocketState } from "@/lib/api/ws";
import type { TradingWsMessage } from "@/lib/api/types/market";
import { startMock, type MockServer } from "../mock/server";

const nativeFetch = globalThis.fetch;
let mock: MockServer;
beforeAll(async () => {
  mock = await startMock();
});
afterAll(() => mock.close());
beforeEach(() => {
  mock.reset();
  vi.stubGlobal("fetch", (u: string, o: RequestInit) => nativeFetch(mock.url + u, o));
  vi.stubGlobal("location", { protocol: "http:", host: new URL(mock.url).host });
});
afterEach(() => vi.unstubAllGlobals());

const order = { instrument: "XAUUSD", side: "buy", volume: "0.01", stopLoss: "4470.00" } as const;
const wrote = (path: string) => mock.calls().filter((c) => c.path === path && c.method !== "GET");

describe("order", () => {
  it("kunci yang sama menghasilkan satu posisi walau dikirim dua kali", async () => {
    const [a, b] = await Promise.all([tradingApi.openPosition(order, "niat-1"), tradingApi.openPosition(order, "niat-1")]);
    expect(a.positionId).toBe(b.positionId);
    expect((await tradingApi.positions()).items).toHaveLength(3);
  });
  it("penolakan risk guard sampai ke pengguna apa adanya", async () => {
    mock.scenario("ditolak");
    const e = await tradingApi.openPosition(order, "niat-2").catch((x: unknown) => x);
    expect(e).toBeInstanceOf(ApiError);
    expect(e).toMatchObject({ status: 422, message: "ENTRY_STOP_RISK_EXCEEDS_BUDGET:$15.50>$10.00; SPREAD_TOO_WIDE:0.42>0.35" });
    expect((await tradingApi.positions()).items).toHaveLength(2);
  });
  it("jawaban yang hilang tidak dikirim ulang, dan posisinya terlihat setelah dimuat ulang", async () => {
    mock.scenario("hilang");
    await expect(tradingApi.openPosition(order, "niat-3")).rejects.toBeInstanceOf(NoAnswerError);
    expect(wrote("/trading/positions")).toHaveLength(1);
    mock.scenario("normal");
    expect((await tradingApi.positions()).items).toHaveLength(3);
  });
  it("kill switch menutup semua posisi dan pending order", async () => {
    await expect(tradingApi.killSwitch("uji", "k")).resolves.toMatchObject({ closedPositions: 2, cancelledOrders: 1 });
    expect((await tradingApi.positions()).items).toEqual([]);
    expect((await tradingApi.orders()).items).toEqual([]);
  });
});

describe("bot", () => {
  it("mode live ditolak tanpa konfirmasi", async () => {
    await expect(botsApi.start("mm_hunter", "live", false, "a")).rejects.toMatchObject({ status: 409 });
    await expect(botsApi.start("mm_hunter", "live", true, "b")).resolves.toMatchObject({ executionMode: "live" });
  });
  it("confirmLive tidak ikut terkirim bila tidak dikonfirmasi", async () => {
    await botsApi.setInstrument("mm_hunter", "BTCUSD", true, false, "c");
    expect(wrote("/trading/python-bots/mm_hunter/instruments/BTCUSD")[0]!.body).toEqual({ enabled: true, updatedBy: "user" });
  });
  it("melihat instrumen lain tidak mengubah instrumen aktif", async () => {
    const r = await botsApi.watchChart({ instrument: "BTCUSD", timeframe: "M5" });
    expect(r.active).toBe(false);
    expect((await tradingApi.status()).instrument).toBe("XAUUSD");
  });
  it("autopilot bisa dihentikan dan dijalankan", async () => {
    await expect(autopilotApi.stop("d")).resolves.toMatchObject({ phase: "off" });
    await expect(autopilotApi.start("e")).resolves.toMatchObject({ phase: "active" });
  });
});

describe("harga", () => {
  it("menandai kuotasi basi", async () => {
    expect((await tradingApi.status()).quote?.isStale).toBe(false);
    mock.scenario("basi");
    expect((await tradingApi.status()).quote?.isStale).toBe(true);
  });
});

describe("chat", () => {
  it("menyusun jawaban dari potongan", async () => {
    let text = "";
    await streamChat("halo", [], (t) => (text += t));
    expect(text).toBe("Jawaban contoh dari mock untuk: halo");
  });
  it("potongan yang terbelah di tengah karakter tetap utuh, dan putus di tengah dilaporkan", async () => {
    const bytes = new TextEncoder().encode('data: {"delta":"naik ↑"}\r\n\r\n');
    const body = (parts: Uint8Array[]) =>
      new ReadableStream<Uint8Array>({
        start(c) {
          parts.forEach((p) => c.enqueue(p));
          c.close();
        },
      });
    vi.stubGlobal("fetch", async () => new Response(body([bytes.slice(0, 22), bytes.slice(22)])));
    let text = "";
    await expect(streamChat("x", [], (t) => (text += t))).rejects.toBeInstanceOf(NoAnswerError);
    expect(text).toBe("naik ↑");
  });
  it("sesi habis tidak dianggap jawaban", async () => {
    mock.scenario("sesi-habis");
    await expect(streamChat("x", [], () => undefined)).rejects.toMatchObject({ status: 401 });
  });
});

describe("WebSocket", () => {
  function listen() {
    const states: SocketState[] = [];
    const messages: TradingWsMessage[] = [];
    const close = openSocket({ onMessage: (m) => messages.push(m), onState: (x) => states.push(x) });
    return { states, messages, close };
  }
  it("menerima status lalu tick, dan tersambung lagi setelah putus dengan tiket baru", async () => {
    const s = listen();
    try {
      await vi.waitFor(() => expect(s.messages.some((m) => m.type === "tick")).toBe(true), 3000);
      expect(s.messages[0]!.type).toBe("status");
      mock.scenario("putus");
      await vi.waitFor(() => expect(s.states.at(-1)).toBe("retrying"), 3000);
      mock.scenario("normal");
      await vi.waitFor(() => expect(s.states.at(-1)).toBe("open"), 8000);
      expect(wrote("/trading/ws-ticket").length).toBeGreaterThan(1);
    } finally {
      s.close();
    }
  }, 15_000);
  it("berhenti mencoba bila sesi ditolak", async () => {
    mock.scenario("sesi-habis");
    const s = listen();
    await vi.waitFor(() => expect(s.states.at(-1)).toBe("stopped"));
    s.close();
  });
});

describe("WebSocket yang mati diam-diam", () => {
  it("disambung ulang bila denyut berhenti, tanpa menunggu browser menutupnya", async () => {
    const sockets: Fake[] = [];
    class Fake {
      onopen: (() => void) | null = null;
      onclose: (() => void) | null = null;
      onmessage: ((e: { data: string }) => void) | null = null;
      closed = false;
      constructor() {
        sockets.push(this);
      }
      close() {
        this.closed = true; /* sengaja tidak memanggil onclose */
      }
      say(m: object) {
        this.onmessage?.({ data: JSON.stringify(m) });
      }
    }
    vi.useFakeTimers();
    vi.stubGlobal("WebSocket", Fake);
    vi.stubGlobal("fetch", async () => new Response(JSON.stringify({ ticket: "t", expiresInSeconds: 30 })));
    const states: SocketState[] = [];
    const messages: TradingWsMessage[] = [];
    const close = openSocket({ onMessage: (m) => messages.push(m), onState: (x) => states.push(x) });
    try {
      await vi.advanceTimersByTimeAsync(0);
      sockets[0]!.say({ type: "status" });
      await vi.advanceTimersByTimeAsync(SILENCE_MS * 3); /* engine lama tanpa denyut tidak diputus */
      expect(sockets).toHaveLength(1);
      sockets[0]!.say({ type: "ping" });
      await vi.advanceTimersByTimeAsync(SILENCE_MS - 100);
      sockets[0]!.say({ type: "ping" });
      await vi.advanceTimersByTimeAsync(SILENCE_MS - 100);
      expect(sockets).toHaveLength(1);
      await vi.advanceTimersByTimeAsync(2000);
      expect(sockets[0]!.closed).toBe(true);
      expect(sockets).toHaveLength(2);
      expect(states).toContain("retrying");
      expect(messages.map((m) => m.type)).toEqual(["status"]);
    } finally {
      close();
      vi.useRealTimers();
    }
  });
});
