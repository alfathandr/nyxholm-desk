/**
 * Server menilai sinyal lama dengan salinan Python dari patterns.ts dan setup.ts (`app/pybots/chart_patterns.py`).
 * Berkas contohnya dibaca test di kedua sisi. Setelah mengubah rumusnya di sini, ubah juga di Python, lalu tulis ulang:
 * PERBARUI_FIXTURE=1 pnpm test chart-patterns-fixture
 */
import { readFileSync, writeFileSync } from "node:fs";
import { expect, it } from "vitest";
import type { Candle } from "@/components/ui/types";
import type { TradingCandlesWithStructures, TradingTimeframe } from "@/lib/api/types/trading";
import { patternsIn } from "@/lib/desk/layers";
import { outcomeOf, setupOf } from "@/lib/desk/setup";

const FILE = new URL("../../../trading-engine/tests/fixtures/chart_patterns.json", import.meta.url);
const round = (v: number) => Number(v.toFixed(2));
type Full = Pick<TradingCandlesWithStructures, "dailyPivot" | "structures" | "economicCalendar">;

function build(seed: number, volume: boolean) {
  let s = seed;
  const r = () => (s = (s * 16807) % 2147483647) / 2147483647;
  const start = 1_766_448_000 + seed * 3600;
  let last = 2650;
  let drift = 0;
  const candles: Candle[] = Array.from({ length: 220 }, (_, i) => {
    if (i % 25 === 0) drift = (r() - 0.5) * 1.6;
    const o = last;
    const size = 0.6 + r() * 2.4;
    const c = o + drift * r() + (r() - 0.5) * size * 2;
    /* Kadang satu sumbu panjang, supaya hammer dan sweep ikut muncul. */
    const tail = r() < 0.25 ? size * 2 : size * 0.4;
    const [up, down] = r() < 0.5 ? [tail, size * 0.2 * r()] : [size * 0.2 * r(), tail];
    last = round(c);
    return { t: start + i * 300, o: round(o), h: round(Math.max(o, c) + up), l: round(Math.min(o, c) - down), c: last, v: volume ? Math.round(50 + r() * 300) : 0 };
  });
  const at = (i: number) => candles[i]!;
  const markers = Array.from({ length: 14 }, (_, k) => {
    const i = 30 + k * 13 + Math.floor(r() * 6);
    const buy = at(i).c > at(i).o;
    const sweep = k % 3 !== 0;
    return {
      time: at(i).t!, price: at(i).c, side: buy ? "buy" : "sell", label: "x",
      kind: sweep ? (buy ? "bullish_sweep" : "bearish_sweep") : buy ? "tweezer_bottom" : "tweezer_top",
      ...(sweep ? { trendContext: r() < 0.5 ? "trend_aligned" : "counter_trend", muted: false } : {}),
    };
  });
  const near = () => round(at(Math.floor(40 + r() * 170)).c + (r() - 0.5) * 3);
  const trend = (["bullish", "bearish", "ranging", null] as const)[seed % 4]!;
  const full = {
    dailyPivot: seed % 2 ? { sourceDay: "2026-12-22", p: String(near()), r1: String(near()), r2: String(near()), r3: String(near()), s1: String(near()), s2: String(near()), s3: String(near()) } : null,
    structures: {
      fvgs: [60, 110, 170].map((i) => ({ side: "bullish", low: round(at(i).l - 0.4), high: round(at(i).l + 0.5), formedAt: at(i).t! })),
      liquidityZones: [
        { kind: "eqh", label: "EQH", price: near(), status: "untested" },
        { kind: "eql", label: "EQL", price: near(), status: "swept_rejected" },
        { kind: "asia_high", label: "Asia H", price: near(), status: "untested" },
        { kind: "pdl", label: "PDL", price: near(), status: "untested" },
      ],
      patternMarkers: markers,
      volumeProfile: seed % 3 ? { poc: near(), vah: near(), val: near(), prevDayPoc: near() } : null,
      marketContext: { h1Trend: trend, m15Trend: seed % 5 ? trend : "bearish" },
    },
    economicCalendar: { status: "fresh", events: [{ source: "BLS", name: "CPI", time: at(120).t! + 60 }] },
  };
  return { candles, full, spread: [0, 0.2, 0.9][seed % 3]! };
}

const HARD: [RegExp, string][] = [
  [/struktur/, "structure"], [/tidak searah/, "direction"], [/Sumbu/, "wick"], [/melebar/, "overextended"],
  [/berita/, "news"], [/Spread/, "spread"], [/tren kuat/, "trend"],
];

it("contoh untuk salinan Python sama dengan hitungan chart", () => {
  const cases = [1, 2, 3, 4, 5, 6, 7, 8].map((seed) => {
    const { candles, full, spread } = build(seed, seed % 2 === 0);
    const tf: TradingTimeframe = "M5";
    const { levels, patterns } = patternsIn(full as unknown as Full, candles, tf, undefined, { spread, sym: seed === 8 ? "BTCUSD" : "XAUUSD" });
    const rows = patterns
      .filter((p) => p.state !== "wait")
      .map((p) => {
        const setup = setupOf(candles, { ...p, state: "ok" }, levels, spread);
        return {
          at: p.at,
          side: p.side,
          label: p.label,
          passed: p.state === "ok",
          grade: p.grade,
          score: p.score,
          hard: p.hardFail ? HARD.find(([r]) => r.test(p.hardFail!))![1] : null,
          setup: setup && { entry: setup.entry, sl: setup.sl, be: setup.be, tp: setup.tp },
          outcome: setup && outcomeOf(setup, candles),
        };
      });
    return {
      crypto: seed === 8,
      spread,
      candles: candles.map((b) => [b.t, b.o, b.h, b.l, b.c, b.v]),
      pivot: full.dailyPivot,
      structures: full.structures,
      events: full.economicCalendar.events.map((e) => e.time),
      rows,
    };
  });
  /* Contoh yang tidak menyentuh semua jalur tidak menjaga apa pun. */
  const rows = cases.flatMap((c) => c.rows);
  expect(new Set(rows.map((r) => r.label)).size).toBe(4);
  expect(new Set(rows.map((r) => r.grade)).size).toBe(4);
  expect(rows.filter((r) => r.passed).length).toBeGreaterThan(5);
  const text = JSON.stringify(cases);
  if (process.env["PERBARUI_FIXTURE"]) writeFileSync(FILE, `${text}\n`);
  expect(JSON.parse(readFileSync(FILE, "utf8"))).toEqual(JSON.parse(text));
});
