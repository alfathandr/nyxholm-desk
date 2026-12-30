import { describe, expect, test } from "vitest";
import type { Candle, ChartLevel, ChartPattern } from "@/components/ui/types";
import { alertOf, hintAlert, hintOn, parseAlerts, patternId, type Watch } from "@/lib/desk/alerts";
import type { Signal } from "@/lib/desk/signal";
import { HOLD_BARS, outcomeOf, setupOf, type Setup } from "@/lib/desk/setup";

const bar = (i: number, o: number, h: number, l: number, c: number): Candle => ({ t: i * 300, o, h, l, c });
/** Tiga puluh candle datar setinggi 2, lalu Hammer Buy di 30 dan konfirmasinya di 31. ATR-nya sekitar 2. */
const flat = Array.from({ length: 30 }, (_, i) => bar(i, 100, 101, 99, 100));
const buy = [...flat, bar(30, 100, 100.4, 97, 100.3), bar(31, 100.3, 102, 100.2, 102), bar(32, 102, 102.2, 101.9, 102)];
const flip = (c: Candle[]) => c.map((b) => ({ ...b, o: 200 - b.o, h: 200 - b.l, l: 200 - b.h, c: 200 - b.c }));
const hammer = (side: "buy" | "sell", state: ChartPattern["state"] = "ok"): ChartPattern => ({
  at: 30,
  side,
  state: state!,
  label: "Hammer",
  text: side === "buy" ? "Hammer Buy" : "Star Sell",
});
const level = (label: string, price: number, kind: ChartLevel["kind"] = "liquidity", swept = false): ChartLevel => ({
  label,
  price,
  kind,
  swept,
});
const of = (levels: ChartLevel[], spread = 0, c = buy, side: "buy" | "sell" = "buy") => setupOf(c, hammer(side), levels, spread)!;

describe("letak SL dan TP", () => {
  test("hanya untuk pola yang terkonfirmasi", () => {
    expect(setupOf(buy, hammer("buy", "wait"), [], 0)).toBeNull();
    expect(setupOf(buy, hammer("buy", "fail"), [], 0)).toBeNull();
  });
  test("SL di luar ujung pola, entry di harga tutup konfirmasi, BE sejauh SL", () => {
    const s = of([]);
    expect(s.entry).toBe(102);
    expect(s.sl).toBeLessThan(97 - 0.5);
    expect(s.sl).toBeGreaterThan(97 - 1.2);
    expect(s.be - s.entry).toBeCloseTo(s.entry - s.sl);
    expect(s.behind).toBeNull();
  });
  test("likuiditas yang menempel di balik ujung pola ikut dilewati SL, yang sudah disapu atau yang lemah tidak", () => {
    const s = of([level("EQL", 96.5)]);
    expect(s.behind).toBe("EQL");
    expect(s.sl).toBeLessThan(of([]).sl);
    expect(of([level("EQL", 96.5, "liquidity", true)]).behind).toBeNull();
    expect(of([level("S1", 96.5, "pivot")]).behind).toBeNull();
  });
  test("TP sedikit di depan level kuat pertama yang jaraknya layak", () => {
    const s = of([level("EQH", 105), level("PDH", 113), level("R3", 116, "pivot")]);
    expect(s.target).toBe("PDH");
    expect(s.tp).toBeLessThan(113);
    expect(s.tp).toBeGreaterThan(112.5);
    expect(s.block).toBe("EQH");
  });
  test("tanpa level yang layak, TP dua kali jarak SL dan itu dinyatakan", () => {
    for (const levels of [[], [level("PDH", 180)]]) {
      const s = of(levels);
      expect(s.target).toBeNull();
      expect(s.tp - s.entry).toBeCloseTo(2 * (s.entry - s.sl));
    }
  });
  test("SL tidak pernah lebih rapat dari tiga kali spread", () => {
    const s = of([], 4);
    expect(s.entry).toBe(106);
    expect(s.entry - s.sl).toBeGreaterThanOrEqual(12);
  });
  test("Sell adalah cermin Buy, ditambah spread di SL", () => {
    const [b, s] = [of([level("PDH", 113)]), of([level("PDL", 87)], 0, flip(buy), "sell")];
    for (const k of ["entry", "sl", "be", "tp"] as const) expect(s[k]).toBeCloseTo(200 - b[k]);
    expect(of([], 0.5, flip(buy), "sell").sl).toBeCloseTo(of([], 0, flip(buy), "sell").sl + 0.5);
  });
});

const setup: Setup = {
  side: "buy",
  name: "Hammer Buy",
  entry: 100,
  sl: 98,
  be: 102,
  tp: 104,
  behind: null,
  target: null,
  block: null,
  from: 0,
  at: 300,
  spread: 0,
};
describe("hasil setup", () => {
  const run = (...after: [h: number, l: number][]) =>
    outcomeOf(setup, [bar(1, 100, 150, 50, 100), ...after.map(([h, l], i) => bar(i + 2, 100, h, l, 100))]);
  test("candle konfirmasi sendiri tidak dihitung", () => expect(run()).toEqual({ state: "open", end: null }));
  test("TP, SL, dan keluar di BE", () => {
    expect(run([101, 99], [104, 100.5])).toEqual({ state: "tp", end: 900 });
    expect(run([101, 98])).toEqual({ state: "sl", end: 600 });
    expect(run([102, 100.5]).state).toBe("be");
    expect(run([102, 99], [101, 100]).state).toBe("even");
  });
  test("satu candle yang menyentuh keduanya dihitung SL", () => expect(run([105, 97]).state).toBe("sl"));
  test("lewat waktu", () =>
    expect(run(...Array.from({ length: HOLD_BARS }, () => [101, 99] as [number, number])).state).toBe("expired"));
  test("Sell keluar di Ask", () => {
    const sell: Setup = { ...setup, side: "sell", sl: 102, be: 98, tp: 96, spread: 0.5 };
    expect(outcomeOf(sell, [bar(2, 100, 101.6, 99, 100)]).state).toBe("sl");
    expect(outcomeOf(sell, [bar(2, 100, 101, 95.7, 100)]).state).toBe("be");
  });
});

describe("notifikasi", () => {
  const w: Watch = { sym: "BTCUSD", tf: "M5", time: 0, name: "Hammer Buy", phase: "wait" };
  test("suara menurut kejadiannya", () => {
    const tone = (to: Parameters<typeof alertOf>[1], from: Watch["phase"] = "open") =>
      alertOf({ ...w, phase: from }, to, setup, 2)?.tone;
    expect(tone("open", "wait")).toBe("open");
    expect([tone("fail", "wait"), tone("sl")]).toEqual(["loss", "loss"]);
    expect([tone("be"), tone("tp"), tone("even", "be")]).toEqual(["profit", "profit", "profit"]);
    expect(tone("open")).toBeUndefined();
  });
  test("setiap akhir setup mengajak menutup posisi", () => {
    for (const to of ["tp", "sl", "even", "expired"] as const)
      expect(alertOf({ ...w, phase: "open" }, to, setup, 2)!.text).toContain("Tutup posisi bila masih terbuka.");
    expect(alertOf({ ...w, phase: "open" }, "expired", setup, 2)).toMatchObject({
      tone: "loss",
      title: "BTCUSD M5: tidak berlaku lagi",
    });
  });
  test("setup batal tidak disebut kena SL", () => {
    expect(alertOf(w, "fail", null, 2)!.title).toBe("BTCUSD M5: setup batal");
  });
  test("penyimpanan rusak, lama, atau asing dibuang", () => {
    for (const raw of [null, "x", "[]", "null", '{"watch":3,"setups":"a"}'])
      expect(parseAlerts(raw)).toMatchObject({ all: false, sound: true, watch: {} });
    const id = patternId(w, 1000, "buy");
    const raw = (time: number, tf = "M5") => JSON.stringify({ watch: { [id]: { ...w, tf, time } } });
    expect(Object.keys(parseAlerts(raw(1000), 1300).watch)).toEqual([id]);
    expect(parseAlerts(raw(1000), 1000 + 90_000).watch).toEqual({});
    expect(parseAlerts(raw(1000, "M1"), 1300).watch).toEqual({});
    expect(parseAlerts(JSON.stringify({ all: true, strongOnly: true })).strongOnly).toBe(true);
    expect(parseAlerts(JSON.stringify({ all: true })).strongOnly).toBe(false);
  });
  test("Setup dan notifikasi terkonfirmasi menyimpan grade, skor, dan faktor", () => {
    const scoredHammer: ChartPattern = {
      ...hammer("buy"),
      grade: "A+",
      score: 91,
      factors: [{ id: "candle", label: "Kualitas Candle", detail: "Body kuat", status: "pass" }],
    };
    const s = setupOf(buy, scoredHammer, [], 0)!;
    expect(s.grade).toBe("A+");
    expect(s.score).toBe(91);
    expect(s.factors).toHaveLength(1);
    const note = alertOf(w, "open", s, 2)!;
    expect(note.title).toBe("BTCUSD M5: Hammer Buy terkonfirmasi");
    expect(note.text).toContain("A+ (91)");
  });
});

describe("Rekomendasi Entry", () => {
  const s: Signal = { side: "buy", entry: 100, sl: 98, tp: 104, at: 1000, state: "open" };
  const tell = (before: Signal | null | undefined, now: Signal | null, at = 1300) => hintAlert(before, now, "XAUUSD", 2, at);
  test("yang sudah ada saat aplikasi dibuka tidak diberitahukan, yang baru diberitahukan sekali", () => {
    expect(tell(undefined, s)).toBeNull();
    expect(tell(null, s)).toMatchObject({ tone: "open", title: "XAUUSD: Rekomendasi Entry Buy" });
    expect(tell({ ...s, at: 500, state: "sl" }, s)?.tone).toBe("open");
    expect(tell(s, s)).toBeNull();
    expect(tell(null, s, 9000)).toBeNull();
  });
  test("TP dan SL memakai suaranya, dan yang tidak berlaku lagi diberitahukan", () => {
    expect(tell(s, { ...s, state: "tp" })?.tone).toBe("profit");
    expect(tell(s, { ...s, state: "sl" })?.tone).toBe("loss");
    for (const now of [{ ...s, state: "expired" as const }, null])
      expect(tell(s, now)).toMatchObject({ tone: "loss", title: "XAUUSD: rekomendasi tidak berlaku lagi" });
    expect(tell(s, { ...s, at: 1200 })?.text).toContain("sebelumnya tidak berlaku lagi");
    expect(tell({ ...s, state: "sl" }, null)).toBeNull();
    expect(tell({ ...s, state: "tp" }, { ...s, state: "sl" })).toBeNull();
  });
  test("notifikasinya mati selama Rekomendasi Entry di chart mati", () => {
    const fresh = parseAlerts(null);
    expect([hintOn(fresh, ""), hintOn(fresh, "tamu.")]).toEqual([false, false]);
    expect(hintOn({ ...fresh, hint: true }, "")).toBe(false);
    const lit = { ...fresh, feature: true };
    expect([hintOn(lit, ""), hintOn(lit, "tamu."), hintOn({ ...lit, hint: false }, "")]).toEqual([true, false, false]);
  });
});
