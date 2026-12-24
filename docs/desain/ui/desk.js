/* Logika bersama untuk lima layar desktop: posisi, bot, profile, dialog, dan chat. Di aplikasi jadi, bagian ini diganti panggilan ke backend Nyxholm. */
window.NyxDesk = (() => {
  const D = window.NyxDemo, KEY = "nyx-desk", SAVE = ["pos", "bots", "paused", "killed", "profile", "pend", "sym", "ai", "n", "msgs"];
  const PROMPTS = ["Analisa XAUUSD", "Ringkas hari ini"], COMMANDS = D.COMMANDS;
  /* Keadaan ikut terbawa saat berpindah layar lewat menu, lalu kembali ke awal bila prototipe dibuka ulang. */
  const carried = () => { try { const v = JSON.parse(localStorage.getItem(KEY) || "null"); return v && Date.now() - v.at < 10000 ? v.state : {}; } catch { return {}; } };
  const init = (extra) => ({
    pos: D.positions(), bots: D.bots(), paused: {}, killed: false, profile: "r", pend: [], sym: "XAUUSD", ai: true, n: 1, scanning: false, sheet: null, toast: "", draft: "", busy: false,
    msgs: D.MSGS, ...carried(), ...extra
  });
  const NOTIFS = [["ai_autopilot", "15:18 WIB", "SL BTCUSD milik Trend Runner dipindah ke titik impas."], ["mm_hunter", "15:09 WIB", "Buy 0,02 lot XAUUSD di 4.478,95."], ["ai_autopilot", "14:08 WIB", "TP XAUUSD tersentuh, hasil +$27,00."], ["hyper_scalper", "13:51 WIB", "SL XAUUSD tersentuh, hasil -$4,10."]];

  const kit = (c) => {
    const N = window.NyxTrade, h = React.createElement, s = c.state, set = (o) => c.setState(o), sh = s.sheet, demo = s.profile === "d", ids = Object.keys(s.bots);
    const say = (toast) => { clearTimeout(c._t); c.setState({ toast }); c._t = setTimeout(() => c.setState({ toast: "" }), 2600); };
    const back = () => c.setState((q) => ({ sheet: q.sheet && q.sheet.back ? q.sheet.back : null }));
    const patch = (id, o) => c.setState((q) => ({ pos: q.pos.map((p) => (p.id === id ? { ...p, ...o } : p)) }));
    const find = (id) => s.pos.find((p) => p.id === id), side = (p) => (p.side === "buy" ? "Buy" : "Sell"), modeOf = (m) => (demo ? (m === "shadow" ? "shadow" : "demo_sim") : m || "live");
    const profile = D.profiles.find((p) => p.id === s.profile);
    const leave = () => { try { const state = {}; SAVE.forEach((k) => (state[k] = c.state[k])); localStorage.setItem(KEY, JSON.stringify({ at: Date.now(), state })); } catch {} };

    /* Posisi */
    const edit = (id) => { const p = find(id); set({ sheet: { kind: "edit", id, sl: p.sl, tp: p.tp } }); };
    const be = (id) => { const p = find(id); if (p.slKind === "sl_be") return say(`SL ${p.symbol} sudah di titik entry.`); patch(id, { sl: p.entry, slKind: "sl_be" }); say(`SL ${p.symbol} dipindah ke entry.`); };
    const close = (id) => set({ sheet: { kind: "close", id } }), shareOrder = (id) => set({ sheet: { kind: "share", data: D.shareOrder(find(id), demo ? "demo_sim" : null) } });
    const rows = s.pos.map((p) => ({ ...D.card(p), id: p.id, mode: modeOf(p.mode) }));
    const floating = s.pos.reduce((a, p) => a + D.pnlAt(p, D.spec[p.symbol].last), 0);

    /* Bot */
    const status = (id) => (!s.bots[id].enabled ? "OFF" : s.paused[id] ? "PAUSED" : D.stats[id].status);
    const change = (id, next, key) => {
      if (s.killed && key === "enabled" && next.enabled) return say("Kill switch aktif. Buka kunci trading dulu.");
      if (demo && key === "mode" && next.mode === "live") return say("Mode Live butuh profile akun Exness. Ganti profile dulu.");
      if (!demo && next.mode === "live" && (key === "mode" || (key === "enabled" && next.enabled))) return c.setState((q) => ({ sheet: { kind: "live", id, next, back: q.sheet } }));
      c.setState((q) => ({ bots: { ...q.bots, [id]: next }, paused: key === "enabled" ? { ...q.paused, [id]: false } : q.paused }));
    };
    const pause = (id) => () => { const p = !s.paused[id]; c.setState((q) => ({ paused: { ...q.paused, [id]: p } })); say(p ? `${D.names[id]} dijeda. Posisi terbuka tetap dikelola.` : `${D.names[id]} dilanjutkan.`); };
    const bots = ids.map((id) => { const b = s.bots[id], t = D.stats[id], st = status(id); return { id, mode: modeOf(b.mode), instruments: b.instruments || ["XAUUSD"], aiGuard: b.aiGuard, note: b.scanInterval ? `Scan ${b.scanInterval} dtk` : null, status: st, detail: st === "SCANNING" ? t.detail : null, enabled: b.enabled, pnl: t.pnl, tone: t.tone, open: t.open, trades: t.trades, win: t.win, toggle: (v) => change(id, { ...b, enabled: v }, "enabled"), settings: () => set({ sheet: { kind: "bot", id } }), pause: id === "ai_autopilot" ? null : pause(id), warning: id === "hyper_scalper" ? "Lot minimum XAUUSD butuh risiko $1,41 per trade. Batas Anda $0,50. Ubah batasnya di Nyxholm." : null }; });
    const panel = (id) => { const v = s.bots[id]; return { bot: id, value: demo && v.mode === "live" ? { ...v, mode: "demo_sim" } : v, onChange: (n, k) => change(id, n, k), onSave: () => { if (sh) set({ sheet: null }); say("Interval AI Autopilot tersimpan."); }, status: status(id), open: D.stats[id].open, ...D.period(id), monthSince: "1 Des 2026" }; };
    const active = ids.filter((i) => s.bots[i].enabled).length;

    /* AI */
    const send = (q) => D.chat(c, q, active);
    const scan = () => { set({ scanning: true }); clearTimeout(c._t3); c._t3 = setTimeout(() => { set({ scanning: false }); say("Analisa selesai. Rencana tidak berubah."); }, 1600); };
    const aiOf = (sym) => { const i = D.spec[sym], d = i.k < 0 ? -1 : 1, p = (x) => D.nf(i.last + x * i.k, i.digits === 5 ? 5 : 1), sides = d > 0 ? ["buy", "sell"] : ["sell", "buy"]; return {
      state: s.scanning ? "analyzing" : s.bots.ai_autopilot.enabled ? "monitoring" : "standby", countdown: s.bots.ai_autopilot.enabled && !s.scanning ? "00:42" : null, bias: i.trend.label, tone: i.trend.tone, conf: "72%", on: s.bots.ai_autopilot.enabled, toggle: (v) => change("ai_autopilot", { ...s.bots.ai_autopilot, enabled: v }, "enabled"), scan,
      text: `${sym} bertahan di ${d > 0 ? "atas" : "bawah"} EMA 20. AI menunggu uji ulang ${p(-4.15)} sebelum entry.`,
      plans: [{ side: sides[0], kind: "Uji ulang", priority: "Utama", status: "Menunggu", entry: p(-4.15), sl: p(-10.95), tp: p(12), rr: "2,4" }, { side: sides[1], kind: "Sapuan", priority: "Alternatif", status: "Menunggu", entry: p(9.85), sl: p(15.35), tp: p(-2.15), rr: "2,2" }] }; };

    const autopilot = (v) => change("ai_autopilot", { ...s.bots.ai_autopilot, enabled: v }, "enabled");
    const feed = (o) => h(D.LiveFeed, { msgs: s.msgs, on: s.bots.ai_autopilot.enabled, onToggle: autopilot, onSend: send, busy: s.busy, prompts: PROMPTS, commands: COMMANDS, order: "newest-last", ...o });

    /* Dialog */
    let box = null;
    const confirm = (o) => h(N.ConfirmSheet, { cancelLabel: "Batal", onCancel: back, ...o });
    if (sh && sh.kind === "live") box = confirm({ title: `Jalankan ${D.names[sh.id]} di mode live?`, body: "Bot akan mengirim order ke akun Exness tanpa bertanya lagi.", facts: [{ label: "Profile", value: profile.name }, { label: "Instrumen", value: sh.next.instruments.join(", ") || "Belum dipilih" }], acknowledge: "Saya paham order ini memakai uang sungguhan.", confirmLabel: "Jalankan live", onConfirm: () => { c.setState((q) => ({ bots: { ...q.bots, [sh.id]: sh.next }, sheet: sh.back })); say(`${D.names[sh.id]} memakai mode live.`); } });
    if (sh && sh.kind === "close") { const p = find(sh.id), v = D.card(p); box = confirm({ title: `Tutup posisi ${p.symbol}?`, body: `Order ditutup di harga pasar. Posisi ini dibuka oleh ${D.names[p.bot]}.`, facts: [{ label: "Posisi", value: `${side(p)} ${v.lot} lot` }, { label: "PnL sekarang", value: v.pnl }], confirmLabel: "Tutup posisi", cancelLabel: "Biarkan posisi", onConfirm: () => { c.setState((q) => ({ pos: q.pos.filter((x) => x.id !== p.id), sheet: null, focus: null })); say(`Posisi ${p.symbol} ditutup dengan ${v.pnl}.`); } }); }
    if (sh && sh.kind === "kill") box = s.killed
      ? confirm({ title: "Buka kunci trading?", body: "Bot tetap mati sampai Anda menyalakannya satu per satu.", confirmLabel: "Buka kunci", cancelLabel: "Tetap terkunci", danger: false, onConfirm: () => { set({ killed: false, sheet: null }); say("Trading dibuka. Semua bot masih mati."); } })
      : confirm({ title: "Hentikan semua bot?", body: "Keempat bot berhenti membuka posisi baru. Posisi yang terbuka tidak ditutup otomatis.", facts: [{ label: "Bot aktif", value: `${active} bot` }, { label: "Posisi terbuka", value: `${s.pos.length} posisi` }], confirmLabel: "Hentikan semua", cancelLabel: "Biarkan berjalan", onConfirm: () => { c.setState((q) => ({ killed: true, sheet: null, bots: Object.fromEntries(Object.entries(q.bots).map(([k, b]) => [k, { ...b, enabled: false }])) })); say("Kill switch aktif. Semua bot berhenti."); } });
    if (sh && sh.kind === "edit") {
      const p = find(sh.id), i = D.spec[p.symbol], f = (k) => (v) => set({ sheet: { ...sh, [k]: v } }), st = { max: 1e6, step: Math.abs(i.k) * 0.1, digits: i.digits }, hint = (x) => `Hasil bila tersentuh: ${D.usd(D.pnlAt(p, x))}`;
      box = h("section", { className: "nx-card", style: { gap: 16 } }, h("header", { className: "nx-row" }, h("h2", { className: "heading nx-grow" }, `Atur SL dan TP ${p.symbol}`), h(N.IconButton, { variant: "ghost", icon: "close", label: "Tutup panel", onClick: back })),
        h("div", { className: "nx-two" }, h(N.Stepper, { label: "Stop Loss", value: sh.sl, onChange: f("sl"), hint: hint(sh.sl), ...st }), h(N.Stepper, { label: "Take Profit", value: sh.tp, onChange: f("tp"), hint: hint(sh.tp), ...st })),
        h(N.Button, { size: "l", block: true, onClick: () => { const own = D.pnlAt(p, sh.sl); patch(p.id, { sl: sh.sl, tp: sh.tp, slKind: own > 0.05 ? "sl_plus" : own > -0.05 ? "sl_be" : "sl" }); set({ sheet: null }); say(`SL dan TP ${p.symbol} tersimpan.`); } }, "Simpan SL dan TP"));
    }
    if (sh && sh.kind === "bot") box = h(N.BotSettings, { ...panel(sh.id), onPause: sh.id === "ai_autopilot" ? null : pause(sh.id), onClose: back });
    if (sh && sh.kind === "share") box = h(N.ShareSheet, { key: sh.data ? "o" : "p", kind: sh.data ? "order" : "portfolio", data: sh.data, periods: D.sharePortfolio(demo), onClose: back, onNotice: say });
    if (sh && sh.kind === "notif") box = h("section", { className: "nx-card", style: { gap: 4 } }, h("header", { className: "nx-row" }, h("h2", { className: "heading nx-grow" }, "Notifikasi"), h(N.IconButton, { variant: "ghost", icon: "close", label: "Tutup panel", onClick: back })), NOTIFS.map(([bot, time, text], i) => h("div", { key: i, style: { display: "grid", gap: 2, padding: "10px 0", borderTop: "1px solid var(--line)" } }, h("div", { className: "nx-row" }, h("span", { className: "nx-grow" }, h(N.BotBadge, { bot })), h("span", { className: "caption nx-muted" }, time)), h("span", { className: "body" }, text))));
    const dialog = box ? h("div", { className: "nx-modal", tabIndex: -1, ref: (el) => { if (el && !el.contains(document.activeElement)) el.focus({ preventScroll: true }); }, onKeyDown: (e) => { if (e.key === "Escape") { e.stopPropagation(); back(); } } }, h("div", { className: "nx-modal-scrim", onClick: back }), h("div", { className: `nx-modal-box${sh.kind === "share" ? " is-share" : ""}` }, box)) : null;

    const hudOf = (sym) => { const q = aiOf(sym); return h(D.LiveHud, { cycle: 248, bias: q.bias, biasTone: q.tone, confidence: q.conf, summary: q.text, on: q.on, onToggle: q.toggle }); };

    /* Layar tablet: potret bawaan, lanskap lewat prop land. */
    const land = (c.props.land === true || window.NYX_LAND === true), T = land ? "TL" : "T", go = Object.fromEntries(["Beranda", "Pasar", "Terminal", "Bot", "AI"].map((x) => [x, `${T}${x}.dc.html`]));

    return {
      land, port: !land, go, W: land ? "1194px" : "834px", H: land ? "834px" : "1194px", dir: land ? "is-land" : "is-port",
      liveHud: hudOf(s.sym), hudOf, feed, chrome: s.full ? "none" : "flex", demo, say, set, leave, edit, be, close, shareOrder, rows, floating: D.usd(floating), running: s.pos.length, find, bots, change, panel, pause, status, modeOf, aiOf, dialog, toast: s.toast, noRows: !s.pos.length,
      profiles: D.profiles, profile: s.profile, profileName: profile.name, setProfile: (id) => { if (id === "s") return say("Exness Standard gagal terhubung. Periksa akunnya di Nyxholm."); set({ profile: id }); say(`Profile aktif: ${D.profiles.find((q) => q.id === id).name}.`); },
      openNotif: () => set({ sheet: { kind: "notif" } }), sharePortfolio: () => set({ sheet: { kind: "share" } }), kill: () => set({ sheet: { kind: "kill" } }), killed: s.killed, killIcon: s.killed ? "lock" : "halt", killLabel: s.killed ? "Buka kunci trading" : "Hentikan semua bot", killText: s.killed ? "Terkunci" : "Stop bot",
      sym: s.sym, setSym: (sym) => { set({ sym, focus: null }); }, goSym: (sym) => { c.state.sym = sym; leave(); }, tabs: D.ALL.map((k) => { const i = D.spec[k]; return { symbol: k, price: D.nf(i.last, i.digits), change: i.change, tone: i.tone }; }),
      activeText: s.killed ? "Kill switch aktif" : `${active} dari 4 bot aktif`, risk: [{ label: "Rugi harian", used: "$12,80", limit: "$50,00", pct: 26 }, { label: "Slot posisi", used: String(s.pos.length), limit: "4", pct: s.pos.length * 25 }, { label: "Risiko gabungan XAUUSD", used: "$15,50", limit: "$20,00", pct: 78 }],
      messages: s.msgs, draft: s.draft, setDraft: (draft) => set({ draft }), send, busy: s.busy, prompts: PROMPTS, commands: COMMANDS
    };
  };
  const stop = (c) => [c._t, c.t4, c._t3].forEach(clearTimeout);
  return { init, kit, stop };
})();
