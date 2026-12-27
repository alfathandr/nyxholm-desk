/** Penolakan backend menjadi kalimat. Kode yang tidak dikenal tampil apa adanya, tidak pernah disembunyikan. */
import { ApiError } from "@/lib/api/http";
import { price, toNumber } from "@/lib/format";
import { plain } from "./base";

/** Angka di alasan engine memakai titik desimal, misalnya "$15.50" atau "0.02". */
const say = (s: string) =>
  s.trim().replace(/(\$?)(\d+(?:\.(\d+))?)/g, (_, usd: string, n: string, part?: string) => usd + price(n, part?.length ?? 0));
const pair = (text: (a: string, b: string) => string) => (rest: string) => {
  const [a, b] = rest
    .replace(/\s*\(.*\)$/, "")
    .split(/>=|<=|>|</)
    .map((x) => say(x.replace(/^\w+=/, "")));
  return a && b ? text(a, b) : null;
};

const RULES: Record<string, string | ((rest: string) => string | null)> = {
  HALT_ACTIVE: "Kill switch aktif. Buka kunci trading dulu.",
  MARKET_CLOSED: "Pasar instrumen ini sedang tutup.",
  MISSING_QUOTE: "Server belum punya harga untuk instrumen ini.",
  STALE_QUOTE: "Harga di server sudah basi. Tunggu harga baru.",
  INVALID_QUOTE_PRICES: "Harga di server tidak valid. Tunggu harga baru.",
  INVERTED_QUOTE_SPREAD: "Harga di server tidak valid. Tunggu harga baru.",
  SPREAD_TOO_WIDE: pair((a, b) => `Spread ${a} melebihi batas ${b}.`),
  SPREAD_COST_TOO_HIGH: pair((a, b) => `Biaya spread ${a} melebihi batas ${b}.`),
  LOT_LIMIT_EXCEEDED: pair((a, b) => `Lot ${a} melebihi batas ${b} per order. Ubah di Batas risiko.`),
  VOLUME_TOO_SMALL: pair((a, b) => `Lot ${a} di bawah minimum ${b}.`),
  VOLUME_TOO_LARGE: pair((a, b) => `Lot ${a} melebihi maksimum broker ${b}.`),
  TRADING_RULE_VOLUME_TOO_SMALL: (r) => pair((a, b) => `Lot ${a} di bawah minimum ${b}.`)(r) ?? "Lot di bawah minimum broker.",
  TRADING_RULE_VOLUME_TOO_LARGE: (r) => pair((a, b) => `Lot ${a} melebihi maksimum broker ${b}.`)(r) ?? "Lot melebihi maksimum broker.",
  INVALID_VOLUME: "Ukuran lot tidak valid.",
  INVALID_VOLUME_STEP: "Ukuran lot tidak sesuai kelipatan broker.",
  TOTAL_LOT_LIMIT_EXCEEDED: pair((a, b) => `Total lot akan menjadi ${a}, batasnya ${b}. Ubah di Batas risiko.`),
  STOP_LOSS_REQUIRED: "Stop Loss wajib diisi.",
  INVALID_STOP_LOSS: "Stop Loss berada di sisi yang salah dari harga.",
  STOP_LOSS_TOO_CLOSE_TO_ENTRY: pair((a, b) => `Jarak Stop Loss ${a} terlalu dekat. Minimum di atas ${b}.`),
  INVALID_TAKE_PROFIT: "Take Profit berada di sisi yang salah dari harga.",
  INVALID_ENTRY_PRICE: "Harga entry tidak valid.",
  INVALID_PENDING_PRICE: (rest) => {
    const m = /^(buy|sell)_(limit|stop)_.*_must_be_(below|above)_(ask|bid)_(.+)$/.exec(rest);
    if (!m) return null;
    const [, side, type, where, quote, at] = m;
    return `Harga ${side === "buy" ? "Buy" : "Sell"} ${type === "limit" ? "Limit" : "Stop"} harus di ${where === "below" ? "bawah" : "atas"} ${quote} ${say(at!)}.`;
  },
  PENDING_NOT_ALLOWED: (rest) => rest || null,
  MAX_OPEN_POSITIONS_REACHED: pair((a, b) => `Sudah ada ${a} posisi terbuka, batasnya ${b}.`),
  SLOT_LIMIT_REACHED: "Slot posisi sudah penuh.",
  DAILY_LOSS_LIMIT_REACHED: pair((a, b) => `Rugi harian ${a} sudah mencapai batas ${b}.`),
  DAILY_PNL_UNAVAILABLE: "Riwayat rugi hari ini belum tersedia di server, jadi order baru ditahan.",
  ACCOUNT_CURRENCY_CONVERSION_UNAVAILABLE: "Kurs USD untuk mata uang akun belum tersedia di server.",
  ENTRY_STOP_RISK_EXCEEDS_PER_TRADE_CAP: pair((a, b) => `Risiko ke Stop Loss ${a} melebihi batas ${b} per trade.`),
  ENTRY_STOP_RISK_EXCEEDS_EQUITY_PCT: pair((a, b) => `Risiko ke Stop Loss ${a} melebihi batas ${b} dari ekuitas.`),
  ENTRY_STOP_RISK_EXCEEDS_BUDGET: pair((a, b) => `Risiko ke Stop Loss ${a} melebihi sisa batas harian ${b}.`),
  INSUFFICIENT_FREE_MARGIN: pair((a, b) => `Margin tidak cukup. Butuh $${a}, tersedia $${b}.`),
  REQUOTE: "Harga berubah sebelum order terisi. Coba lagi dengan harga baru.",
  MARKET_NO_QUOTES: "Exness belum punya harga untuk instrumen ini.",
  SYMBOL_NOT_MAPPED: "Instrumen ini tidak tersedia di akun Exness aktif.",
  SYMBOL_SPEC_MISSING: "Spesifikasi instrumen ini belum terbaca dari Exness.",
  ACCOUNT_CLOSE_ONLY: "Akun Exness hanya boleh menutup posisi.",
  ACCOUNT_DISABLED: "Akun Exness dinonaktifkan.",
  REQUEST_ORDER_NOT_FOUND: "Order ini sudah tidak ada di Exness.",
  REQUEST_POSITION_NOT_FOUND: "Posisi ini sudah tidak ada di Exness.",
  REQUEST_RATE_LIMIT: "Batas permintaan ke Exness tercapai. Tunggu sebentar.",
  REQUEST_INVALID_PRICE: "Harga ditolak Exness.",
  MARKET_TRADE_DISABLED: "Trading instrumen ini dinonaktifkan Exness.",
  MARKET_CLOSE_ONLY: "Posisi instrumen ini hanya boleh ditutup.",
  MARKET_SESSION_CLOSED: "Pasar instrumen ini sedang tutup.",
  TRADING_RULE_INVALID_VOLUME: "Ukuran lot ditolak Exness.",
  TRADING_RULE_INVALID_VOLUME_STEP: "Ukuran lot tidak sesuai kelipatan broker.",
  TRADING_RULE_INVALID_REMAINING_VOLUME: "Sisa lot setelah ditutup sebagian tidak sesuai aturan broker.",
  TRADING_RULE_INVALID_PRICE_LEVELS: "Stop Loss, Take Profit, atau harga order ditolak Exness.",
  TRADING_RULE_INSUFFICIENT_MARGIN: "Margin tidak cukup.",
  TRADING_RULE_MARGIN_LEVEL_TOO_LOW: "Level margin terlalu rendah.",
  TRADING_RULE_OPERATION_RESTRICTED: "Exness tidak mengizinkan aksi ini sekarang.",
  TRADING_RULE_TOO_MANY_PENDING_ORDERS: "Jumlah pending order sudah mencapai batas Exness.",
  TRADING_RULE_TOO_MANY_OPEN_POSITIONS: "Jumlah posisi terbuka sudah mencapai batas Exness.",
  EXECUTION_REQUOTE: "Harga berubah sebelum order terisi. Coba lagi dengan harga baru.",
  EXECUTION_REJECTED: "Order ditolak Exness.",
  ACCOUNT_TRADING_DISABLED: "Trading di akun Exness ini dinonaktifkan broker.",
};
const CODE = /^([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|REQUOTE)(?::\s*(.*))?$/s;

/** Setelan yang ditolak engine, misalnya "risk.riskPerTradeUsd 5.0 melebihi global maxRiskPerTradeUsd 2.0". */
const FIELDS: Record<string, string> = {
  riskPerTradeUsd: "Risiko per trade bot",
  maxDailyLossUsd: "Batas rugi harian bot",
  maxOpenPositions: "Posisi maksimal bot",
  maxLot: "Lot maksimal bot",
};
const OVER = /(?:^|\s)risk\.(\w+) ([\d.]+) melebihi global \w+ ([\d.]+)/;

function one(text: string): string {
  const over = OVER.exec(text);
  const field = over && FIELDS[over[1]!];
  if (field) return `${field} ${say(over[2]!)} melebihi batas akun ${say(over[3]!)}.`;
  const [, code = "", rest = ""] = CODE.exec(text) ?? [];
  const rule = RULES[code];
  return (typeof rule === "function" ? rule(rest) : rule) ?? text;
}
/** Risk guard mengirim semua pelanggaran sekaligus, dipisah titik koma. */
export const explainText = (s: string): string => [...new Set(plain(s).split(/;\s+/).filter(Boolean).map(one))].join(" ");

/* Pesan engine untuk kode ini berbahasa Inggris atau terlalu teknis. */
const BY_CODE: Record<string, string> = {
  instrument_switch_blocked: "Instrumen belum bisa diganti. Tutup semua posisi dan batalkan pending order dulu.",
  position_not_found: "Posisi ini sudah tidak ada. Daftar posisi dimuat ulang.",
  order_not_found: "Order ini sudah tidak ada. Daftar order dimuat ulang.",
  no_market_quote: "Server belum punya harga untuk instrumen ini.",
  stale_version: "Data berubah saat permintaan diproses. Periksa posisi, lalu coba lagi.",
  kill_switch_active: "Kill switch aktif. Buka kunci trading dulu.",
  trading_not_configured: "Trading engine belum dikonfigurasi di server.",
};
const ENGLISH: [RegExp, string][] = [
  [/credentials not configured/i, "Akun Exness belum diatur di server."],
  [/access point not connected/i, "Akun Exness belum tersambung di server."],
  [/while HALT kill switch is active/i, "Kill switch aktif. Buka kunci trading dulu."],
];

export function explain(e: unknown): string {
  if (!(e instanceof ApiError)) return "Aplikasi gagal memproses permintaan. Muat ulang halaman, lalu periksa posisi.";
  if (e.status === 429 && !/\d/.test(e.message))
    return `Terlalu banyak aksi.${toNumber(e.retryAfter) ? ` Coba lagi dalam ${e.retryAfter} detik.` : " Tunggu sebentar."}`;
  const known = BY_CODE[e.code ?? ""] ?? ENGLISH.find(([r]) => r.test(e.message))?.[1];
  if (known) return known;
  const said = (e.details.length ? e.details : [e.message]).join("; ").replace(/^Trading engine rejected the request: /, "");
  return explainText(said) || `Permintaan gagal (HTTP ${e.status}).`;
}
