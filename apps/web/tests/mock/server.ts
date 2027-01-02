/**
 * Mock API Nyxholm untuk test dan pengembangan UI. Tidak pernah ikut build aplikasi.
 *
 *   pnpm mock                                     http://127.0.0.1:4401
 *   NYX_GATEWAY_URL=http://127.0.0.1:4401 pnpm dev
 *
 * Skenario diganti dengan POST /__mock/scenario {"name": "..."}:
 *   normal, basi (harga berhenti), putus (WebSocket diputus), ditolak (risk guard menolak order),
 *   sesi-habis (semua 401), hilang (order diproses tetapi jawabannya tidak sampai),
 *   batas (429 dari Exness), requote (202 dengan isi penolakan broker),
 *   belum-masuk (cookie sesi tidak ada; login dengan password contoh berhasil).
 * Password contoh: "password-contoh". Kode WhatsApp contoh: "123456". Role dan izin pengguna yang masuk diubah lewat POST /__mock/user {...}.
 */
import { randomUUID } from "node:crypto";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { fileURLToPath } from "node:url";
import { WebSocketServer, type WebSocket } from "ws";
import * as sample from "./data.ts";
import { journal, readJournal } from "./journal.ts";
import type { HermesProfile, WaConnection, WaSession } from "../../src/lib/api/connections.ts";
import type { SystemHealth } from "../../src/lib/api/health.ts";
import type { DeviceSession, ManagedUser, Me, UserTrading } from "../../src/lib/api/auth.ts";
import type { BotConfig, BotConfigPatch, BotDefinition, BotRunMode, BotSummary, CustomBot, ReplayView, SignalReportView } from "../../src/lib/api/types/bots.ts";
import type { TradingWsMessage } from "../../src/lib/api/types/market.ts";
import type { AlarmsView, InstrumentConditions, TradingMode, TradingPosition, TradingRiskLimitsUpdate, TradingStatus, TradingTimeframe } from "../../src/lib/api/types/trading.ts";

export const SCENARIOS = [
  "normal",
  "basi",
  "putus",
  "ditolak",
  "sesi-habis",
  "hilang",
  "batas",
  "requote",
  "belum-masuk",
] as const;
export type Scenario = (typeof SCENARIOS)[number];

class Problem extends Error {
  /* Node hanya membuang tipe, jadi parameter property tidak bisa dipakai di sini. */
  readonly status: number;
  readonly code: string;
  readonly retryAfter: number | undefined;
  readonly extra: object;
  constructor(status: number, code: string, title: string, retryAfter?: number, extra: object = {}) {
    super(title);
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
    this.extra = extra;
  }
}
type Body = Record<string, unknown>;
interface Call {
  method: string;
  path: string;
  query: string;
  key: string | undefined;
  body: Body;
}

/** Seperti gateway asli: `botId` dan `botName` dari engine dibuang, dan hanya asalnya yang diteruskan. */
function asGateway<T extends { botId?: string | null; botName?: string | null }>(item: T, field = "origin") {
  const { botId, botName: _, ...rest } = item;
  const origin = !botId ? null : botId === "ai_autopilot" ? "AI_AUTOPILOT" : botId === "manual" ? "MANUAL" : "PYTHON_BOT";
  return { ...rest, [field]: origin };
}
const PASSWORD = "password-contoh";
/** Kode password yang selalu diterima mock. */
export const CODE = "123456";
const ADMIN: Me = {
  id: "u-admin",
  email: "pemilik@example.com",
  name: "Pemilik",
  phone: "•••••••7890",
  role: "admin",
  bots: ["mm_hunter", "trend_runner", "custom"],
  tradingReady: true,
};
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();
const sessions = (): DeviceSession[] => [
  { id: "s-1", deviceLabel: "Chrome di Windows", ip: "192.0.2.10", country: "ID", createdAt: ago(3000), lastSeenAt: ago(0), current: true },
  { id: "s-2", deviceLabel: "Safari di iPhone", ip: "192.0.2.44", country: "ID", createdAt: ago(9000), lastSeenAt: ago(95), current: false },
  { id: "s-3", deviceLabel: "Firefox di Linux", createdAt: ago(20_000), lastSeenAt: ago(4300), current: false },
];
const users = (): ManagedUser[] => [
  { id: ADMIN.id, email: ADMIN.email, name: ADMIN.name, role: "admin", active: true, bots: [], createdAt: ago(90_000), lastSeenAt: ago(1) },
  { id: "u-2", email: "teman@example.com", name: "Teman Satu", role: "user", active: true, bots: ["mm_hunter"], createdAt: ago(40_000), lastSeenAt: ago(600) },
  { id: "u-3", email: "teman.kedua.dengan.alamat.panjang@example.com", name: "Teman Dua", role: "user", active: false, bots: [], createdAt: ago(30_000) },
];
const health = (): SystemHealth => ({
  version: "sha-uji",
  build: "",
  database: { bytes: 48 * 1024 ** 2 },
  supervisorReporting: true,
  memoryAvailableBytes: 1.4 * 1024 ** 3,
  maxEngineBytes: 512 * 1024 ** 2,
  engines: [
    { userName: "Pemilik", accountAlias: "Utama", state: "running", rssBytes: 182 * 1024 ** 2, restarts: 0, uptimeSeconds: 183_600, feed: { status: "connected", reconnects: 3, priceAgeSeconds: 0 } },
    { userName: "Teman Satu", accountAlias: "Akun demo dengan nama yang panjang", state: "starting", rssBytes: 0, restarts: 4, uptimeSeconds: 0, feed: null },
  ],
  backup: { finishedAt: new Date(Date.now() - 8 * 3_600_000).toISOString(), bytes: 3.2 * 1024 ** 2 },
});
const trading = (): UserTrading[] => [
  {
    userId: "u-2",
    engineState: "running",
    engineMemoryBytes: 100_491_264,
    engineRestarts: 1,
    accountAlias: "Exness Teman",
    accountMode: "demo",
    currency: "USC",
    balance: "70000.00",
    equity: "69940.00",
    floatingPnl: "-60.00",
    realizedPnlToday: "260.00",
    openPositionsCount: 1,
  },
  {
    userId: "u-3",
    engineState: "no_memory",
    engineMemoryBytes: 0,
    engineRestarts: 0,
    accountAlias: "Exness Teman Dua",
    accountMode: "real",
    currency: null,
    balance: null,
    equity: null,
    floatingPnl: null,
    realizedPnlToday: null,
    openPositionsCount: null,
  },
];
/** Kunci yang diterima OpenWA dan Hermes contoh. */
export const CONNECTION_KEY = "kunci-contoh";
const KINDS = ["execution", "ratchet", "audit_cooldown", "system_health", "alarm", "daily_report"];
/** Seperti aturan akses di gateway: rute berbiaya AI dan pengelolaan pengguna hanya untuk admin. */
const ADMIN_ONLY = /^\/(users|system|wa|hermes|trading\/(autopilot|chat|ai|ai-router|events\/settings)|trading\/python-bots\/[^/]+\/ai-autopilot)(\/|$)/;
const setting = (hours: string[] = []): BotConfig => ({ risk: sample.botRisk(), filters: sample.botFilters(hours) });
const fresh = () => ({
  scenario: "normal" as Scenario,
  mode: "real" as TradingMode,
  instrument: "XAUUSD" as sample.Sym,
  /** Menolak ganti instrumen, untuk mock yang dipakai banyak test sekaligus. */
  pinned: false,
  halt: false,
  price: sample.MARKET.XAUUSD.last,
  observedAt: Date.now(),
  positions: sample.positions(),
  orders: sample.orders(),
  history: sample.history(),
  journal: journal(),
  bots: sample.bots(),
  autopilot: sample.autopilot(),
  accounts: sample.accounts(),
  limits: sample.riskLimits(),
  botConfig: { mm_hunter: setting(), trend_runner: setting() } as Record<string, BotConfig>,
  custom: [] as CustomBot[],
  notify: { enabled: false, number: "", categories: [...KINDS] as string[], updatedAt: 0 },
  wa: { connected: false } as WaConnection,
  waSessions: [
    { id: "main", name: "Nomor meja", phone: "6281234567890", status: "connected" },
    { id: "cadangan", name: "Cadangan", status: "qr" },
  ] as WaSession[],
  hermes: [] as HermesProfile[],
  hermesUsed: "",
  /** Kunci profil yang tersimpan ditolak Hermes. */
  badHermes: false,
  /** Kunci terakhir yang dikirim ditolak Exness. */
  badKey: false,
  /** Pengguna yang sedang masuk. */
  user: { ...ADMIN } as Me,
  password: PASSWORD,
  exness: sample.exnessAccount(),
  alarms: { items: [], marginLevelPct: 150 } as AlarmsView,
  /** Isi `higherMarginPeriods` di syarat instrumen. */
  highMargin: [] as InstrumentConditions["higherMarginPeriods"],
  /** Uji data lampau. Setiap pembacaan memajukan kemajuannya. */
  replay: { running: null, result: null, error: null, history: [], limitations: sample.LIMITATIONS } as ReplayView,
  report: { running: null, error: null, reports: [], limitations: sample.LIMITATIONS } as SignalReportView,
  /** Setiap pembacaan uji menambah kemajuan sebesar ini. */
  replayStep: 0.5,
  sessions: sessions(),
  users: users(),
  /** Ringkasan akun Exness milik pengguna lain. */
  trading: trading(),
  health: health(),
  tickets: new Set<string>(),
  answers: new Map<string, { status: number; body: unknown }>(),
  calls: [] as Call[],
});

export type State = ReturnType<typeof fresh>;

export interface MockServer {
  url: string;
  calls: () => Call[];
  scenario: (name: Scenario) => void;
  /** Ubah keadaan server langsung, misalnya mode akun atau posisi awal. */
  edit: (change: (s: State) => void) => void;
  reset: () => void;
  close: () => Promise<void>;
}

export async function startMock(port = 0): Promise<MockServer> {
  let s = fresh();
  const sockets = new Set<WebSocket>();
  const wss = new WebSocketServer({ noServer: true });

  const maxAge = sample.riskLimits().maxQuoteAgeMs;
  const quote = () => sample.quote(s.instrument, s.price, s.observedAt, maxAge);
  const account = () => ({ ...sample.account(), mode: s.mode, openPositionsCount: s.positions.length });
  const status = (): TradingStatus => ({
    mode: s.mode,
    instrument: s.instrument,
    supportedInstruments: [...sample.SYMBOLS],
    exnessConnected: true,
    marketFeedSource: "simulated_fallback",
    realAccountConfigured: s.mode === "real",
    autopilotPhase: s.autopilot.phase,
    haltActive: s.halt,
    haltReason: s.halt ? "Kill switch" : null,
    quote: quote(),
    marketHours: {
      instrument: s.instrument,
      isOpen: true,
      is24x7: s.instrument === "BTCUSD" || s.instrument === "ETHUSD",
      status: "open",
    },
  });
  const push = (m: TradingWsMessage) => sockets.forEach((w) => w.send(JSON.stringify(m)));
  const ack = (over: Body = {}) => ({ operationId: randomUUID(), status: "confirmed", mode: s.mode, ...over });
  const needAccount = () => {
    if (s.mode === "none") throw new Problem(409, "no_exness_account", "Belum ada akun Exness yang terhubung.");
  };
  const guard = () => {
    needAccount();
    if (s.halt) throw new Problem(422, "risk_guard_blocked", "HALT_ACTIVE:Kill switch");
    if (s.scenario === "ditolak")
      throw new Problem(422, "risk_guard_blocked", "ENTRY_STOP_RISK_EXCEEDS_BUDGET:$15.50>$10.00; SPREAD_TOO_WIDE:0.42>0.35");
  };
  const bot = (id: string): BotSummary => {
    const b = s.bots.find((x) => x.botId === id);
    if (!b) throw new Problem(404, "bot_not_found", "Bot tidak ditemukan");
    return b;
  };
  const needLive = (mode: unknown, body: Body) => {
    if (mode === "live" && body["confirmLive"] !== true)
      throw new Problem(409, "live_confirmation_required", "Mode live membutuhkan konfirmasi");
  };

  const mayUse = (id: string) => s.user.role === "admin" || (s.user.bots as string[]).includes(id.startsWith("custom_") ? "custom" : id);
  const checkPassword = (v: unknown) => {
    const n = [...String(v ?? "")].length;
    if (n < 12 || n > 128) throw new Problem(422, "password_length", "Password harus 12 sampai 128 karakter.");
  };
  const checkPhone = (v: unknown) => {
    if (!/^\+?\d{8,15}$/.test(String(v ?? "").replace(/[\s()-]/g, ""))) throw new Problem(422, "invalid_phone", "Nomor WhatsApp tidak valid.");
  };
  const customList = () => ({ items: s.custom, maxBots: 5, maxActive: 2, activeCount: s.bots.filter((b) => b.custom && b.enabled).length });
  /** Pemeriksaan sungguhan ada di engine. Di sini cukup untuk menjalankan layarnya. */
  const readBot = (text: unknown): BotDefinition => {
    let d: BotDefinition;
    try {
      d = JSON.parse(String(text)) as BotDefinition;
    } catch {
      d = {};
    }
    const errors = ["nama", "stopLoss"].flatMap((k) => (d[k] ? [] : [{ path: k, message: "wajib diisi" }]));
    if (errors.length)
      throw new Problem(422, "invalid_definition", "Aturan bot belum bisa dipakai", undefined, { errors, fixText: "Perbaiki JSON ini: nama dan stopLoss wajib diisi." });
    return d;
  };
  const journalTrade = (id: string | undefined) => {
    const t = s.journal.trades.find((x) => x.positionId === id);
    if (!t) throw new Problem(404, "trade_not_found", "Trade ini tidak ada di jurnal akun ini");
    return t;
  };
  const custom = (id: string | undefined) => {
    const b = s.custom.find((x) => x.botId === id);
    if (!b) throw new Problem(404, "bot_not_found", "Bot tidak ditemukan");
    if (bot(b.botId).enabled) throw new Problem(409, "bot_running", "Matikan bot ini dulu");
    return b;
  };
  /** Ditolak sebelum sampai ke engine, sama seperti di gateway. */
  const access = (path: string) => {
    if (path.startsWith("/auth/") || path.startsWith("/public/")) return;
    if (s.user.role !== "admin" && ADMIN_ONLY.test(path)) throw new Problem(403, "forbidden", "Fitur ini hanya untuk admin.");
    if (path.startsWith("/trading/") && !path.startsWith("/trading/accounts") && !s.user.tradingReady)
      throw new Problem(409, "no_exness_account", "Akun trading belum disiapkan.");
    const id = /^\/trading\/python-bots\/(mm_hunter|trend_runner|custom(?:_\w+)?)(\/|$)/.exec(path)?.[1];
    /* Backtest menjadi sumber Rekomendasi Entry, yang terbuka untuk semua pengguna. */
    if (id && !path.endsWith("/backtest") && !mayUse(id))
      throw new Problem(403, "bot_not_allowed", id === "custom" ? "Impor bot belum diizinkan untuk akun Anda." : "Bot ini belum diizinkan untuk akun Anda.");
  };

  function route(method: string, path: string, q: URLSearchParams, body: Body): unknown {
    const [, area = "", ...p] = path.split("/");
    const is = (m: string, pattern: string) => {
      const want = pattern.split("/");
      if (!pattern) return method === m && !p.length;
      return method === m && want.length === p.length && want.every((w, i) => w === "*" || w === p[i]);
    };
    if (area === "auth") {
      const out = s.scenario === "belum-masuk";
      const tokens = () => ({
        accessToken: randomUUID(),
        expiresAt: new Date(Date.now() + 600_000).toISOString(),
        user: s.user,
      });
      if (is("POST", "refresh")) {
        if (out) throw new Problem(401, "unauthenticated", "Authentication required");
        return tokens();
      }
      if (is("POST", "login")) {
        if (String(body["email"]).toLowerCase() !== s.user.email || body["password"] !== s.password)
          throw new Problem(401, "invalid_credentials", "Email atau password salah.");
        scenario("normal");
        return tokens();
      }
      if (is("POST", "register")) {
        const email = String(body["email"]).trim().toLowerCase();
        checkPassword(body["password"]);
        checkPhone(body["phone"]);
        if (s.users.some((u) => u.email === email)) throw new Problem(409, "email_taken", "Email ini sudah dipakai.");
        /* Pengguna pertama menjadi admin. */
        const role = s.users.length ? "user" : "admin";
        s.user = { ...ADMIN, id: randomUUID(), email, name: String(body["name"]), phone: "•••••••" + String(body["phone"]).slice(-4), role, bots: [], tradingReady: false };
        s.password = String(body["password"]);
        s.accounts = [];
        s.mode = "none";
        scenario("normal");
        return tokens();
      }
      if (is("POST", "password/code")) return;
      if (is("POST", "password/reset")) {
        if (body["code"] !== CODE) throw new Problem(422, "wrong_code", "Kode salah atau sudah tidak berlaku.");
        checkPassword(body["newPassword"]);
        return void (s.password = String(body["newPassword"]));
      }
      if (is("PUT", "phone")) {
        if (body["currentPassword"] !== s.password) throw new Problem(422, "wrong_password", "Password sekarang salah.");
        checkPhone(body["phone"]);
        s.user = { ...s.user, phone: "•••••••" + String(body["phone"]).slice(-4) };
        return s.user;
      }
      if (is("POST", "logout")) return scenario("belum-masuk");
      if (is("GET", "sessions")) return { items: s.sessions };
      if (is("DELETE", "sessions")) return void (s.sessions = s.sessions.filter((x) => x.current));
      if (is("DELETE", "sessions/*")) return void (s.sessions = s.sessions.filter((x) => x.id !== p[1]));
      if (is("PUT", "password")) {
        if ("code" in body && body["code"] !== CODE) throw new Problem(422, "wrong_code", "Kode salah atau sudah tidak berlaku.");
        if (!("code" in body) && body["currentPassword"] !== s.password)
          throw new Problem(422, "wrong_password", "Password sekarang salah.");
        checkPassword(body["newPassword"]);
        s.password = String(body["newPassword"]);
        return void (s.sessions = s.sessions.filter((x) => x.current));
      }
    }
    if (area === "users") {
      if (is("GET", "")) return { items: s.users };
      if (is("POST", "")) {
        const email = String(body["email"]).trim().toLowerCase();
        if (!/^[^@\s]+@[^@\s]+$/.test(email)) throw new Problem(422, "invalid_email", "Alamat email tidak valid.");
        checkPassword(body["password"]);
        if (s.users.some((u) => u.email === email)) throw new Problem(409, "email_taken", "Email ini sudah dipakai.");
        const made: ManagedUser = {
          id: randomUUID(),
          email,
          name: String(body["name"] || email),
          role: "user",
          active: true,
          bots: body["bots"] as ManagedUser["bots"],
          createdAt: new Date().toISOString(),
        };
        s.users = [...s.users, made];
        return made;
      }
      if (is("GET", "trading")) return { items: s.trading, serverMemoryAvailableBytes: 3_328_599_654 };
      const u = s.users.find((x) => x.id === p[0]);
      if (!u) throw new Problem(404, "not_found", "Pengguna tidak ditemukan");
      if (method === "GET" && p[1] === "trading") {
        const t = s.trading.find((x) => x.userId === u.id);
        if (!t) throw new Problem(409, "no_exness_account", "Pengguna ini belum punya akun Exness.");
        const what = p.slice(2).join("/");
        const btc = s.positions.filter((x) => x.instrument === "BTCUSD").map((x) => asGateway(x));
        if (what === "account") return { ...sample.account(), ...t, accountUnitsPerUsd: "100" };
        if (what === "positions") return { mode: "real", items: btc };
        if (what === "orders") return { mode: "real", items: [] };
        if (what === "history") return { mode: "real", items: s.history.map((h) => asGateway(h, "positionOrigin")), nextCursor: null };
        if (what === "python-bots")
          return { engineMode: "real", activeInstrument: "BTCUSD", killSwitchActive: false, items: s.bots.filter((b) => (u.bots as string[]).includes(b.custom ? "custom" : b.botId)) };
        if (what === "python-bots/custom") return customList();
        if (what === "journal") return readJournal(s.journal, q);
        if (p[2] === "journal") return journalTrade(p[3]);
        if (what === "python-bots/trades") return { items: sample.botTrades(), nextCursor: null, count: sample.botTrades().length };
        if (what === "python-bots/chart-activity") return sample.chartActivity("BTCUSD", s.positions);
        throw new Problem(404, "not_found", "Not Found");
      }
      if (u.role === "admin") throw new Problem(403, "admin_managed_on_server", "Admin dikelola lewat perintah di server.");
      if (is("PATCH", "*")) {
        Object.assign(u, body);
        if (!u.active) delete u.lastSeenAt;
        return u;
      }
      if (is("PUT", "*/password")) {
        checkPassword(body["password"]);
        return void delete u.lastSeenAt;
      }
      if (is("DELETE", "*")) {
        const open = s.trading.find((t) => t.userId === u.id)?.openPositionsCount;
        if (open && q.get("openPositions") !== "keep")
          throw new Problem(409, "user_has_positions", `Pengguna ini masih punya ${open} posisi terbuka di Exness.`);
        s.users = s.users.filter((x) => x !== u);
        return;
      }
    }
    if (area === "system" && is("GET", "health")) return s.health;
    if (area === "wa") {
      const key = () => {
        if (!/^https:\/\//.test(String(body["url"])) && !body["allowPrivate"]) throw new Problem(400, "bad_request", "Bad Request");
        if (body["apiKey"] !== CONNECTION_KEY) throw new Problem(400, "whatsapp_key_rejected", "OpenWA did not accept this API key");
      };
      if (is("GET", "connection")) return s.wa;
      if (is("PUT", "connection")) {
        key();
        return (s.wa = { connected: true, url: String(body["url"]), allowPrivate: !!body["allowPrivate"], session: "" });
      }
      if (is("DELETE", "connection")) return void (s.wa = { connected: false });
      if (is("POST", "connection/test")) return { version: "0.10.6" };
      if (is("GET", "sessions")) return { items: s.waSessions };
      if (is("PUT", "session")) return (s.wa = { ...s.wa, session: String(body["session"]) });
    }
    if (area === "hermes") {
      const probe = (k: unknown) =>
        k === CONNECTION_KEY
          ? { ok: true, model: "hermes-agent", models: ["hermes-agent", "hermes-lite"] }
          : { ok: false, error: "Hermes Agent rejected the API key; check that the key belongs to the selected profile" };
      if (is("GET", "profiles")) return { items: s.hermes };
      if (is("POST", "test")) return probe(body["apiKey"]);
      if (is("POST", "profiles") || is("PUT", "profiles/*")) {
        const { apiKey: _, ...rest } = body;
        const old = s.hermes.find((x) => x.id === p[1]);
        const made = { ...old, ...rest, id: old?.id ?? `h-${s.hermes.length + 1}`, isDefault: old?.isDefault ?? !s.hermes.length } as HermesProfile;
        s.hermes = old ? s.hermes.map((x) => (x === old ? made : x)) : [...s.hermes, made];
        return made;
      }
      if (is("DELETE", "profiles/*")) return void (s.hermes = s.hermes.filter((x) => x.id !== p[1]));
      if (is("POST", "profiles/*/test")) return probe(s.badHermes ? "" : CONNECTION_KEY);
    }
    if (area === "public" && is("GET", "trading/chart")) {
      const want = q.get("instrument");
      if (want && !sample.isSym(want)) throw new Problem(400, "bad_instrument", "Instrumen tidak didukung");
      const sym = sample.isSym(want) ? want : s.instrument;
      const { source: _, ...chart } = sample.candles(
        sym,
        (q.get("timeframe") ?? "M5") as TradingTimeframe,
        Number(q.get("count") ?? 300),
      );
      const activity = sample.publicActivity(sym, s.positions, sym === s.instrument);
      return {
        ...chart,
        activity,
        recommendation: sample.publicSignal(sym),
        ...(sym === "BTCUSD" || sym === "ETHUSD" ? { whaleWalls: sample.orderBook(sym).whaleWalls ?? [] } : {}),
        quote: sym === s.instrument ? quote() : sample.quote(sym, sample.MARKET[sym].last, Date.now(), maxAge),
      };
    }
    if (area === "public" && is("GET", "trading/board")) return sample.publicBoard(s.instrument, s.positions);
    if (area === "trading") {
      if (is("GET", "status")) return status();
      if (is("GET", "account")) {
        needAccount();
        return account();
      }
      if (is("GET", "positions")) return { mode: s.mode, items: s.positions.map((x) => asGateway({ ...x, mode: s.mode })) };
      if (is("GET", "orders")) return { mode: s.mode, items: s.orders };
      if (is("GET", "history"))
        return {
          mode: s.mode,
          items: s.history.slice(0, Number(q.get("limit") ?? 50)).map((h) => asGateway({ ...h, mode: s.mode }, "positionOrigin")),
          nextCursor: null,
        };
      if (is("GET", "candles"))
        return sample.candles(s.instrument, (q.get("timeframe") ?? "M5") as TradingTimeframe, Number(q.get("count") ?? 200));
      if (is("GET", "risk-limits")) return { ...s.limits, activeInstrument: s.instrument };
      if (is("GET", "accounts")) return { accounts: s.accounts, envAccount: null };
      if (p[0] === "notifications") {
        const kinds = s.user.role === "admin" ? KINDS : KINDS.slice(0, 5);
        const config = () => ({
          config: {
            ...s.notify,
            numbers: s.notify.number ? [s.notify.number] : [],
            categories: s.notify.categories.filter((k) => kinds.includes(k)),
          },
          available: kinds,
          ready: s.wa.connected && !!s.wa.session,
        });
        if (is("GET", "notifications/config")) return config();
        if (is("PUT", "notifications/config")) {
          const rawList = Array.isArray(body["numbers"])
            ? (body["numbers"] as unknown[]).map((x) => String(x))
            : body["number"]
              ? [String(body["number"])]
              : [];
          const normalized = rawList
            .map((x) => x.replace(/[\s+()-]/g, "").replace(/^0/, "62"))
            .filter(Boolean);
          if (normalized.some((d) => !/^\d{8,15}$/.test(d)) || (body["enabled"] && normalized.length === 0))
            throw new Problem(400, "invalid_notification_settings", "invalid notification settings");
          s.notify = {
            enabled: !!body["enabled"],
            number: normalized[0] ?? "",
            categories: body["categories"] as string[],
            updatedAt: Date.now(),
          };
          return {
            config: {
              ...s.notify,
              numbers: normalized,
              categories: s.notify.categories.filter((k) => kinds.includes(k)),
            },
            available: kinds,
            ready: s.wa.connected && !!s.wa.session,
          };
        }
        if (is("POST", "notifications/test")) {
          if (!config().ready) throw new Problem(409, "whatsapp_not_connected", "WhatsApp is not connected");
          return { ok: true, sentCount: s.notify.number ? 1 : 0, failedCount: 0 };
        }
      }
      if (p[0] === "ai") {
        if (is("PUT", "ai/config")) s.hermesUsed = String(body["hermesProfileId"]);
        return { config: { mode: "hermes", hermesProfileId: s.hermesUsed }, activeSummary: "", ready: s.hermes.length > 0 };
      }
      if (is("GET", "events")) return { events: sample.events(), nextCursor: "" };
      if (is("GET", "orderbook")) return sample.orderBook(s.instrument);
      if (is("GET", "python-bots/coordination/exposure")) return sample.exposure();
      if (is("GET", "autopilot/state")) return s.autopilot;
      if (is("GET", "python-bots"))
        return { engineMode: s.mode, activeInstrument: s.instrument, killSwitchActive: s.halt, items: s.bots.filter((b) => mayUse(b.botId)) };
      if (is("GET", "python-bots/instruments/specs")) return { accountProfile: "raw_spread", items: sample.specs() };
      if (is("GET", "python-bots/trades"))
        return { items: sample.botTrades(), nextCursor: null, count: sample.botTrades().length };
      if (is("POST", "python-bots/*/backtest") && sample.isSym(String(body["instrument"])))
        return sample.backtest(p[1]!, String(body["instrument"]) as sample.Sym);
      if (is("GET", "python-bots/custom")) return customList();
      if (is("GET", "python-bots/custom/guide")) return { text: "# Panduan membuat bot trading Nyxholm Desk", examples: [sample.EXAMPLE] };
      if (is("POST", "python-bots/custom/check")) {
        const definition = readBot(body["text"]);
        return { name: definition["nama"], note: definition["keterangan"] ?? "", definition, summary: sample.EXAMPLE_SUMMARY };
      }
      if (is("POST", "python-bots/custom")) {
        const definition = readBot(body["text"]);
        const old = body["replaceBotId"] ? custom(String(body["replaceBotId"])) : null;
        if (!old && s.custom.length >= 5) throw new Problem(409, "custom_bot_limit", "Maksimal 5 bot impor");
        const made = sample.customBot(definition, old?.botId.slice(7));
        s.custom = [...s.custom.filter((x) => x !== old), made];
        const hours = ["Mon-Fri 14:00-23:00"];
        s.botConfig[made.botId] = { ...setting(hours), ...(old ? { risk: s.botConfig[old.botId]!.risk } : {}) };
        const row = sample.bot(made.botId, { botName: made.botName, custom: true, enabled: false, status: "OFF", activeHoursWib: hours });
        s.bots = [...s.bots.filter((x) => x.botId !== made.botId), row];
        return row;
      }
      if (is("DELETE", "python-bots/custom/*")) {
        const b = custom(p[2]);
        s.custom = s.custom.filter((x) => x !== b);
        s.bots = s.bots.filter((x) => x.botId !== b.botId);
        return { deleted: b.botId };
      }
      if (is("GET", "python-bots/*") && s.botConfig[p[1]!]) return { botId: p[1], activeConfig: s.botConfig[p[1]!] };
      if (is("PUT", "risk-limits")) {
        const { activeInstrument, maxLotPerTrade, maxTotalLots, ...rest } = body as TradingRiskLimitsUpdate;
        s.limits = { ...s.limits, ...rest, ...(rest.maxRiskPerTradeUsd === "" ? { maxRiskPerTradeUsd: null } : {}) };
        const sym = activeInstrument ?? s.instrument;
        if (maxLotPerTrade && maxTotalLots)
          s.limits.instruments = { ...s.limits.instruments, [sym]: { ...s.limits.instruments![sym]!, maxLotPerTrade, maxTotalLots } };
        return s.limits;
      }
      if (is("GET", "python-bots/audit")) {
        const id = q.get("botId");
        return { items: sample.audit().filter((a) => !id || a.botId === id) };
      }
      if (is("GET", "python-bots/chart-activity") || is("GET", "python-bots/watch-chart")) {
        const sym = q.get("instrument");
        if (!sample.isSym(sym)) throw new Problem(422, "invalid_instrument", "Instrumen tidak didukung");
        if (p[1] === "chart-activity") return sample.chartActivity(sym, s.positions);
        const timeframe = (q.get("timeframe") ?? "M5") as TradingTimeframe;
        const { half, last } = sample.MARKET[sym];
        return {
          instrument: sym,
          timeframe,
          active: sym === s.instrument,
          available: true,
          reason: null,
          bars: sample
            .bars(sym, timeframe, Number(q.get("count") ?? 120))
            .map(({ time, open, high, low, close }) => ({ time, open, high, low, close })),
          quote: { bid: last - half, ask: last + half, at: Date.now() / 1000 },
        };
      }

      if (is("POST", "ws-ticket")) {
        if (s.scenario === "putus") throw new Problem(502, "trading_unavailable", "Trading engine is unavailable");
        const ticket = randomUUID();
        s.tickets.add(ticket);
        return { ticket, expiresAt: new Date(Date.now() + 30_000).toISOString() };
      }
      if (is("PUT", "instrument")) {
        if (!sample.isSym(body["instrument"])) throw new Problem(422, "invalid_instrument", "Instrumen tidak didukung");
        if (s.pinned) throw new Problem(503, "engine_unavailable", "Instrumen tetap di mock bersama");
        s.instrument = body["instrument"];
        s.price = sample.MARKET[s.instrument].last;
        return status();
      }
      if (is("POST", "positions")) {
        guard();
        const id = String(6000 + s.calls.length);
        const pos: TradingPosition = {
          ...sample.positions()[0]!,
          id,
          mode: s.mode,
          instrument: s.instrument,
          side: body["side"] as "buy" | "sell",
          volume: String(body["volume"]),
          openPrice: body["side"] === "buy" ? quote().ask : quote().bid,
          currentPrice: body["side"] === "buy" ? quote().bid : quote().ask,
          stopLoss: (body["stopLoss"] as string | undefined) ?? null,
          takeProfit: (body["takeProfit"] as string | undefined) ?? null,
          floatingPnl: "0.00",
          sltpOrderId: body["stopLoss"] || body["takeProfit"] ? `sltp-${id}` : null,
          openedAt: new Date().toISOString(),
          origin: "MANUAL",
          botId: "manual",
          botName: "Manual",
        };
        s.positions = [...s.positions, pos];
        return ack({ positionId: id });
      }
      if (is("DELETE", "positions/*")) {
        if (!s.positions.some((x) => x.id === p[1])) throw new Problem(404, "position_not_found", "Posisi tidak ditemukan");
        const part = Number(q.get("volume") ?? 0);
        s.positions = s.positions.flatMap((x) =>
          x.id !== p[1] ? [x] : part && part < Number(x.volume) ? [{ ...x, volume: (Number(x.volume) - part).toFixed(2) }] : [],
        );
        return ack({ positionId: p[1] });
      }
      if (is("POST", "positions/close-many")) {
        const which = String(body["which"]);
        const hit = s.positions.filter((x) => which === "all" || Number(x.floatingPnl) * (which === "profit" ? 1 : -1) > 0);
        s.positions = s.positions.filter((x) => !hit.includes(x));
        return { which, closed: hit.map((x) => x.id), failed: [], unpriced: [] };
      }
      if (is("POST", "positions/*/close-by")) {
        s.positions = s.positions.filter((x) => x.id !== p[1] && x.id !== body["positionId"]);
        return ack({ positionId: p[1] });
      }
      if (is("PUT", "positions/*/trailing") || is("DELETE", "positions/*/trailing")) {
        const trailingDistance = (body["distance"] as string | undefined) ?? null;
        s.positions = s.positions.map((x) => (x.id === p[1] ? { ...x, trailingDistance } : x));
        return { positionId: p[1], trailingDistance };
      }
      if (p[0] === "alarms") {
        needAccount();
        const aim = (instrument: string, price: string) => {
          const now = instrument === s.instrument ? s.price : sample.MARKET[instrument as sample.Sym].last;
          if (Number(price) === now) throw new Problem(422, "trading_rule_rejected", "Harga alarm sama dengan harga sekarang.");
          return { price, direction: Number(price) > now ? ("above" as const) : ("below" as const), triggeredAt: null, triggeredPrice: null };
        };
        if (is("GET", "alarms")) return s.alarms;
        if (is("POST", "alarms")) {
          const instrument = String(body["instrument"]);
          const made = { id: randomUUID(), instrument, createdAt: new Date().toISOString(), ...aim(instrument, String(body["price"])) };
          s.alarms = { ...s.alarms, items: [made, ...s.alarms.items] };
          return made;
        }
        if (is("PUT", "alarms/margin")) return (s.alarms = { ...s.alarms, marginLevelPct: body["levelPct"] as number | null });
        const a = s.alarms.items.find((x) => x.id === p[1]);
        if (is("DELETE", "alarms/*")) return (s.alarms = { ...s.alarms, items: s.alarms.items.filter((x) => x !== a) });
        if (!a) throw new Problem(404, "alarm_not_found", "Alarm not found");
        const next = { ...a, ...aim(a.instrument, String(body["price"])) };
        s.alarms = { ...s.alarms, items: s.alarms.items.map((x) => (x === a ? next : x)) };
        return next;
      }
      if (p[0] === "python-bots" && p[2] === "replay") {
        const id = bot(p[1]!).botId;
        if (method === "POST") {
          if (s.replay.running) throw new Problem(409, "replay_running", "Uji lain masih berjalan. Tunggu selesai.");
          s.replay = { ...s.replay, result: null, running: { botId: id, instrument: String(body["instrument"]), days: Number(body["days"]), phase: "candle", progress: 0 } };
        } else if (method === "DELETE") s.replay = { ...s.replay, running: null };
        else if (s.replay.running) {
          const r = s.replay.running;
          const progress = r.progress + s.replayStep;
          const result = sample.replay(id, r.instrument, r.days);
          s.replay = progress > 1 ? { ...s.replay, running: null, result, history: [sample.record(result, s.replay.history.length + 1), ...s.replay.history] } : { ...s.replay, running: { ...r, phase: "uji", progress } };
        }
        return s.replay;
      }
      if (p[0] === "signal-report") {
        const r = s.report.running;
        if (method === "POST") {
          if (r) throw new Problem(409, "replay_running", "Uji lain masih berjalan. Tunggu selesai.");
          s.report = { ...s.report, running: { botId: "signals", instrument: String(body["instrument"]), days: Number(body["days"]), phase: "candle", progress: 0 } };
        } else if (method === "DELETE") s.report = { ...s.report, running: null };
        else if (r) {
          const progress = r.progress + s.replayStep;
          const others = s.report.reports.filter((x) => x.instrument !== r.instrument);
          s.report = progress > 1 ? { ...s.report, running: null, reports: [sample.signalReport(r.instrument, r.days), ...others] } : { ...s.report, running: { ...r, phase: "uji", progress } };
        }
        return s.report;
      }
      if (is("GET", "journal")) return readJournal(s.journal, q);
      if (is("PUT", "journal/days/*")) {
        const [day, note] = [p[2]!, String(body["note"]).trim()];
        s.journal.days = Object.fromEntries([...Object.entries(s.journal.days).filter(([d]) => d !== day), ...(note ? [[day, note]] : [])]);
        return { day, note };
      }
      if (is("GET", "journal/*")) return journalTrade(p[1]);
      if (is("PUT", "journal/*")) return Object.assign(journalTrade(p[1]), body, { note: String(body["note"]).trim() });
      if (is("GET", "history/orders")) return { items: sample.pastOrders(), nextCursor: null };
      if (is("GET", "instruments/*/conditions")) return { ...sample.conditions(p[1] as sample.Sym), higherMarginPeriods: s.highMargin };
      if (p[0] === "exness-account") {
        if (is("PUT", "exness-account/leverage")) s.exness.leverage = String(body["leverage"]);
        if (is("PUT", "exness-account/execution-type")) s.exness.executionMode = String(body["executionType"]).toLowerCase();
        if (is("POST", "exness-account/deposit")) return { amount: body["amount"], status: "accepted", at: new Date().toISOString() };
        return s.exness;
      }
      if (is("POST", "orders")) {
        guard();
        if (body["orderType"] === "sltp" && !body["stopLoss"] && !body["takeProfit"])
          throw new Problem(422, "trading_rule_rejected", "Isi Stop Loss atau Take Profit.");
        const id = String(8000 + s.calls.length);
        if (body["orderType"] === "sltp")
          s.positions = s.positions.map((x) =>
            x.id === body["positionId"]
              ? {
                  ...x,
                  stopLoss: (body["stopLoss"] as string) ?? null,
                  takeProfit: (body["takeProfit"] as string) ?? null,
                  sltpOrderId: id,
                }
              : x,
          );
        else
          s.orders = [
            ...s.orders,
            { ...sample.orders()[0]!, ...body, id, instrument: s.instrument, createdAt: new Date().toISOString() },
          ];
        return ack({ orderId: id });
      }
      if (is("PATCH", "orders/*")) {
        s.positions = s.positions.map((x) => {
          if (x.sltpOrderId !== p[1]) return x;
          const next = { ...x, ...body };
          /* Order SL/TP tanpa kedua levelnya dibatalkan di Exness. */
          return next.stopLoss || next.takeProfit ? next : { ...next, sltpOrderId: null };
        });
        s.orders = s.orders.map((x) => (x.id === p[1] ? { ...x, ...body } : x));
        return ack({ orderId: p[1] });
      }
      if (is("DELETE", "orders/*")) {
        s.orders = s.orders.filter((x) => x.id !== p[1]);
        return ack({ orderId: p[1] });
      }
      if (is("POST", "kill-switch")) {
        const done = { closedPositions: s.positions.length, cancelledOrders: s.orders.length };
        s = { ...s, positions: [], orders: [], halt: true };
        s.bots = s.bots.map((b) => ({ ...b, enabled: false, status: "OFF" }));
        s.autopilot = { ...s.autopilot, phase: "off", haltActive: true, config: { ...s.autopilot.config, enabled: false } };
        return { autopilotState: "OFF", haltActive: true, ...done, errors: [], timestamp: new Date().toISOString() };
      }
      if (is("POST", "kill-switch/reset")) {
        const wasActive = s.halt;
        s.halt = false;
        s.autopilot = { ...s.autopilot, haltActive: false };
        return { haltActive: false, wasActive, timestamp: new Date().toISOString() };
      }
      if (
        is("POST", "autopilot/start") ||
        is("POST", "autopilot/stop") ||
        is("POST", "autopilot/run-now") ||
        is("PUT", "autopilot/config")
      ) {
        const on = p[1] === "start" ? true : p[1] === "stop" ? false : s.autopilot.config.enabled;
        s.autopilot = {
          ...s.autopilot,
          phase: on ? "active" : "off",
          running: p[1] === "run-now",
          currentActivity: p[1] === "run-now" ? "Membaca candle dan posisi" : null,
          config: { ...s.autopilot.config, ...body, enabled: on },
        };
        push({ type: "autopilot_state", autopilot: s.autopilot });
        return s.autopilot;
      }
      if (is("POST", "accounts")) {
        if (body["accountId"] === "10010001") throw new Problem(409, "account_taken", "Nomor akun Exness ini sudah terdaftar.");
        const made = sample.exness(randomUUID(), String(body["alias"]), {
          mode: body["mode"] as "real" | "demo",
          accountIdMasked: `••••${String(body["accountId"]).slice(-4)}`,
          currency: "",
          leverage: 0,
          lastTestStatus: "",
        });
        s.accounts = [...s.accounts, made];
        s.badKey = body["apiKey"] === "salah";
        return made;
      }
      if (is("POST", "accounts/*/test") || is("PUT", "accounts/*")) {
        const ok = !(is("PUT", "accounts/*") ? (s.badKey = body["apiKey"] === "salah") : s.badKey);
        const message = ok ? "Koneksi berhasil" : "Autentikasi Exness gagal: API key/secret ditolak.";
        s.accounts = s.accounts.map((a) =>
          a.id === p[1] ? { ...a, currency: "USD", leverage: 500, lastTestStatus: ok ? "ok" : "failed", lastTestMessage: message } : a,
        );
        return { ok, message };
      }
      if (is("DELETE", "accounts/*")) {
        if (s.accounts.some((a) => a.id === p[1] && a.isActive)) s.mode = "none";
        s.accounts = s.accounts.filter((a) => a.id !== p[1]);
        s.user.tradingReady = s.user.role === "admin" || s.accounts.length > 0;
        return;
      }
      if (is("POST", "accounts/*/activate")) {
        s.user.tradingReady = true;
        s.accounts = s.accounts.map((a) => ({ ...a, isActive: a.id === p[1] }));
        s.mode = "real";
        return s.accounts.find((a) => a.id === p[1]);
      }
      if (is("POST", "python-bots/pause-all")) {
        s.bots = s.bots.map((b) => (b.enabled ? { ...b, paused: true, status: "PAUSED" } : b));
        return { paused: s.bots.map((b) => b.botId) };
      }
      if (p[0] === "python-bots" && p[1] && method !== "GET") {
        const b = bot(p[1]);
        const set = (over: Partial<BotSummary>) => {
          s.bots = s.bots.map((x) => (x.botId === b.botId ? { ...x, ...over } : x));
          return bot(b.botId);
        };
        if (is("POST", "python-bots/*/start")) {
          if (s.halt) throw new Problem(409, "kill_switch_active", "Kill switch is active");
          needLive(body["executionMode"], body);
          if (b.custom && s.bots.filter((x) => x.custom && x.enabled).length >= 2)
            throw new Problem(409, "custom_active_limit", "Maksimal 2 bot impor aktif bersamaan");
          return set({ enabled: true, paused: false, executionMode: body["executionMode"] as BotRunMode, status: "SCANNING" });
        }
        if (is("POST", "python-bots/*/stop")) return set({ enabled: false, paused: false, status: "OFF" });
        if (is("POST", "python-bots/*/pause")) return set({ paused: true, status: "PAUSED" });
        if (is("POST", "python-bots/*/resume")) return set({ paused: false, status: "SCANNING" });
        if (is("PUT", "python-bots/*/ai-autopilot"))
          return set({ aiAutopilot: { enabled: body["enabled"] === true, blockedBy: null, lastError: null } });
        if (is("PUT", "python-bots/*/config")) {
          const patch = body["config"] as BotConfigPatch;
          const { risk: now, filters } = s.botConfig[b.botId]!;
          const next = { ...now, ...patch.risk };
          const kept = { ...filters, ...patch.filters };
          const cap = Number(s.limits.maxDailyLossUsd);
          if (cap && next.maxDailyLossUsd > cap)
            throw new Problem(422, "invalid_config", `risk.maxDailyLossUsd ${next.maxDailyLossUsd} melebihi global maxDailyLossUsd ${cap}`);
          if (b.executionMode === "live" && next.riskPerTradeUsd > now.riskPerTradeUsd && body["confirmLive"] !== true)
            throw new Problem(409, "live_confirmation_required", "melonggarkan risiko pada mode live butuh confirmLive: true");
          s.botConfig[b.botId] = { risk: next, filters: kept };
          set({ activeHoursWib: kept.activeHoursWib, capitalUsd: next.capitalUsd });
          return { botId: b.botId, activeConfig: s.botConfig[b.botId] };
        }
        if (is("PUT", "python-bots/*/instruments/*")) {
          const instruments = sample.SYMBOLS.filter((x) => (x === p[3] ? body["enabled"] : b.activeInstruments.includes(x)));
          set({ activeInstruments: instruments });
          return { instrument: p[3], enabled: body["enabled"], instruments, changed: true, tradableNow: true };
        }
      }
    }
    throw new Problem(404, "not_found", `Mock belum punya ${method} ${path}`);
  }

  function chat(res: ServerResponse, message: string) {
    res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-store" });
    const words = `Jawaban contoh dari mock untuk: ${message}`.split(/(?<= )/);
    const timer = setInterval(() => {
      const w = words.shift();
      if (w !== undefined) return void res.write(`data: ${JSON.stringify({ delta: w })}\n\n`);
      clearInterval(timer);
      res.end("data: [DONE]\n\n");
    }, 15);
    res.on("close", () => clearInterval(timer));
  }

  async function read(req: IncomingMessage): Promise<Body> {
    let raw = "";
    for await (const c of req) raw += String(c);
    return raw ? (JSON.parse(raw) as Body) : {};
  }

  const server = createServer(async (req, res) => {
    const url = new URL(req.url ?? "/", "http://mock");
    const method = req.method ?? "GET";
    const json = (code: number, body: unknown, retryAfter?: number) => {
      res.writeHead(code, {
        "content-type": code >= 400 ? "application/problem+json" : "application/json",
        ...(retryAfter ? { "retry-after": String(retryAfter) } : {}),
      });
      res.end(JSON.stringify(body));
    };
    const fail = (e: unknown) => {
      const p = e instanceof Problem ? e : new Problem(500, "mock_error", String(e));
      return {
        status: p.status,
        retryAfter: p.retryAfter,
        body: { type: "about:blank", title: p.message, status: p.status, code: p.code, ...p.extra },
      };
    };
    try {
      const body = await read(req);
      if (url.pathname === "/__mock/scenario") return (scenario(body["name"] as Scenario), json(200, { name: s.scenario }));
      if (url.pathname === "/__mock/user") return (Object.assign(s.user, body), json(200, s.user));
      if (url.pathname === "/__mock/reset") return (reset(), json(200, {}));
      if (url.pathname === "/__mock/calls") return json(200, s.calls);
      if (!url.pathname.startsWith("/v1/")) return json(404, fail(new Problem(404, "not_found", "Bukan path API")).body);
      const path = url.pathname.slice(3);
      const key = req.headers["idempotency-key"] as string | undefined;
      s.calls.push({ method, path, query: url.search, key, body });
      if (s.scenario === "sesi-habis") throw new Problem(401, "unauthorized", "Sesi berakhir");
      if (s.scenario === "batas" && method !== "GET" && path !== "/trading/ws-ticket" && path !== "/trading/kill-switch")
        throw new Problem(429, "broker_rate_limited", "Exness API rate limit exceeded", 42);
      if (s.scenario === "requote" && method === "POST" && path === "/trading/positions")
        return json(202, { ...ack(), status: "rejected", reasonCode: "REQUOTE", message: "REQUOTE" });
      access(path);
      if (path === "/public/trading/chat/stream" && method === "POST") return chat(res, String(body["message"]));
      if (["/trading/chat/stream", "/hermes/chat/stream"].includes(path) && method === "POST") return chat(res, String(body["message"]));

      /* Kunci yang sama mendapat jawaban yang sama, tanpa mengulang aksinya. */
      const memo = key && method !== "GET" ? `${method} ${path} ${key}` : null;
      let answer = memo ? s.answers.get(memo) : undefined;
      if (!answer) {
        try {
          answer = { status: 200, body: route(method, path, url.searchParams, body) };
        } catch (e) {
          answer = fail(e);
        }
        if (memo) s.answers.set(memo, answer);
      }
      if (s.scenario === "hilang" && method !== "GET" && path !== "/trading/ws-ticket") return void req.socket.destroy();
      if (answer.status === 200 && answer.body === undefined) return void res.writeHead(204).end();
      json(answer.status, answer.body);
    } catch (e) {
      const f = fail(e);
      json(f.status, f.body, f.retryAfter);
    }
  });

  server.on("upgrade", (req, socket, head) => {
    const url = new URL(req.url ?? "/", "http://mock");
    if (url.pathname !== "/v1/trading/ws" || !s.tickets.delete(url.searchParams.get("ticket") ?? "")) {
      socket.end("HTTP/1.1 401 Unauthorized\r\n\r\n");
      return;
    }
    wss.handleUpgrade(req, socket, head, (w) => {
      sockets.add(w);
      w.on("close", () => sockets.delete(w));
      w.send(JSON.stringify({ type: "status", status: status() } satisfies TradingWsMessage));
    });
  });

  let n = 0;
  const ticker = setInterval(() => {
    if (s.scenario === "basi" || s.scenario === "putus") return;
    const m = sample.MARKET[s.instrument];
    s.price = m.last + Math.sin(n++ / 3) * m.k * 0.4;
    s.observedAt = Date.now();
    push({ type: "tick", quote: quote(), account: account() });
  }, 500);

  function scenario(name: Scenario) {
    if (!SCENARIOS.includes(name)) throw new Problem(422, "unknown_scenario", `Skenario tidak dikenal: ${String(name)}`);
    s.scenario = name;
    if (name === "basi") s.observedAt = Date.now() - 60_000;
    if (name === "putus" || name === "sesi-habis") sockets.forEach((w) => w.terminate());
  }
  function reset() {
    sockets.forEach((w) => w.terminate());
    s = fresh();
  }

  await new Promise<void>((done) => server.listen(port, "127.0.0.1", done));
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("Mock gagal dijalankan");
  return {
    url: `http://127.0.0.1:${address.port}`,
    calls: () => s.calls,
    scenario,
    edit: (change) => change(s),
    reset,
    close: async () => {
      clearInterval(ticker);
      sockets.forEach((w) => w.terminate());
      server.closeAllConnections();
      await new Promise((done) => server.close(done));
    },
  };
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const mock = await startMock(Number(process.env["PORT"] ?? 4401));
  console.log(`Mock API: ${mock.url}`);
}
