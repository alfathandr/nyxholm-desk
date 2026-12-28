import { request, send } from "./http";

export interface HermesChatAccount {
  id: string;
  alias: string;
  accountType: string;
  currency: string;
  enabled: boolean;
  isActive: boolean;
  engineState?: string;
  runningBots: number;
  waNumberCount: number;
  waEnabled: boolean;
}

export interface HermesChatContext {
  configured: boolean;
  profileId?: string;
  profileName?: string;
  model?: string;
  waReady: boolean;
  accounts: HermesChatAccount[];
}

export interface HermesActionResult {
  action: string;
  accountId?: string;
  ok: boolean;
  summary: string;
  error?: string;
}

export interface HermesChatTurn {
  role: "user" | "assistant";
  content: string;
}

export interface HermesSlashCommand {
  cmd: string;
  desc: string;
  /** Jika true, memilih perintah ini akan menambahkan spasi di akhir agar pengguna bisa menulis argumen. */
  takesArgs?: boolean;
}

export const HERMES_MAX_IMAGES = 4;
export const HERMES_MAX_IMAGE_BYTES = 4 * 1024 * 1024;

export const HERMES_COMMANDS: HermesSlashCommand[] = [
  { cmd: "/new", desc: "Mulai obrolan baru" },
  { cmd: "/stop", desc: "Hentikan respon AI yang sedang berjalan" },
  { cmd: "/status", desc: "Ringkasan semua akun Exness, engine, bot, dan WhatsApp" },
  { cmd: "/bots", desc: "Lihat semua bot dan statusnya di semua akun" },
  { cmd: "/akun", desc: "Lihat daftar akun Exness dan bot latar belakang" },
  { cmd: "/risiko", desc: "Lihat batas risiko dan status kill switch" },
  { cmd: "/backtest", desc: "Jalankan backtest bot (contoh: /backtest mm_hunter XAUUSD)", takesArgs: true },
  { cmd: "/tuning", desc: "Tuning dan backtest berulang bot (contoh: /tuning mm_hunter XAUUSD)", takesArgs: true },
  { cmd: "/wa", desc: "Cek pengaturan notifikasi WhatsApp per akun Exness" },
  { cmd: "/jurnal", desc: "Ringkasan performa jurnal trading" },
  { cmd: "/model", desc: "Info profil dan model Hermes yang aktif" },
  { cmd: "/help", desc: "Daftar semua perintah slash Hermes" },
];

/**
 * Mengubah perintah slash menjadi instruksi langsung Bahasa Indonesia untuk Hermes.
 * Mengembalikan null bila perintah ditangani secara lokal (/new, /stop, /help, /model).
 */
export function expandHermesCommand(raw: string): string | null {
  const text = raw.trim();
  if (!text.startsWith("/")) return text;
  const [cmdRaw = "", ...rest] = text.split(/\s+/);
  const cmd = cmdRaw.toLowerCase();
  const args = rest.join(" ").trim();
  switch (cmd) {
    case "/new":
    case "/stop":
    case "/help":
    case "/model":
      return null;
    case "/status":
      return "Berikan ringkasan lengkap dalam tabel Markdown berisi semua akun Exness, saldo/status engine, bot yang berjalan, status AI Autopilot, dan notifikasi WhatsApp.";
    case "/bots":
      return "Tampilkan semua bot (bawaan dan impor) di seluruh akun Exness saya dalam tabel Markdown: akun, nama bot, status aktif/jeda, instrumen, dan catatan penting.";
    case "/akun":
      return "Tampilkan daftar semua akun Exness saya beserta jenis Demo/Real, mata uang, status layar aktif, status engine, dan jumlah bot yang berjalan di latar belakang dalam tabel Markdown.";
    case "/risiko":
      return "Tampilkan batas risiko dan status kill switch di semua akun Exness saya dalam tabel Markdown.";
    case "/backtest": {
      const target = args || "mm_hunter XAUUSD";
      return `Langsung jalankan backtest (tanpa meminta konfirmasi) untuk ${target}, lalu sajikan metrik hasilnya (trade, win rate, profit factor, net PnL, drawdown, outcome) dalam tabel Markdown.`;
    }
    case "/tuning": {
      const target = args || "mm_hunter XAUUSD";
      return `Langsung lakukan analisa konfigurasi dan tuning bot dengan backtest berulang (tanpa meminta konfirmasi) untuk ${target}. Bandingkan beberapa variasi parameter dengan run_backtest, terapkan konfigurasi terbaik langsung, dan sajikan tabel perbandingan Markdown.`;
    }
    case "/wa":
      return "Tampilkan pengaturan notifikasi WhatsApp untuk setiap akun Exness (status aktif, jumlah nomor, daftar nomor tersamar, dan kategori) beserta status OpenWA dalam tabel Markdown.";
    case "/jurnal":
      return "Ambil jurnal trading (get_journal) dan sajikan ringkasan performa, win rate, profit factor, serta evaluasi singkat dalam format Markdown rapi.";
    default:
      return text;
  }
}

export const hermesChatApi = {
  context: (signal?: AbortSignal) =>
    request<HermesChatContext>("/hermes/chat/context", signal ? { signal } : {}),
};

/**
 * Mengirim pesan (dan opsional lampiran gambar base64 data URL) ke Hermes Master Control
 * dan membaca respons SSE: `delta`, `actions`, `error`, atau `[DONE]`.
 */
export async function streamHermesChat(
  body: { message: string; history: HermesChatTurn[]; accountId?: string; images?: string[] },
  handlers: {
    onDelta: (chunk: string) => void;
    onActions: (actions: HermesActionResult[]) => void;
    onError: (message: string) => void;
  },
  signal?: AbortSignal,
): Promise<void> {
  const res = await send("/hermes/chat/stream", {
    method: "POST",
    accept: "text/event-stream",
    body: {
      message: body.message.slice(0, 8000),
      history: body.history.slice(-20),
      ...(body.accountId ? { accountId: body.accountId } : {}),
      ...(body.images && body.images.length ? { images: body.images.slice(0, HERMES_MAX_IMAGES) } : {}),
    },
    ...(signal ? { signal } : {}),
  });
  if (!res.body) return;
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  while (true) {
    if (signal?.aborted) break;
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buf.indexOf("\n\n")) !== -1) {
      const frame = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      for (const line of frame.split("\n")) {
        if (!line.startsWith("data:")) continue;
        const raw = line.slice(5).trim();
        if (!raw || raw === "[DONE]") continue;
        try {
          const ev = JSON.parse(raw) as {
            delta?: string;
            actions?: HermesActionResult[];
            error?: string;
          };
          if (ev.delta) handlers.onDelta(ev.delta);
          if (ev.actions && ev.actions.length > 0) handlers.onActions(ev.actions);
          if (ev.error) handlers.onError(ev.error);
        } catch {
          // Abaikan frame yang tidak valid
        }
      }
    }
  }
}

export async function readImageFilesAsDataUrls(
  files: FileList | File[],
  existingCount: number,
): Promise<{ added: string[]; error?: string }> {
  const arr = Array.from(files);
  const added: string[] = [];
  let error: string | undefined;
  for (const file of arr) {
    if (existingCount + added.length >= HERMES_MAX_IMAGES) {
      error = `Maksimal ${HERMES_MAX_IMAGES} gambar per pesan.`;
      break;
    }
    if (!file.type.startsWith("image/")) {
      error = "Hanya berkas gambar yang didukung.";
      continue;
    }
    if (file.size > HERMES_MAX_IMAGE_BYTES) {
      error = "Ukuran gambar maksimal 4 MB.";
      continue;
    }
    const url = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result ?? ""));
      reader.onerror = () => reject(new Error("Gagal membaca gambar."));
      reader.readAsDataURL(file);
    });
    if (url.startsWith("data:image/")) added.push(url);
  }
  return error ? { added, error } : { added };
}
