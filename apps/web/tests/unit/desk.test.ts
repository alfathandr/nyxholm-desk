import { describe, expect, it } from "vitest";
import type { TradingAutopilotLogItem } from "@/lib/api/types/autopilot";
import type { BotSummary } from "@/lib/api/types/bots";
import type { TradingHistoryItem, TradingPosition } from "@/lib/api/types/trading";
import { calendar } from "@/lib/desk/calendar";
import { aiBot, heroView, notices, performance, profiles, pythonBot, riskItems } from "@/lib/desk/account";
import { analysisLines, auditDecisions, liveState, logDecision, newest, planView } from "@/lib/desk/ai";
import { isDemo, ownerOf, plain, SYMBOL_OPTIONS, symbolOf, valueAt, type Desk } from "@/lib/desk/base";
import { bollinger, ema, macd, rsi, sma, vwap } from "@/lib/desk/indicators";
import { liveBarsOf, mergeLiveBars } from "@/lib/desk/link";
import { analysisOf, candlesOf, dayStats, nearLevels, withLive, withPrice } from "@/lib/desk/market";
import { byDay, chartMarkers, chartOrders, indexAt, pendingViews, positionView, tradeViews } from "@/lib/desk/orders";
import * as mock from "../mock/data";

const desk: Desk = { specs: mock.specs(), account: mock.account() };
const c = (closes: number[], v = 1) => closes.map((x, i) => ({ t: i * 60, o: x, h: x + 1, l: x - 1, c: x, v }));
const NOW = Date.now();
const [gold, btc] = mock.positions() as [TradingPosition, TradingPosition];

describe("indikator", () => {
  it("SMA dan EMA menunggu data cukup", () => {
    expect(sma(c([1, 2, 3, 4]), 3)).toEqual([null, null, 2, 3]);
    /* Benih (1+2+3)/3 = 2, lalu 4*0,5 + 2*0,5 = 3. */
    expect(ema(c([1, 2, 3, 4]), 3)).toEqual([null, null, 2, 3]);
  });
  it("Bollinger memakai simpangan populasi", () => {
    const b = bollinger(c([2, 4, 4, 4, 5, 5, 7, 9]), 8, 2);
    expect([b.mid[7], b.upper[7], b.lower[7]]).toEqual([5, 9, 1]);
  });
  it("RSI Wilder: naik terus 100, datar 50, dan contoh hitung tangan", () => {
    expect(rsi(c([1, 2, 3, 4]), 3)[3]).toBe(100);
    expect(rsi(c([5, 5, 5, 5]), 3)[3]).toBe(50);
    /* naik 2/3, turun 1/3 → 66,67. Lalu turun 1: naik 4/9, turun 5/9 → 44,44. */
    const r = rsi(c([10, 11, 10, 11, 10]), 3);
    expect(r[3]).toBeCloseTo(66.667, 2);
    expect(r[4]).toBeCloseTo(44.444, 2);
  });
  it("MACD pada kenaikan tetap 1 per bar bernilai selisih jeda EMA", () => {
    const m = macd(c(Array.from({ length: 60 }, (_, i) => i)));
    expect(m.line[24]).toBeNull();
    expect(m.line[59]).toBeCloseTo(7, 6);
    expect(m.signal[32]).toBeNull();
    expect(m.hist[59]).toBeCloseTo(0, 6);
  });
  it("VWAP mulai lagi pada 00:00 UTC dan kosong tanpa volume", () => {
    const day = [
      { t: 86_340, o: 10, h: 10, l: 10, c: 10, v: 5 },
      { t: 86_400, o: 20, h: 20, l: 20, c: 20, v: 1 },
      { t: 86_460, o: 30, h: 30, l: 30, c: 30, v: 3 },
    ];
    expect(vwap(day)).toEqual([10, 20, 27.5]);
    expect(vwap(c([1, 2], 0))).toBeNull();
  });
});

describe("pembuat dan teks", () => {
  it("botId, lalu asal posisi, lalu tidak diketahui", () => {
    expect(ownerOf({ botId: "mm_hunter", origin: "MANUAL" })).toBe("mm_hunter");
    expect(ownerOf({ origin: "AI_AUTOPILOT" })).toBe("ai_autopilot");
    expect(ownerOf({ origin: "EXTERNAL" })).toBe("manual");
    /* Posisi bot yang belum tercatat pemiliknya tidak boleh terlihat seperti posisi manual. */
    expect(ownerOf({ botId: "python_bot", origin: "PYTHON_BOT" })).toBe("python_bot");
    expect(ownerOf({ origin: "PYTHON_BOT" })).toBe("python_bot");
    expect(ownerOf({ origin: null })).toBe("unknown");
    expect(ownerOf({ botId: "bot_baru" })).toBe("unknown");
    /* Pada riwayat `origin` adalah penutupnya, jadi tidak boleh dipakai sebagai pembuat. */
    expect(ownerOf({ origin: "AI_AUTOPILOT", positionOrigin: null })).toBe("unknown");
  });
  it("membuang emoji dan markdown, mengenali akhiran broker", () => {
    expect(plain("🟢 **Buy** XAUUSD ⚠️ di 4.478,95")).toBe("Buy XAUUSD di 4.478,95");
    expect(symbolOf("XAUUSDm")).toBe("XAUUSD");
    expect(symbolOf("AUDUSD")).toBeNull();
  });
});

describe("posisi dan order", () => {
  it("kartu posisi memakai angka backend", () => {
    const v = positionView(desk, gold, mock.chartActivity("XAUUSD", [gold]), new Set(["mm_hunter"]), NOW);
    expect(v).toMatchObject({
      entry: "4.478,95",
      sl: "4.471,20",
      tp: "4.498,00",
      pnl: "+$6,40",
      tone: "up",
      r: "+0,41R",
      aiGuard: true,
      slLabel: "SL",
    });
    expect(v.progress).toBeCloseTo(40.5, 0);
  });
  it("SL di entry menjadi BE, dan tanpa TP tidak ada bilah", () => {
    expect(positionView(desk, btc, undefined, new Set(), NOW)).toMatchObject({ slLabel: "BE", r: "-" });
    const bare = positionView(desk, { ...gold, takeProfit: null, floatingPnl: null }, undefined, new Set(), NOW);
    expect(bare).toMatchObject({ tp: "-", pnl: "-", tone: "flat" });
    expect(bare).not.toHaveProperty("progress");
  });
  it("order chart membawa nilai uang SL dan TP", () => {
    const candles = candlesOf(mock.candles("XAUUSD", "M5", 100));
    const [o] = chartOrders(desk, "XAUUSD", [gold, btc], mock.chartActivity("XAUUSD", [gold]), candles);
    /* (4471,20 - 4478,95) x 0,02 x 100 = -15,50 dan (4498 - 4478,95) x 2 = 38,10 */
    expect(o).toMatchObject({ slMoney: "-$15,50", tpMoney: "+$38,10", slKind: "sl", mode: "live" });
    expect(o!.at).toBeGreaterThan(95);
    expect(o!.plan!.map((p) => p.kind)).toEqual(["be", "trail"]);
    const act = mock.chartActivity("XAUUSD", [gold]);
    act.positions[0]!.exitPlan![0]!.done = true;
    /* Target yang sudah kena tidak ikut digambar. */
    expect(chartOrders(desk, "XAUUSD", [gold], act, candles)[0]!.plan!.map((p) => p.kind)).toEqual(["trail"]);
  });
  it("penanda riwayat hanya saat diminta, dan yang di luar rentang dibuang", () => {
    const candles = candlesOf(mock.candles("XAUUSD", "M5", 100));
    const orders = chartOrders(desk, "XAUUSD", [gold], undefined, candles);
    const at = (past: boolean, h = mock.history()) => chartMarkers(desk, "XAUUSD", orders, undefined, h, candles, past);
    expect(at(false)).toHaveLength(1);
    expect(at(true).filter((m) => m.kind === "exit")).toHaveLength(3);
    expect(at(true, [{ ...mock.history()[0]!, timestamp: "2020-01-01T00:00:00Z" }])).toHaveLength(1);
  });
  it("mencari candle dari waktu", () => {
    const l = c([1, 2, 3]);
    expect([-1, 0, 59, 60, 999].map((t) => indexAt(l, t))).toEqual([-1, 0, 0, 1, 2]);
  });
  it("riwayat terbaru di atas dan dipisah per hari WIB", () => {
    const h = { ...mock.history()[0]!, kind: "close" as const };
    const items = ["2026-12-24T16:59:00Z", "2026-12-25T02:00:00Z", "2026-12-24T17:01:00Z", "2026-12-20T03:00:00Z"].map(
      (timestamp, i) => ({ ...h, id: `h${i}`, timestamp }),
    );
    const days = byDay(tradeViews(desk, items), Date.parse("2026-12-25T05:00:00Z"));
    expect(days.map((d) => [d.day, d.rows.map((r) => r.id)])).toEqual([
      ["Hari ini, Jumat 25 Desember 2026", ["h1", "h2"]],
      ["Kemarin, Kamis 24 Desember 2026", ["h0"]],
      ["Minggu 20 Desember 2026", ["h3"]],
    ]);
  });
  it("riwayat memakai arah posisi, bukan sisi deal penutup", () => {
    const t = tradeViews(desk, mock.history());
    expect(t[0]).toMatchObject({ side: "buy", exit: "TP", pnl: "+$27,00", bot: "ai_autopilot" });
    expect(tradeViews(desk, [{ ...mock.history()[0]!, direction: null }])[0]!.side).toBeNull();
  });
  it("order menunggu tidak memuat SL dan TP milik posisi", () => {
    const o = mock.orders()[0]!;
    expect(
      pendingViews(desk, [o, { ...o, id: "x", orderType: "sltp" }, { ...o, id: "y", state: "filled" }]).map((v) => v.text),
    ).toEqual(["Sell Limit 0,01 lot di 97.400,00"]);
  });
});

describe("pasar", () => {
  it("perubahan hari ini dari bar H1 pertama hari UTC", () => {
    const now = Date.UTC(2026, 11, 24, 3);
    const h = (d: number, hour: number, o: number, x = o) => ({
      t: Date.UTC(2026, 11, d, hour) / 1000,
      o,
      h: x + 1,
      l: o - 1,
      c: x,
    });
    const s = dayStats([h(23, 23, 90), h(24, 0, 100), h(24, 1, 100, 104)], 102, now);
    expect(s).toMatchObject({ change: "+2,00%", tone: "up", low: 99, high: 105 });
    /* Akhir pekan: bar terakhir lebih tua dari hari ini. */
    expect(dayStats([h(20, 5, 50, 51)], null, now).change).toBe("+2,00%");
    expect(dayStats([], null, now)).toMatchObject({ change: "-", tone: "flat", low: null });
  });
  it("harga terbaru menggerakkan atau membuka candle, tanpa mengarang yang terlewat", () => {
    const l = c([10, 11]);
    expect(withPrice(l, 14, 90, "M1").at(-1)).toMatchObject({ c: 14, h: 14, l: 10 });
    const next = withPrice(l, 9, 130, "M1");
    expect(next).toHaveLength(2);
    expect(next.at(-1)).toMatchObject({ t: 120, o: 11, c: 9 });
    expect(withPrice(l, 9, 600, "M1")).toBe(l);
    expect(withPrice(l, null, 90, "M1")).toBe(l);
  });
  it("lapisan analisa dan level terdekat", () => {
    const r = mock.candles("XAUUSD", "M5", 100);
    const a = analysisOf(r, candlesOf(r));
    expect(a.pivots).toHaveLength(7);
    expect(a.liquidity.find((l) => l.label === "London Low")?.kind).toBe("session");
    expect(a.zones[0]!.from).toBe(78);
    const near = nearLevels([...a.pivots, ...a.liquidity, ...a.profile], 4482.15, 2);
    expect(near).toHaveLength(8);
    expect(near.map((n) => n.label)).not.toContain("EQL");
    expect(near[0]!.gap.startsWith("+")).toBe(true);
    expect(analysisOf(undefined, [])).toMatchObject({ pivots: [], profile: [] });
  });
});

const log = (over: Partial<TradingAutopilotLogItem>): TradingAutopilotLogItem => ({
  ...mock.autopilot().recentLogs[0]!,
  ...over,
});
describe("AI", () => {
  it("memecah tiga baris analisa, dan menampilkan bentuk lain utuh", () => {
    expect(analysisLines(log({}).analysis).map((l) => l.label)).toEqual(["Kondisi pasar", "Status posisi", "Keputusan"]);
    expect(analysisLines("**Kondisi Pasar:** naik\nlanjutan\n2. Keputusan: tunggu")).toEqual([
      { label: "Kondisi pasar", text: "naik\nlanjutan" },
      { label: "Keputusan", text: "tunggu" },
    ]);
    expect(analysisLines("Bebas.")).toEqual([{ label: "Analisa", text: "Bebas." }]);
    expect(analysisLines("")).toEqual([]);
  });
  it("jenis keputusan", () => {
    const kind = (o: Partial<TradingAutopilotLogItem>) => logDecision(log(o)).decision;
    expect(kind({})).toBe("hold");
    expect(kind({ actions: [{ action: "hold" }] })).toBe("hold");
    expect(kind({ actions: [{ action: "open_position" }] })).toBe("executed");
    expect(kind({ receipts: ["✅ Buy 0.02"] })).toBe("executed");
    expect(kind({ status: "error" })).toBe("error");
    const router = logDecision(log({ actions: [], receipts: ["- 🧭 Router AI: role `trading`, model `rahasia-1`"] }));
    expect([router.decision, router.actions]).toEqual(["hold", []]);
    const failed = logDecision(log({ status: "error", analysis: "Siklus AI gagal: hermes:rahasia-1 HTTP 500" }));
    expect(JSON.stringify(failed.lines)).not.toMatch(/hermes|rahasia/i);
    expect(plain("Hermes Agent menolak permintaan (HTTP 500).")).toBe("Agent menolak permintaan (HTTP 500).");
    expect(kind({ providerLabel: "autopilot-guard" })).toBe("guard");
  });
  it("instrumen log hanya disebut bila pasti", () => {
    expect(logDecision(log({})).symbol).toBe("XAUUSD");
    expect(logDecision(log({ analysis: "BTCUSD lemah, XAUUSD kuat" }))).not.toHaveProperty("symbol");
  });
  it("audit bot: perubahan pengaturan bukan keputusan", () => {
    const d = auditDecisions(mock.audit());
    expect(d.map((x) => x.decision)).toEqual(["executed", "skipped", "executed", "skipped"]);
    expect(d[1]!.lines[1]).toEqual({ label: "Alasan", text: "Spread di atas batas" });
  });
  it("hitung mundur dari waktu engine, tanpa progres palsu", () => {
    const at = Date.parse("2026-12-24T08:00:30Z");
    const a = { ...mock.autopilot(), lastCycleAt: "2026-12-24T08:00:00Z", nextCycleAt: "2026-12-24T08:01:00Z" };
    expect(liveState(a, "XAUUSD", at)).toMatchObject({ state: "monitoring", countdown: "00:30", progress: 50 });
    expect(liveState({ ...a, nextCycleAt: null }, "XAUUSD", at)).not.toHaveProperty("countdown");
    expect(liveState({ ...a, running: true, currentActivity: "🔍 Membaca chart" }, "XAUUSD", at)).toEqual({
      state: "analyzing",
      symbol: "XAUUSD",
      note: "Membaca chart",
      task: "Membaca chart",
    });
    expect(liveState({ ...a, phase: "off" }, "XAUUSD", at).state).toBe("standby");
    expect(liveState({ ...a, activeGuardMode: true }, "XAUUSD", at).state).toBe("guard");
  });
  it("rencana dari log", () => {
    const p = planView(mock.autopilot(), 2)!;
    expect(p.plans[0]).toMatchObject({
      kind: "Pantulan",
      priority: "Utama",
      entry: "4.477,20 sampai 4.478,60",
      sl: "4.471,20",
      rr: "2,4",
    });
    expect(p.entries[1]).toEqual({ side: "sell", price: 4487.4 });
    expect(planView({ ...mock.autopilot(), recentLogs: [log({ planVisuals: [] })] }, 2)).toBeNull();
  });
});

const hist = (o: Partial<TradingHistoryItem>): TradingHistoryItem => ({ ...mock.history()[0]!, ...o });
describe("akun, performa, dan bot", () => {
  const now = Date.parse("2026-12-24T08:00:00Z");
  it("hero: PnL hari ini adalah hasil ditutup ditambah floating", () => {
    expect(heroView(desk, 2, [0])).toMatchObject({ balance: "$10.184", cents: ",20", pnl: "+$184,20", floating: "+$10,48" });
    expect(heroView({ specs: [], account: undefined }, 0, [])).toMatchObject({ balance: "-", cents: "", pnl: "-" });
    expect(heroView({ specs: [], account: { ...mock.account(), realizedPnlToday: null } }, 0, []).pnl).toBe("-");
  });
  it("performa per periode, penutupan bertahap digabung", () => {
    const items = [
      hist({ id: "1", positionId: "a", netPnl: "10", timestamp: "2026-12-24T01:00:00Z" }),
      hist({ id: "2", positionId: "a", netPnl: "10", timestamp: "2026-12-24T02:00:00Z" }),
      hist({ id: "3", positionId: "b", netPnl: "-5", timestamp: "2026-12-24T03:00:00Z" }),
      hist({ id: "4", positionId: "c", netPnl: "100", timestamp: "2026-12-20T03:00:00Z" }),
    ];
    const p = performance(desk, items, "Hari ini", now);
    expect(p.total).toBe("+$15,00");
    expect(p.curve).toEqual([0, 20, 15]);
    expect(p.stats.map((s) => s.value)).toEqual(["+0,15%", "2", "50%", "4,0"]);
    expect(performance(desk, items, "7 hari", now).total).toBe("+$115,00");
    const moved = performance(
      desk,
      [...items, hist({ id: "5", kind: "balance", timestamp: "2026-12-24T03:00:00Z" })],
      "Hari ini",
      now,
    );
    expect(moved.stats[0]!.value).toBe("-");
  });
  it("AI dihitung dari riwayat dan posisinya sendiri", () => {
    const items = [hist({ netPnl: "27", timestamp: "2026-12-24T07:00:00Z" })];
    const own = { ...gold, botId: "ai_autopilot", floatingPnl: "3" } as unknown as TradingPosition;
    expect(aiBot(desk, mock.autopilot(), items, [own, btc], "XAUUSD", now)).toMatchObject({
      pnl: "+$30,00",
      open: 1,
      trades: 1,
      winRate: "100%",
      status: "IN_POSITION",
    });
  });
  it("bot Python", () => {
    const [mm] = mock.bots() as [BotSummary];
    expect(pythonBot(mm)).toMatchObject({ pnl: "+$61,20", winRate: "67%", mode: "live", status: "IN_POSITION" });
    expect(pythonBot({ ...mm, enabled: false })).not.toHaveProperty("mode");
    expect(pythonBot({ ...mm, paused: true }).status).toBe("PAUSED");
    expect(
      pythonBot({
        ...mm,
        sizingWarnings: [{ instrument: "BTCUSD", level: "blocked", minLot: 0.01, riskPerTradeUsd: 10, lastRequiredRiskUsd: 13 }],
      } as BotSummary).warning,
    ).toBe("Lot minimum BTCUSD butuh risiko $13,00 per trade. Batas Anda $10,00. Naikkan di Lot dan risiko bila sesuai rencana Anda.");
  });
  it("batas risiko hanya yang dikirim backend", () => {
    expect(riskItems(desk, mock.riskLimits(), 2, mock.exposure())).toEqual([
      { label: "Rugi harian", used: "$0,00", limit: "$50,00", pct: 0 },
      { label: "Slot posisi", used: "2", limit: "3", pct: 67 },
      { label: "Risiko gabungan XAUUSD", used: "$15,50", limit: "$20,00", pct: 78 },
    ]);
    expect(
      riskItems({ account: undefined }, undefined, undefined, {
        items: [],
        limits: { maxCombinedInstrumentRiskUsd: null, maxTotalOpenPositionsAllBots: null },
      }),
    ).toEqual([]);
    const loss = (over: object) => riskItems({ account: { ...mock.account(), ...over } }, mock.riskLimits(), undefined, undefined)[0];
    /* Untung menutup rugi, akun sen dihitung ke dolar, dan nilai yang belum ada tidak ditulis nol. */
    expect(loss({ realizedPnlToday: "30.00", floatingPnl: "-10.00" })).toMatchObject({ used: "$0,00", pct: 0 });
    expect(loss({ realizedPnlToday: "-900.00", floatingPnl: "-100.00", currency: "USC", accountUnitsPerUsd: "100" })).toMatchObject({
      used: "$10,00",
      pct: 20,
    });
    expect(loss({ realizedPnlToday: null })).toMatchObject({ used: "-", pct: 0 });
  });
  it("profile aktif mengikuti mode akun", () => {
    const at = (mode: "real" | "none", list = mock.accounts()) => profiles(mode, list, null, mock.account());
    /* Belum ada akun yang terhubung: akun tersimpan tetap bisa dipilih, tetapi tidak ada yang tampil aktif. */
    expect(at("none").value).toBe("none");
    expect(at("none").list.map((p) => p.name)).toEqual(["Belum ada akun", "Exness Raw", "Exness Standard"]);
    expect(at("real").value).toBe("acc-raw");
    expect(at("real").list.map((p) => [p.name, p.mode, p.connection])).toEqual([
      ["Exness Raw", "live", "ok"],
      ["Exness Standard", "live", "failed"],
    ]);
    const demo = mock.accounts().map((a) => ({ ...a, mode: "demo" as const }));
    expect(at("real", demo).list.map((p) => p.mode)).toEqual(["demo", "demo"]);
    expect(isDemo({ accounts: demo, envAccount: null })).toBe(true);
    expect(isDemo({ accounts: mock.accounts(), envAccount: null })).toBe(false);
    expect(isDemo(undefined)).toBe(false);
    /* Akun tanpa daftar dianggap real. */
    expect(at("real", []).list[0]).toMatchObject({ mode: "live", id: at("real", []).value });
  });
  it("kalender dan notifikasi", () => {
    const e = calendar(
      [
        { source: "BLS", name: "CPI", time: now / 1000 + 5 * 3600 },
        { source: "Fed", name: "Lama", time: now / 1000 - 9000 },
      ],
      now,
    );
    expect(e).toHaveLength(1);
    expect(e[0]).toMatchObject({ time: "20:00", title: "CPI", detail: "BLS" });
    expect(notices(mock.events())[1]!.text).toBe("MM Hunter Buy 0,02 lot XAUUSD di 4.478,95.");
  });
});

it("catatan penutupan posisi dari engine tidak tampil sebagai keputusan AI", () => {
  const base = mock.autopilot().recentLogs[0]!;
  const recentLogs = [
    { ...base, id: "tutup", engineType: "system", providerLabel: "system", status: "ok", receipts: ["CLOSED SELL @ $4477.11"] },
    { ...base, id: "pasar", engineType: "system", providerLabel: "system", status: "skipped" },
    base,
  ] as TradingAutopilotLogItem[];
  expect(newest({ ...mock.autopilot(), recentLogs }).map((l) => l.id)).not.toContain("tutup");
  expect(newest({ ...mock.autopilot(), recentLogs })).toHaveLength(2);
});

it("nilai uang USDJPY dalam dolar, dan nama pendeknya bukan USD", () => {
  /* 0,10 lot turun 0,32 yen dari 160: 3.200 yen, atau 20,04 dolar di harga 159,68. */
  expect(valueAt(desk, { symbol: "USDJPY", side: "buy", entry: "160.000", price: "159.680", volume: "0.10" })).toBeCloseTo(-20.04, 2);
  expect(SYMBOL_OPTIONS.map((o) => o.label)).toEqual(["XAU", "BTC", "ETH", "EUR", "XAG", "GBP", "JPY"]);
});

describe("candle dari engine", () => {
  const base = [
    { t: 0, o: 10, h: 12, l: 9, c: 11, v: 1 },
    { t: 60, o: 11, h: 11, l: 11, c: 11, v: 1 },
  ];
  const quote = { instrument: "XAUUSD" } as never;

  it("tidak menghilangkan puncak yang sudah terlihat, dan menutup candle lama tanpa REST", () => {
    mergeLiveBars({ barsEpoch: 1, quote, bars: { M1: [[60, 11, 15, 11, 15]] } });
    mergeLiveBars({ barsEpoch: 1, quote, bars: { M1: [[60, 11, 15, 10, 10.5]] } });
    expect(withLive(base, liveBarsOf("XAUUSD", "M1"), "M1").at(-1)).toMatchObject({ o: 11, h: 15, l: 10, c: 10.5 });
    mergeLiveBars({ barsEpoch: 1, quote, bars: { M1: [[60, 11, 16, 10, 13], [120, 13, 13, 13, 13]] } });
    mergeLiveBars({ barsEpoch: 1, quote, bars: { M1: [[120, 13, 14, 13, 14], [180, 14, 14, 14, 14]] } });
    const c = withLive(base, liveBarsOf("XAUUSD", "M1"), "M1");
    expect(c.map((x) => x.t)).toEqual([120, 180]);
    expect(withLive(base.slice(), liveBarsOf("XAUUSD", "M1").slice(0, 2), "M1")).toMatchObject([
      { t: 60, h: 16, l: 10, c: 13 },
      { t: 120, h: 14, c: 14 },
    ]);
  });

  it("membiarkan Close REST pada candle yang sudah selesai, dan tidak melompati celah data", () => {
    expect(withLive(base, [{ t: 0, o: 10, h: 13, l: 9, c: 99 }], "M1")[0]).toMatchObject({ h: 13, c: 11 });
    expect(withLive(base, [{ t: 300, o: 1, h: 1, l: 1, c: 1 }], "M1")).toBe(base);
  });

  it("membuang candle lama saat akun berganti", () => {
    mergeLiveBars({ barsEpoch: 2, quote, bars: { M1: [[60, 1, 1, 1, 1]] } });
    expect(liveBarsOf("XAUUSD", "M1")).toEqual([{ t: 60, o: 1, h: 1, l: 1, c: 1 }]);
  });
});
