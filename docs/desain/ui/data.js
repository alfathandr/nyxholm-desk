/* Data contoh untuk semua layar. Di aplikasi jadi, semuanya datang dari backend Nyxholm. */
window.NyxDemo = (() => {
  const ALL = ["XAUUSD", "BTCUSD", "ETHUSD", "EURUSD"];
  const walk = (n, s, v, d) => { let x = s, q = 7; const r = () => (q = (q * 16807) % 2147483647) / 2147483647; return Array.from({ length: n }, (_, i) => { const o = x, c = o + (r() - 0.5 + d(i)) * v, h = Math.max(o, c) + r() * v * 0.5, l = Math.min(o, c) - r() * v * 0.5; x = c; return { o, c, h, l, v: 20 + r() * 80 }; }); };
  const base = walk(84, 4468, 3.4, (i) => (i < 26 ? -0.13 : i < 44 ? 0.3 : i < 56 ? -0.12 : 0.17));
  const move = (k, last) => { const e = base[83].c; return base.map((c) => ({ o: last + (c.o - e) * k, c: last + (c.c - e) * k, h: last + (c.h - e) * k, l: last + (c.l - e) * k, v: c.v })); };
  const flip = (k, last) => move(-k, last).map((c) => ({ ...c, h: Math.max(c.h, c.l), l: Math.min(c.h, c.l) }));
  const ema = (a, n) => { const k = 2 / (n + 1); let e = a[0].c; return a.map((c) => (e = c.c * k + e * (1 - k))); };
  const sma = (a, n) => a.map((_, i) => (i < n - 1 ? null : a.slice(i - n + 1, i + 1).reduce((s, c) => s + c.c, 0) / n));
  const study = (a) => {
    const mid = sma(a, 20), sd = mid.map((m, i) => (m == null ? null : Math.sqrt(a.slice(i - 19, i + 1).reduce((s, c) => s + (c.c - m) ** 2, 0) / 20)));
    let g = 1, l = 1, pv = 0, vv = 0, sg = 0;
    const rsi = a.map((c, i) => { const d = i ? c.c - a[i - 1].c : 0; g = (g * 13 + Math.max(d, 0)) / 14; l = (l * 13 + Math.max(-d, 0)) / 14; return (100 * g) / (g + l); });
    const vwap = a.map((c) => { pv += ((c.h + c.l + c.c) / 3) * c.v; vv += c.v; return pv / vv; });
    const f = ema(a, 12), s = ema(a, 26), line = f.map((v, i) => v - s[i]), signal = line.map((v) => (sg = v * 0.2 + sg * 0.8));
    return { emas: [{ speed: "fast", data: ema(a, 20) }, { speed: "mid", data: ema(a, 50) }], sma: [sma(a, 50)], bands: { mid, upper: mid.map((m, i) => (m == null ? null : m + 2 * sd[i])), lower: mid.map((m, i) => (m == null ? null : m - 2 * sd[i])) }, rsi, vwap, macd: { line, signal, hist: line.map((v, i) => v - signal[i]) } };
  };
  const spec = {
    XAUUSD: { name: "Emas", digits: 2, candles: move(1, 4482.15), change: "+0,84%", tone: "up", spread: "0,18", half: 0.09, contract: 100, k: 1, low: "4.433,80", high: "4.482,40", trend: { label: "Bullish kuat", tone: "up" } },
    BTCUSD: { name: "Bitcoin", digits: 1, candles: flip(20, 96420.5), change: "-1,12%", tone: "down", spread: "12,4", half: 6.2, contract: 1, k: -20, low: "96.388,2", high: "97.512,0", trend: { label: "Bearish", tone: "down" } },
    ETHUSD: { name: "Ethereum", digits: 2, candles: move(1.1, 3150.22), change: "+1,80%", tone: "up", spread: "1,05", half: 0.52, contract: 1, k: 1.1, low: "3.094,10", high: "3.151,40", trend: { label: "Bullish", tone: "up" } },
    EURUSD: { name: "Euro", digits: 5, candles: move(0.00006, 1.08425), change: "+0,03%", tone: "up", spread: "0,00008", half: 0.00004, contract: 100000, k: 0.00006, low: "1,08096", high: "1,08431", trend: { label: "Sideways", tone: "flat" } }
  };
  Object.values(spec).forEach((s) => { s.last = s.candles[83].c; s.spark = s.candles.filter((_, i) => i % 6 === 5).map((c) => c.c); s.study = study(s.candles); });
  const nf = (n, d = 2) => n.toLocaleString("id-ID", { minimumFractionDigits: d, maximumFractionDigits: d });
  const usd = (n) => `${n < -0.004 ? "-" : n > 0.004 ? "+" : ""}$${nf(Math.abs(n))}`;
  const toneOf = (n) => (n > 0.004 ? "up" : n < -0.004 ? "down" : "flat");
  /* Level analisa dihitung dari jarak yang sama di setiap instrumen. */
  const levels = (sym) => { const s = spec[sym]; return [["poc", "POC", -5.95], ["vah", "VAH", s.k < 0 ? -18.35 : -2.05], ["val", "VAL", s.k < 0 ? -2.05 : -18.35], ["ppoc", "pPOC", -24.65], ["liquidity", s.k < 0 ? "EQL" : "EQH", 5.25], ["liquidity", s.k < 0 ? "EQH" : "EQL", -16.85, 1], ["liquidity", s.k < 0 ? "PDL" : "PDH", 8.45], ["liquidity", s.k < 0 ? "PDH" : "PDL", -45.95], ["session", s.k < 0 ? "Asia Low" : "Asia High", -22.25, 1], ["session", s.k < 0 ? "London Low" : "London High", -3.55], ["session", s.k < 0 ? "London High" : "London Low", -33.05], ["pivot", "P", -23.95], ["pivot", s.k < 0 ? "S1" : "R1", -9.55], ["pivot", s.k < 0 ? "S2" : "R2", -1.15], ["pivot", s.k < 0 ? "S3" : "R3", 12.45], ["pivot", s.k < 0 ? "R1" : "S1", -38.35]].map(([kind, label, d, sw]) => ({ kind, label, price: s.last + d * s.k, swept: !!sw })); };
  const at = (a, p) => { for (let i = a.length - 1; i > 20; i--) if (a[i].l <= p && a[i].h >= p) return i; return 60; };
  const pos = (p) => { const s = spec[p.symbol]; return { ...p, at: at(s.candles, p.entry) }; };
  const positions = () => [
    pos({ id: "a", symbol: "XAUUSD", bot: "mm_hunter", mode: "live", side: "buy", size: 0.02, entry: 4478.95, sl: 4471.2, tp: 4498, risk: 7.75, age: "12 mnt", aiGuard: false, plan: [{ kind: "be", price: 4486.7, sl: 4479 }, { kind: "trail", price: 4490.6, sl: 4484.8 }] }),
    pos({ id: "b", symbol: "BTCUSD", bot: "trend_runner", mode: "live", side: "sell", size: 0.01, entry: 96828.5, sl: 96828.5, slKind: "sl_be", tp: 95200, risk: 510, age: "1 jam", aiGuard: true, plan: [{ kind: "be", price: 96420.6, sl: 96828.5, done: true }, { kind: "partial", price: 96010, label: "TP 1" }, { kind: "trail", price: 95900, sl: 96300 }] })
  ];
  const pnlAt = (p, price) => (price - p.entry) * (p.side === "buy" ? 1 : -1) * p.size * spec[p.symbol].contract;
  /* Bentuk untuk PositionCard. */
  const card = (p) => { const s = spec[p.symbol], v = pnlAt(p, s.last), d = p.side === "buy" ? 1 : -1, span = (p.tp - p.sl) * d, pct = (x) => Math.max(0, Math.min(100, ((x - p.sl) * d * 100) / span)); return { symbol: p.symbol, bot: p.bot, mode: p.mode, side: p.side, lot: nf(p.size), entry: nf(p.entry, s.digits), current: nf(s.last, s.digits), sl: nf(p.sl, s.digits), tp: nf(p.tp, s.digits), pnl: usd(v), tone: toneOf(v), r: `${v < 0 ? "-" : "+"}${nf(Math.abs(((s.last - p.entry) * d) / p.risk))}R`, age: p.age, progress: pct(s.last), entryAt: pct(p.entry), aiGuard: p.aiGuard, slLabel: p.slKind === "sl_be" ? "BE" : p.slKind === "sl_plus" ? "SL+" : "SL" }; };
  /* Bentuk untuk order di PriceChart. */
  const order = (p) => { const c = card(p); return { id: p.id, bot: p.bot, side: p.side, lot: c.lot, mode: p.mode, entry: p.entry, at: p.at, pnl: c.pnl, tone: c.tone, r: c.r, sl: p.sl, slKind: p.slKind || "sl", slMoney: usd(pnlAt(p, p.sl)), tp: p.tp, tpMoney: usd(pnlAt(p, p.tp)), plan: (p.plan || []).map((l) => ({ kind: l.kind, price: l.price, label: l.label, done: l.done, locks: l.sl != null ? usd(pnlAt(p, l.sl)) : null, money: l.kind === "partial" ? usd(pnlAt(p, l.price) / 2) : null })) }; };
  const bots = () => ({
    ai_autopilot: { enabled: true, scanInterval: 60, guardInterval: 15 },
    mm_hunter: { enabled: true, mode: "live", instruments: ["XAUUSD"], aiGuard: false },
    hyper_scalper: { enabled: false, mode: "demo_sim", instruments: ["XAUUSD", "BTCUSD"], aiGuard: false },
    trend_runner: { enabled: true, mode: "live", instruments: ["BTCUSD", "ETHUSD"], aiGuard: true }
  });
  const stats = {
    ai_autopilot: { status: "SCANNING", pnl: "+$96,40", tone: "up", real: "+$96,40", float: "$0,00", trades: "5", win: "80%", month: "+$638,10", mtrades: "71", open: 0 },
    mm_hunter: { status: "IN_POSITION", pnl: "+$61,20", tone: "up", real: "+$54,80", float: "+$6,40", trades: "6", win: "67%", month: "+$412,35", mtrades: "58", open: 1 },
    hyper_scalper: { status: "SCANNING", pnl: "-$12,80", tone: "down", real: "-$12,80", float: "$0,00", trades: "7", win: "43%", month: "+$88,20", mtrades: "132", open: 0 },
    trend_runner: { status: "IN_POSITION", pnl: "+$39,40", tone: "up", real: "+$35,32", float: "+$4,08", trades: "2", win: "100%", month: "+$205,70", mtrades: "19", open: 1 }
  };
  const names = { ai_autopilot: "AI Autopilot", mm_hunter: "MM Hunter", hyper_scalper: "Hyper Scalper", trend_runner: "Trend Runner", manual: "Manual" };
  const period = (k) => { const s = stats[k]; return { today: [{ label: "Realisasi", value: s.real, tone: s.real[0] === "-" ? "down" : "up" }, { label: "Floating", value: s.float, tone: s.float[0] === "+" ? "up" : "flat" }, { label: "Trade", value: s.trades }, { label: "Win rate", value: s.win }], month: [{ label: "Realisasi", value: s.month, tone: "up" }, { label: "Trade", value: s.mtrades }] }; };
  const profiles = [
    { id: "r", name: "Exness Raw", detail: "USD · 1:500", mode: "live", connection: "ok" },
    { id: "s", name: "Exness Standard", detail: "USD · 1:200", mode: "live", connection: "failed" },
    { id: "d", name: "Demo Simulator", detail: "USD · saldo awal $10.000", mode: "demo_sim", connection: "ok" }
  ];
  const curve = [0, 12, 8, 26, 21, 40, 33, 30, 48, 62, 55, 71, 66, 90, 84, 102, 97, 118, 131, 126, 149, 143, 162, 184];
  const history = [
    { symbol: "XAUUSD", bot: "ai_autopilot", side: "buy", lot: "0,02", open: "4.461,30", close: "4.474,80", exit: "TP", pnl: "+$27,00", tone: "up", r: "+1,80R", duration: "38 mnt", sl: "4.453,80", tp: "4.474,80", rr: "1 : 1,8", time: "14:08" },
    { symbol: "XAUUSD", bot: "hyper_scalper", side: "sell", lot: "0,01", open: "4.470,10", close: "4.474,20", exit: "SL", pnl: "-$4,10", tone: "down", r: "-1,00R", duration: "9 mnt", sl: "4.474,20", tp: "4.464,00", rr: "1 : 1,5", time: "13:51" },
    { symbol: "BTCUSD", bot: "trend_runner", side: "sell", lot: "0,01", open: "97.240,0", close: "96.905,0", exit: "SL_PLUS", pnl: "+$3,35", tone: "up", r: "+0,66R", duration: "2 jam 5 mnt", sl: "97.750,0", tp: "96.220,0", rr: "1 : 2,0", time: "11:26" },
    { symbol: "XAUUSD", bot: "mm_hunter", side: "buy", lot: "0,02", open: "4.442,60", close: "4.442,70", exit: "BE", pnl: "+$0,20", tone: "up", r: "+0,01R", duration: "21 mnt", sl: "4.434,80", tp: "4.461,00", rr: "1 : 2,4", time: "10:14" }
  ];
  /* Bahan kartu berbagi. */
  const TODAY = "24 Des 2026", seq = (n, a, b, amp, seed) => { let q = seed; const r = () => (q = (q * 16807) % 2147483647) / 2147483647; return Array.from({ length: n }, (_, i) => a + ((b - a) * i) / (n - 1) + (i && i < n - 1 ? (r() - 0.5) * amp : 0)); };
  const sharePortfolio = (demo) => [
    ["today", "Hari ini", "PnL hari ini", TODAY, 184.2, 20, "65%", "2,1", curve, [96.4, 61.2, -12.8, 39.4]],
    ["week", "7 hari", "PnL 7 hari", "18 sampai 24 Des 2026", 552.75, 96, "62%", "1,8", seq(40, 0, 552.75, 130, 11), [268.4, 171.15, 24.3, 88.9]],
    ["month", "Bulan ini", "PnL bulan ini", "1 sampai 24 Des 2026", 1344.35, 280, "60%", "1,7", seq(48, 0, 1344.35, 260, 23), [638.1, 412.35, 88.2, 205.7]]
  ].map(([value, label, title, date, pnl, trades, win, pf, line, parts]) => {
    const eq = demo ? 10184.2 : 12568.58, base = eq - pnl, pct = (x) => `${x < 0 ? "-" : "+"}${nf(Math.abs((x / base) * 100))}%`;
    return { value, label, data: { title, period: label, date, mode: demo ? "demo_sim" : "live", pct: pct(pnl), pnl: usd(pnl), balance: `$${nf(eq)}`, tone: toneOf(pnl), curve: line, stats: [{ label: "Trade", value: String(trades) }, { label: "Win rate", value: win }, { label: "Profit factor", value: pf }], bots: ["ai_autopilot", "mm_hunter", "hyper_scalper", "trend_runner"].map((bot, i) => ({ bot, pct: pct(parts[i]), pnl: usd(parts[i]), tone: toneOf(parts[i]) })) } };
  });
  const move100 = (a, b, side) => { const x = ((b - a) / a) * 100 * (side === "buy" ? 1 : -1); return `${x < -0.004 ? "-" : "+"}${nf(Math.abs(x))}%`; };
  const shareOrder = (p, mode) => { const s = spec[p.symbol], c = card(p), from = Math.max(0, Math.min(p.at, 80) - 24), line = s.candles.slice(from).map((k) => k.c); line[p.at - from] = p.entry; line[line.length - 1] = p.at === 83 ? p.entry : s.last; return { ...c, mode: mode || p.mode, status: "Berjalan", date: `${TODAY}, 15:21 WIB`, duration: p.age, price: c.current, priceLabel: "Harga kini", pct: move100(p.entry, s.last, p.side), rr: `1 : ${nf(Math.abs(p.tp - p.entry) / p.risk, 1)}`, line, entryAt: p.at - from }; };
  const shareTrade = (t, mode) => { const n = (x) => Number(x.replace(/\./g, "").replace(",", ".")), a = n(t.open), b = n(t.close), w = Math.max(Math.abs(b - a), Math.abs(n(t.tp) - a) * 0.25); return { ...t, mode: mode || "live", status: { TP: "Ditutup di TP", SL: "Ditutup di SL", SL_PLUS: "Ditutup di SL+", BE: "Ditutup di BE" }[t.exit], date: `${TODAY}, ${t.time} WIB`, entry: t.open, price: t.close, priceLabel: "Harga tutup", pct: move100(a, b, t.side), line: [...seq(16, a + (t.side === "buy" ? 1 : -1) * w * 0.5, a, w * 0.5, 5), ...seq(26, a, b, w * 0.55, 9).slice(1)], entryAt: 15 }; };
  const events = [
    { time: "20:30", currency: "USD", title: "Initial Jobless Claims", impact: "Tinggi", forecast: "224 rb", previous: "219 rb", eta: "5 jam lagi" },
    { time: "22:00", currency: "USD", title: "Penjualan rumah baru", impact: "Sedang", forecast: "710 rb", previous: "698 rb", eta: "7 jam lagi" },
    { time: "22:30", currency: "USD", title: "Stok minyak mentah EIA", impact: "Rendah", forecast: "-1,2 jt", previous: "-3,4 jt", eta: "7 jam lagi" }
  ];
  const log = [
    { id: 1, bot: "ai_autopilot", symbol: "XAUUSD", time: "15:21:04", cycle: 248, decision: "hold", lines: [{ label: "Kondisi pasar", text: "M5 bullish, harga di atas EMA 20 dan POC 4.476,20." }, { label: "Status posisi", text: "Tidak ada posisi AI di XAUUSD. MM Hunter memegang Buy 0,02 lot." }, { label: "Keputusan", text: "Tunggu uji ulang 4.478 sebelum entry. R:R di harga sekarang hanya 1,1." }], actions: [] },
    { id: 2, bot: "ai_autopilot", symbol: "BTCUSD", time: "15:18:22", cycle: 247, decision: "guard", lines: [{ label: "Kondisi pasar", text: "M15 bearish, harga di bawah EMA 50." }, { label: "Status posisi", text: "Sell 0,01 lot milik Trend Runner berjalan +0,80R." }, { label: "Keputusan", text: "Pindahkan SL ke titik impas dan biarkan posisi berjalan." }], actions: ["SL digeser ke 96.828,5 (BE)"] },
    { id: 3, bot: "mm_hunter", symbol: "XAUUSD", time: "15:09:40", decision: "executed", lines: [{ label: "Kondisi pasar", text: "Sweep EQL lalu candle M5 tutup kembali di atas zona." }, { label: "Status posisi", text: "Belum ada posisi." }, { label: "Keputusan", text: "Buy 0,02 lot dengan SL 4.471,20 dan TP 4.498,00." }], actions: ["Buy 0,02 lot di 4.478,95"] },
    { id: 4, bot: "hyper_scalper", symbol: "BTCUSD", time: "14:56:11", decision: "skipped", lines: [{ label: "Kondisi pasar", text: "Spread melebar ke 21,0." }, { label: "Status posisi", text: "Tidak ada posisi." }, { label: "Keputusan", text: "Entry dilewati karena rasio spread di atas batas." }], actions: [] },
    { id: 5, bot: "trend_runner", symbol: "BTCUSD", time: "14:21:35", decision: "executed", lines: [{ label: "Kondisi pasar", text: "Breakout turun dari squeeze M15." }, { label: "Status posisi", text: "Belum ada posisi." }, { label: "Keputusan", text: "Sell 0,01 lot, TP bertahap di 96.010,0 dan 95.200,0." }], actions: ["Sell 0,01 lot di 96.828,5"] }
  ];
  /* Mesin contoh: hitung mundur, analisa berjalan, lalu keputusan baru dengan alasannya. Backend asli mengirim hal yang sama: tanda sedang berjalan, lalu tiga bagian analisa. */
  const engine = (() => {
    const p = (n) => String(n).padStart(2, "0"), clock = (t) => `${p(Math.floor(t / 3600) % 24)}:${p(Math.floor(t / 60) % 60)}:${p(t % 60)}`, GAP = 30, RUN = 5;
    const L = (a, b, c) => [{ label: "Kondisi pasar", text: a }, { label: "Status posisi", text: b }, { label: "Keputusan", text: c }];
    const NEXT = [
      { symbol: "XAUUSD", price: "4.482,15", task: "Kawal Buy 0,02 lot milik MM Hunter", guard: true, decision: "hold", lines: L("Harga 4.482,15 menempel R2 dan VAH. M5 sampai H1 masih naik.", "MM Hunter Buy 0,02 lot, +0,41R. SL 4.471,20, TP 4.498,00.", "Tahan. Trigger BE di 4.486,70 belum tersentuh, jadi SL belum digeser."), actions: [] },
      { symbol: "XAUUSD", price: "4.482,15", task: "Cari entry baru", decision: "hold", lines: L("Tweezer Top muncul di dekat EQH 4.487,40, tetapi harga masih di atas EMA 20.", "Tidak ada posisi AI di XAUUSD.", "Belum entry. R:R Buy di harga ini hanya 1,1. Batas minimum 1,5. Tunggu uji ulang 4.478."), actions: [] },
      { symbol: "BTCUSD", price: "96.420,5", task: "Kawal Sell 0,01 lot milik Trend Runner", guard: true, decision: "guard", lines: L("M15 menembus EQL dan volume jual naik. Tidak ada tanda pembalikan.", "Trend Runner Sell 0,01 lot, +0,80R. SL sudah di titik impas.", "Biarkan berjalan sampai TP 1 di 96.010. SL tetap di 96.828,5 karena swing M5 belum terbentuk."), actions: ["SL diperiksa, tetap di 96.828,5"] }
    ];
    let t = 15 * 3600 + 21 * 60 + 18, left = 14, run = 0, n = 0, cycle = 248, on = true, timer = null, decisions = log.map((l) => ({ ...l, id: `d${l.id}`, type: "decision", guard: l.decision === "guard", price: null })).reverse();
    const subs = new Set(), tell = () => subs.forEach((f) => f());
    const step = () => {
      t += 1;
      if (on && run) { run += 1; if (run > RUN) { const d = NEXT[n % NEXT.length]; if (!d.guard) cycle += 1; decisions = [...decisions.map((x) => ({ ...x, fresh: false })), { ...d, id: `n${n}`, type: "decision", bot: "ai_autopilot", cycle: d.guard ? null : cycle, time: clock(t), fresh: true }].slice(-24); n += 1; run = 0; left = GAP; } }
      else if (on) { left -= 1; if (left <= 0) run = 1; }
      tell();
    };
    return {
      subscribe: (f) => { subs.add(f); if (!timer) timer = setInterval(step, 1000); return () => { subs.delete(f); if (!subs.size) { clearInterval(timer); timer = null; } }; },
      now: () => clock(t), scan: () => { if (on && !run) { run = 1; tell(); } }, setOn: (v) => { if (v === on) return; on = v; run = 0; left = GAP; setTimeout(tell); },
      decisions: () => decisions, cycle: () => cycle,
      live: () => { const d = NEXT[n % NEXT.length], c = `00:${p(Math.max(0, left))}`; return !on ? { state: "standby", symbol: "XAUUSD", note: "Tidak memindai dan tidak mengawal", progress: 0, countdown: null } : run ? { state: "analyzing", symbol: d.symbol, task: d.task, note: `${d.symbol} · ${run} dtk`, countdown: null } : { state: "monitoring", symbol: d.symbol, note: `Analisa berikutnya ${c}`, countdown: c, progress: 100 - (left / GAP) * 100 }; }
    };
  })();
  const useEngine = () => { const [, r] = React.useReducer((x) => x + 1, 0); React.useEffect(() => engine.subscribe(r), []); return engine; };
  const feedItems = (msgs, symbol, extra = []) => { const full = (x) => (x.length === 5 ? `${x}:00` : x); return [...[...extra, ...engine.decisions()].filter((d) => !symbol || d.symbol === symbol).map((d, i) => ({ ...d, s: full(d.time), i })), ...msgs.map((m, i) => ({ ...m, type: "message", s: full(m.time), i: 100 + i }))].sort((a, b) => (a.s < b.s ? -1 : a.s > b.s ? 1 : a.i - b.i)); };
  /* Komponen kecil yang memperbarui dirinya sendiri, supaya chart tidak digambar ulang tiap detik. */
  function LiveFeed({ msgs, on = true, drawer, symbol, extra = [], children, ...rest }) {
    const e = useEngine(), N = window.NyxTrade, h = React.createElement; React.useEffect(() => e.setOn(on), [on]);
    const live = e.live(), feed = h(N.AiFeed, { items: feedItems(msgs, symbol, extra), live, enabled: on, onScan: e.scan, ...rest });
    if (!drawer) return feed;
    const d = [...extra, ...e.decisions()].filter((x) => !symbol || x.symbol === symbol), last = d[d.length - 1];
    return h(N.AiDrawer, { live, summary: live.state === "analyzing" ? `${live.symbol}: ${live.task}` : `${last.symbol}: ${last.lines[2].text}` }, feed);
  }
  function LiveHud({ on, cycle, ...rest }) { const e = useEngine(), l = e.live(); React.useEffect(() => e.setOn(on), [on]); return React.createElement(window.NyxTrade.AiHud, { ...rest, state: l.state, countdown: l.countdown, cycle: e.cycle(), enabled: on, onScan: e.scan }); }
  function LiveLog({ filter }) { const e = useEngine(), N = window.NyxTrade; const a = e.decisions().filter((l) => filter.includes(l.bot)).reverse(); return a.length ? a.map((l, i) => React.createElement(N.DecisionLogItem, { ...l, key: l.id, defaultOpen: i < 2 })) : React.createElement("div", { className: "nx-card caption nx-muted", style: { textAlign: "center" } }, "Belum ada keputusan dari bot yang dipilih hari ini."); }
  const COMMANDS = [{ cmd: "/model", desc: "Ganti model AI" }, { cmd: "/new", desc: "Mulai chat baru" }, { cmd: "/status", desc: "Status engine dan bot" }, { cmd: "/help", desc: "Daftar perintah" }];
  const MSGS = [
      { id: 1, role: "user", time: "15:20", text: "Kenapa belum entry lagi di XAUUSD?" },
      { id: 2, role: "assistant", time: "15:20", model: "Hermes", text: "Harga masih $4 di atas zona uji ulang 4.478. Entry sekarang membuat R:R turun ke 1,1." },
      { id: 3, role: "user", time: "15:21", text: "Posisi BTC aman?" },
      { id: 4, role: "assistant", time: "15:21", model: "Hermes", text: "Sell 0,01 lot milik Trend Runner berjalan +0,80R. SL sudah di titik impas, jadi posisi ini tidak bisa berakhir rugi selain karena slippage atau biaya." }
    ];
  const reply = (q, active, open) => {
    const t = q.toLowerCase();
    if (t.startsWith("/status")) return `Engine tersambung. ${active} dari 4 bot aktif, ${open} posisi terbuka, rugi harian terpakai $12,80 dari $50,00.`;
    if (t.startsWith("/help")) return "Perintah: /model untuk ganti model, /new untuk chat baru, /status untuk keadaan engine.";
    if (t.startsWith("/model")) return "Model aktif: Hermes. Daftar model lain muncul di aplikasi jadi.";
    if (t.includes("xau")) return "M5 bullish. Harga di atas EMA 20 dan POC 4.476,20. Rencana utama: Buy saat uji ulang 4.478, SL 4.471,2, TP 4.494,2.";
    if (t.includes("ringkas")) return "20 trade hari ini dengan PnL +$184,20. Penyumbang terbesar AI Autopilot +$96,40. Hyper Scalper rugi $12,80.";
    return "Ini prototipe, jadi jawabannya masih contoh. Di aplikasi jadi, agent Hermes trading Anda yang menjawab.";
  };
  const chat = (c, q, active = 3) => {
    const text = q.trim(), s = c.state; if (!text || s.busy) return;
    if (text === "/new") return c.setState({ msgs: [] });
    const id = Date.now(), time = engine.now(), full = reply(text, active, (s.pos || [1, 2]).length);
    c.setState((v) => ({ busy: true, msgs: [...v.msgs, { id, role: "user", time, text }, { id: id + 1, role: "assistant", time, model: "Hermes", text: "Menganalisa", streaming: true }] }));
    clearTimeout(c.t4); c.t4 = setTimeout(() => c.setState((v) => ({ busy: false, msgs: v.msgs.map((m) => (m.id === id + 1 ? { ...m, text: full, streaming: false } : m)) })), 900);
  };
  const patterns = (sym) => { const d = spec[sym].k < 0; return [{ at: 59, side: d ? "sell" : "buy", label: d ? "Sweep High" : "Sweep Low" }, { at: 73, side: d ? "buy" : "sell", label: d ? "Tweezer Bottom" : "Tweezer Top" }]; };
  const book = () => { const p = spec.BTCUSD.last, mk = (d) => { let t = 0; return [0.8, 1.4, 0.6, 4.9, 1.1, 2.2].map((s, i) => { t += s; return { price: nf(p + d * (i + 1) * 2.5, 1), size: nf(s, 1), total: +t.toFixed(1), wall: s > 4 }; }); }; return { asks: mk(1).reverse(), bids: mk(-1) }; };
  const indicators = [["ema", "Overlay", "EMA", "20, 50", 1], ["sma", "Overlay", "SMA", "50", 0], ["bb", "Overlay", "Bollinger Bands", "20, 2", 0], ["vwap", "Overlay", "VWAP", "Anchor 07:00 WIB", 0], ["pivot", "Overlay", "Pivot Fibonacci harian", "P, R1 sampai R3, S1 sampai S3", 1], ["fvg", "Struktur dan likuiditas", "Fair Value Gap", "Zona aktif", 1], ["liq", "Struktur dan likuiditas", "Zona likuiditas", "EQH, EQL, PDH, PDL, sesi", 1], ["pat", "Struktur dan likuiditas", "Pola candle", "Tweezer, Sweep", 1], ["vp", "Struktur dan likuiditas", "Volume Profile", "POC, VAH, VAL, pPOC", 1], ["vpvr", "Struktur dan likuiditas", "VPVR", "24 baris", 1], ["wall", "Struktur dan likuiditas", "Whale Walls", "BTCUSD dan ETHUSD", 1], ["vol", "Panel bawah", "Volume", "20", 1], ["rsi", "Panel bawah", "RSI", "14", 0], ["macd", "Panel bawah", "MACD", "12, 26, 9", 0]].map(([id, group, name, detail, on]) => ({ id, group, name, detail, on: !!on }));
  const times = ["10:00", "11:00", "12:00", "13:00", "14:00", "15:00"];
  return { ALL, spec, nf, usd, toneOf, levels, positions, pnlAt, card, order, bots, stats, names, period, profiles, curve, history, events, log, patterns, book, indicators, times, sharePortfolio, shareOrder, shareTrade, engine, LiveFeed, LiveHud, LiveLog, COMMANDS, MSGS, chat };
})();
