/* Logika halaman tamu. Hanya memakai data yang boleh dilihat publik: harga, analisa, posisi, lot, dan untung rugi. */
window.NyxGuest = (() => {
  const D = window.NyxDemo, KEY = "nyx-sym";
  const FILES = { m: ["Masuk", "Tamu", "TamuChart", "Main"], d: ["DMasuk", "DTamu", "DTamuChart", "DBeranda"], t: ["TMasuk", "TTamu", "TTamuChart", "TBeranda"], l: ["TLMasuk", "TLTamu", "TLTamuChart", "TLBeranda"] };
  const go = (form) => { const [login, pick, chart, home] = FILES[form].map((f) => `${f}.dc.html`); return { login, pick, chart, home }; };
  const start = () => { try { const v = JSON.parse(localStorage.getItem(KEY) || "null"); return v && Date.now() - v.at < 10000 ? v.sym : "XAUUSD"; } catch { return "XAUUSD"; } };
  const remember = (sym) => { try { localStorage.setItem(KEY, JSON.stringify({ sym, at: Date.now() })); } catch {} };
  const price = (k) => D.nf(D.spec[k].last, D.spec[k].digits);
  const L = (a, b, c) => [{ label: "Kondisi pasar", text: a }, { label: "Status posisi", text: b }, { label: "Keputusan", text: c }];
  const EXTRA = [
    { id: "g1", type: "decision", bot: "trend_runner", symbol: "ETHUSD", time: "15:12:08", decision: "hold", lines: L("M15 naik bertahap di atas EMA 50. Volume belum menguat.", "Tidak ada posisi di ETHUSD.", "Tunggu breakout di atas 3.156 dengan volume di atas rata-rata."), actions: [] },
    { id: "g2", type: "decision", bot: "ai_autopilot", symbol: "EURUSD", time: "15:05:47", decision: "skipped", lines: L("Harga bergerak datar dalam rentang sempit sejak pagi.", "Tidak ada posisi di EURUSD.", "Lewati. Jarak ke target tidak sebanding dengan risikonya."), actions: [] }
  ];
  /* Chat tamu berdiri sendiri: tidak membaca chat pemilik, tidak bisa mengirim order, dan menolak pertanyaan soal akun. */
  const reply = (q, sym) => {
    const t = q.toLowerCase(), i = D.spec[sym], here = D.positions().filter((p) => p.symbol === sym).map(D.card);
    if (/saldo|balance|ekuitas|equity|akun|account|broker|profile|leverage|modal|margin|deposit|live|demo/.test(t)) return "Informasi akun tidak dibagikan di mode tamu. Saya bisa menjelaskan kondisi pasar, posisi yang terbuka, dan alasan di baliknya.";
    if (/\b(buka|open|pasang|tutup|close)\b|^(buy|sell)\b/.test(t)) return "Mode tamu hanya untuk melihat, jadi order tidak bisa dikirim dari sini.";
    if (/posisi|lot|profit|untung|rugi|loss/.test(t)) return here.length ? here.map((c) => `${c.side === "buy" ? "Buy" : "Sell"} ${c.lot} lot ${sym} milik ${D.names[c.bot]}, entry ${c.entry}, sekarang ${c.pnl} (${c.r}). SL ${c.sl}, TP ${c.tp}.`).join(" ") : `Tidak ada posisi terbuka di ${sym}.`;
    if (/analisa|kondisi|tren|kenapa|kapan|entry|naik|turun|arah/.test(t)) { const d = i.k < 0 ? "di bawah" : "di atas", p = (x) => D.nf(i.last + x * i.k, i.digits === 5 ? 5 : 1); return `${sym} di ${price(sym)}, ${i.trend.label.toLowerCase()} di M5 dan ${d} EMA 20. AI menunggu uji ulang ${p(-4.15)}. Skenario batal bila harga menembus ${p(-10.95)}.`; }
    return "Ini prototipe, jadi jawabannya masih contoh. Coba tanya kondisi pasar atau posisi yang terbuka.";
  };
  const send = (c, q) => {
    const text = q.trim(); if (!text || c.state.busy) return;
    const id = Date.now(), time = D.engine.now(), full = reply(text, c.state.sym);
    c.setState((v) => ({ busy: true, msgs: [...v.msgs, { id, role: "user", time, text }, { id: id + 1, role: "assistant", time, model: "AI", text: "Menganalisa", streaming: true }] }));
    clearTimeout(c.t4); c.t4 = setTimeout(() => c.setState((v) => ({ busy: false, msgs: v.msgs.map((m) => (m.id === id + 1 ? { ...m, text: full, streaming: false } : m)) })), 900);
  };
  const last = (sym) => [...EXTRA, ...D.log.map((l) => l).reverse()].filter((l) => l.symbol === sym).pop();
  const cards = (form) => D.ALL.map((k) => { const i = D.spec[k], n = D.positions().filter((p) => p.symbol === k).length, l = last(k); return { symbol: k, name: i.name, price: price(k), change: i.change, tone: i.tone, spark: i.spark, status: n ? `${n} posisi` : "Memantau", statusTone: n ? "up" : "info", note: l ? l.lines[2].text : "", href: go(form).chart, pick: () => remember(k) }; });
  const publicCard = (p) => { const c = D.card(p); delete c.mode; delete c.aiGuard; return { ...c, id: p.id }; };
  /* Garis harga untuk panel halaman masuk. */
  const line = (w, h) => { const a = D.spec.XAUUSD.candles.map((c) => c.c), lo = Math.min(...a), hi = Math.max(...a); return a.map((v, i) => `${i ? "L" : "M"}${((i * w) / (a.length - 1)).toFixed(1)} ${(8 + (1 - (v - lo) / (hi - lo)) * (h - 16)).toFixed(1)}`).join(""); };
  return { go, start, remember, price, cards, publicCard, send, EXTRA, line };
})();
