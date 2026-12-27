import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { ApiError, NoAnswerError } from "@/lib/api/http";
import { fixed, sameDecimal, shift } from "@/lib/decimal";
import { accepted, resetActs, submit } from "@/lib/desk/act";
import { explain, explainText } from "@/lib/desk/reasons";

describe("desimal", () => {
  test("menggeser harga tanpa sisa biner", () => {
    expect(shift("4482.24", "-8.00", 2)).toBe("4474.24");
    expect(shift("0.1", "0.2", 2)).toBe("0.30");
    expect(shift("1.08421", "-0.00048", 5)).toBe("1.08373");
    expect(shift("68420.5", "320.00", 2)).toBe("68740.50");
    expect(shift("4482.245", "0", 2)).toBe("4482.25");
    expect(shift("5", "-8", 0)).toBe("-3");
  });
  test("menolak nilai yang bukan angka", () => expect(() => shift("-", "1", 2)).toThrow());
  test("membandingkan nilai, bukan tulisannya", () => {
    expect(sameDecimal("4471.2", "4471.20", 2)).toBe(true);
    expect(sameDecimal("4471.2", "4471.21", 2)).toBe(false);
    expect(sameDecimal("4471.2", null, 2)).toBe(false);
    expect(fixed(0.00048, 5)).toBe("0.00048");
  });
});

describe("alasan penolakan", () => {
  test("semua pelanggaran risk guard disebut dalam bahasa Indonesia", () => {
    expect(explainText("ENTRY_STOP_RISK_EXCEEDS_BUDGET:$15.50>$10.00; SPREAD_TOO_WIDE:0.42>0.35")).toBe(
      "Risiko ke Stop Loss $15,50 melebihi sisa batas harian $10,00. Spread 0,42 melebihi batas 0,35.",
    );
    expect(explainText("INVALID_PENDING_PRICE:buy_limit_68500_must_be_below_ask_68420.5")).toBe(
      "Harga Buy Limit harus di bawah ask 68.420,5.",
    );
    expect(explainText("INSUFFICIENT_FREE_MARGIN:required=120.50>free=80.25")).toBe(
      "Margin tidak cukup. Butuh $120,50, tersedia $80,25.",
    );
    expect(explainText("MAX_OPEN_POSITIONS_REACHED:3>=3")).toBe("Sudah ada 3 posisi terbuka, batasnya 3.");
  });
  test("kode yang tidak dikenal tampil apa adanya", () => {
    expect(explainText("KODE_BARU_ENGINE:abc")).toBe("KODE_BARU_ENGINE:abc");
    expect(explainText("Posisi manual dilindungi.")).toBe("Posisi manual dilindungi.");
    expect(explainText("SPREAD_TOO_WIDE:unknown")).toBe("SPREAD_TOO_WIDE:unknown");
  });
  test("batas permintaan dan kode gateway", () => {
    expect(explain(new ApiError("Coba lagi dalam 42 detik.", 429, "password_code_limited", [], 42))).toBe(
      "Coba lagi dalam 42 detik.",
    );
    expect(explain(new ApiError("Exness API rate limit exceeded", 429, "broker_rate_limited", [], 7))).toContain("7 detik");
    expect(explain(new ApiError("Cannot switch instrument to BTCUSD", 409, "instrument_switch_blocked"))).toContain(
      "Tutup semua posisi",
    );
  });
});

describe("pengiriman aksi", () => {
  beforeEach(() => void vi.useFakeTimers());
  afterEach(() => {
    resetActs();
    vi.useRealTimers();
  });
  const never = async () => false;
  const done = async <T>(p: Promise<T>) => {
    await vi.advanceTimersByTimeAsync(1000);
    return p;
  };

  test("klik kedua tidak dikirim, juga bila jawaban pertama sudah datang", async () => {
    const send = vi.fn(async (_key: string) => "ok");
    const first = submit("order", "a", send, never);
    expect(await submit("order", "a", send, never)).toEqual({ state: "busy" });
    await vi.advanceTimersByTimeAsync(300);
    expect(await submit("order", "a", send, never)).toEqual({ state: "busy" });
    expect(await done(first)).toEqual({ state: "ok", value: "ok" });
    expect(send).toHaveBeenCalledTimes(1);
  });

  test("jawaban hilang: niat yang sama memakai kunci yang sama, niat lain tidak", async () => {
    const keys: string[] = [];
    const lost = async (key: string) => {
      keys.push(key);
      throw new NoAnswerError("Tidak ada jawaban", 0);
    };
    const ok = async (key: string) => void keys.push(key);
    expect(await done(submit("order", "beli", lost, never))).toMatchObject({ state: "unsure" });
    expect(await done(submit("order", "beli", ok, never))).toMatchObject({ state: "ok" });
    await done(submit("order", "beli", ok, never));
    expect(keys[1]).toBe(keys[0]);
    expect(keys[2]).not.toBe(keys[0]);
    await done(submit("order", "beli", lost, never));
    await done(submit("order", "jual", ok, never));
    expect(keys[4]).not.toBe(keys[3]);
  });

  test("jawaban hilang tetapi hasilnya sudah terlihat: tekan berikutnya adalah niat baru", async () => {
    const keys: string[] = [];
    const lost = async (key: string) => {
      keys.push(key);
      throw new ApiError("Internal error", 500);
    };
    await done(submit("order", "beli", lost, async () => true));
    await done(submit("order", "beli", lost, never));
    expect(keys[1]).not.toBe(keys[0]);
  });

  test("penolakan pasti tidak dianggap jawaban hilang", async () => {
    const no = async () => {
      throw new NoAnswerError("Exness menolak", 502, "broker_auth_error");
    };
    expect(await done(submit("order", "beli", no, never))).toMatchObject({ state: "failed" });
  });

  test("503 tak terduga menjaga Idempotency-Key, sedangkan 503 pra-eksekusi pasti adalah kegagalan", async () => {
    const { problem } = await import("@/lib/api/errors");
    const keys: string[] = [];
    const transient503 = async (key: string) => {
      keys.push(key);
      throw problem(503, { error: "service_unavailable" });
    };
    const ok = async (key: string) => void keys.push(key);
    expect(await done(submit("order", "beli-503", transient503, never))).toMatchObject({ state: "unsure" });
    expect(await done(submit("order", "beli-503", ok, never))).toMatchObject({ state: "ok" });
    expect(keys[1]).toBe(keys[0]);

    const definite503 = async () => {
      throw problem(503, { code: "trading_not_configured", title: "Not configured" });
    };
    expect(await done(submit("order", "beli-503-def", definite503, never))).toMatchObject({ state: "failed" });
  });

  test("202 berisi penolakan broker adalah kegagalan", async () => {
    const ack = { operationId: "1", mode: "real", status: "rejected", reasonCode: "REQUOTE" } as const;
    const e = await accepted(Promise.resolve(ack)).catch((x: unknown) => x);
    expect(explain(e)).toContain("Harga berubah sebelum order terisi");
  });
});
