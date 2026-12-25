/**
 * Pengiriman aksi. Satu slot hanya menjalankan satu aksi pada satu waktu, jadi klik ganda tidak mengirim dua kali.
 * Tidak ada pengulangan otomatis dan tidak ada antrean.
 */
import { useSyncExternalStore } from "react";
import { ApiError, NoAnswerError } from "@/lib/api/http";
import type { TradingOperationAck } from "@/lib/api/types/trading";
import type { BotRunMode, PythonBotId } from "@/lib/api/types/bots";

let busy: ReadonlySet<string> = new Set();
const listeners = new Set<() => void>();
function mark(slot: string, on: boolean): void {
  const next = new Set(busy);
  if (on) next.add(slot);
  else next.delete(slot);
  busy = next;
  listeners.forEach((l) => l());
}
const NONE: ReadonlySet<string> = new Set();
export const useBusy = (): ReadonlySet<string> =>
  useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => void listeners.delete(l);
    },
    () => busy,
    () => NONE,
  );

/**
 * Niat yang jawabannya hilang. Bila pengguna menekan tombol yang sama lagi, kuncinya dipakai ulang,
 * supaya broker mengenalinya sebagai order yang sama.
 */
const REUSE = 120_000;
/** Jawaban bisa datang lebih cepat daripada klik kedua dari klik ganda. */
const HOLD = 800;
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
/** Penolakan pasti yang memakai status 502, jadi bukan jawaban yang hilang. */
const DEFINITE = /^(broker_auth_error|trading_engine_rejected|account_|invalid_credentials)/;
/** 500 datang setelah engine mulai bekerja, jadi hasilnya juga tidak diketahui. */
const lost = (e: unknown) =>
  e instanceof ApiError && (e instanceof NoAnswerError || e.status === 500) && !DEFINITE.test(e.code ?? "");
const unsure = new Map<string, { sig: string; key: string; at: number }>();

export type Outcome<T> =
  { state: "ok"; value: T } | { state: "busy" } | { state: "unsure"; error: unknown } | { state: "failed"; error: unknown };

/**
 * `after` berjalan sebelum slot dibuka lagi, misalnya memuat ulang posisi. Bila ia menjawab true,
 * hasil yang tadinya belum pasti sudah terjawab, jadi niatnya selesai.
 */
export async function submit<T>(
  slot: string,
  sig: string,
  send: (key: string) => Promise<T>,
  after: (o: Outcome<T>) => Promise<boolean>,
): Promise<Outcome<T>> {
  if (busy.has(slot)) return { state: "busy" };
  mark(slot, true);
  const hold = sleep(HOLD);
  const old = unsure.get(slot);
  const key = old && old.sig === sig && Date.now() - old.at < REUSE ? old.key : crypto.randomUUID();
  let out: Outcome<T>;
  try {
    const value = await send(key);
    unsure.delete(slot);
    out = { state: "ok", value };
  } catch (error) {
    if (lost(error)) {
      unsure.set(slot, { sig, key, at: Date.now() });
      out = { state: "unsure", error };
    } else {
      unsure.delete(slot);
      out = { state: "failed", error };
    }
  }
  try {
    if (await after(out)) unsure.delete(slot);
    await hold;
  } finally {
    mark(slot, false);
  }
  return out;
}

/** Engine bisa menjawab 202 dengan isi berupa penolakan broker. */
export async function accepted(ack: Promise<TradingOperationAck>): Promise<TradingOperationAck> {
  const a = await ack;
  if (a.status === "rejected" || a.status === "failed")
    throw new ApiError(a.message || a.reasonCode || "Broker menolak permintaan ini.", 422, a.reasonCode ?? "broker_rejected");
  return a;
}

/** Mode yang dipilih saat bot mati. Baru dikirim ketika bot dinyalakan. */
export type DraftModes = Partial<Record<PythonBotId, BotRunMode>>;
let drafts: DraftModes = {};
export function draftMode(bot: PythonBotId, mode: BotRunMode | null): void {
  const { [bot]: _old, ...rest } = drafts;
  drafts = mode ? { ...rest, [bot]: mode } : rest;
  listeners.forEach((l) => l());
}
const NO_DRAFT: DraftModes = {};
export const useDraftModes = (): DraftModes =>
  useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => void listeners.delete(l);
    },
    () => drafts,
    () => NO_DRAFT,
  );

/** Dipanggil saat sesi berakhir. Niat dan pilihan milik sesi lama tidak boleh terbawa. */
export function resetActs(): void {
  unsure.clear();
  drafts = {};
}
