"use client";

import { botOf, isCustom, nameBot } from "@/components/ui/bot-id";
import { useQueryClient } from "@tanstack/react-query";
import { useMemo } from "react";
import type { Symbol4 } from "@/components/ui/types";
import { accountsApi } from "@/lib/api/accounts";
import { botsApi } from "@/lib/api/bots";
import { ApiError } from "@/lib/api/http";
import { autopilotApi, tradingApi } from "@/lib/api/trading";
import type { BotConfigPatch, CustomBot, PythonBotId, ReplayDays } from "@/lib/api/types/bots";
import type { CloseWhich, TradingModifyOrderRequest, TradingOrder, TradingOrdersResponse, TradingPosition, TradingPositionsResponse, TradingRiskLimitsUpdate, TradingScaleOut, TradingStatus } from "@/lib/api/types/trading";
import { type BotKey, type BotView } from "@/lib/desk/account";
import { accepted, submit, type Outcome } from "@/lib/desk/act";
import { isDemo, ownerOf, symbolOf } from "@/lib/desk/base";
import { keys } from "@/lib/desk/keys";
import type { PositionView } from "@/lib/desk/orders";
import { explain, explainText } from "@/lib/desk/reasons";
import { lot } from "@/lib/format";
import { useAdmin } from "@/lib/session";
import { useUi, type Panel } from "./ui-state";

type Side = "buy" | "sell";
export interface NewOrder {
  sym: Symbol4;
  side: Side;
  type: "market" | "limit" | "stop";
  volume: string;
  /** Harga tunggu untuk limit dan stop. */
  price?: string;
  /** Kosong berarti tanpa level itu. */
  stopLoss?: string | null;
  takeProfit?: string | null;
}
const SIDE = { buy: "Buy", sell: "Sell" } as const;
const KILLED = "Kill switch aktif. Buka kunci trading dulu.";
const UNSURE = "Server tidak menjawab, jadi hasilnya belum pasti.";
const REASON = "Dari Nyxholm Trading";
/** Pemeriksaan tambahan setelah jawaban hilang. */
const RECHECKS = 2;
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const nameOf = (b: BotKey) => botOf(b).name;
/** Slot per hal yang diubah. Dua aksi pada hal yang sama tidak pernah berjalan bersamaan. */
export const slots = {
  order: "order",
  position: (id: string) => `posisi:${id}`,
  pending: (id: string) => `order:${id}`,
  account: "akun",
  many: "tutup-massal",
  bot: (b: BotKey) => `bot:${b}`,
  limits: "batas",
  imports: "impor",
  scan: "scan",
  halt: "halt",
  alarm: (id: string) => `alarm:${id}`,
  marginAlarm: "alarm-margin",
  replay: "uji-lampau",
};

/** Semua aksi yang mengubah akun, order, atau bot. Tampilan dan kuncinya diatur oleh pemanggil. */
export function useActions() {
  const qc = useQueryClient();
  const { say, open, close } = useUi();
  const admin = useAdmin();
  return useMemo(() => {
    const FAST_KEYS = [keys.positions, keys.orders, keys.account, keys.status] as const;
    /* Dibatasi supaya tombol tidak terkunci lama saat jaringan lambat. */
    const reload = (all?: boolean) =>
      Promise.race([qc.invalidateQueries(all ? {} : { queryKey: keys.live }), sleep(5000)]).catch(() => undefined);
    const reloadFast = (only?: readonly (readonly unknown[])[], all?: boolean) => {
      if (only) {
        if (!only.length) return Promise.resolve();
        return Promise.race([
          Promise.all(only.map((queryKey) => qc.invalidateQueries({ queryKey }))),
          sleep(1500),
        ]).catch(() => undefined);
      }
      const fast = Promise.all(FAST_KEYS.map((queryKey) => qc.invalidateQueries({ queryKey })));
      /* Riwayat multi-halaman dan data sekunder diperbarui di latar agar dialog langsung menutup. */
      void qc.invalidateQueries(all ? {} : { queryKey: keys.live }).catch(() => undefined);
      return Promise.race([fast, sleep(1500)]).catch(() => undefined);
    };

    /**
     * Kirim satu aksi, muat ulang data, lalu laporkan hasilnya. `seen` memeriksa apakah aksi yang
     * jawabannya hilang ternyata sudah berlaku. `done` kosong berarti berhasil tanpa pesan. Menjawab true hanya bila aksi pasti berhasil.
     */
    async function act<R>(o: {
      slot: string;
      sig?: string;
      send: (key: string) => Promise<R>;
      done: string | ((r: R) => string);
      unsure: string;
      seen?: () => boolean;
      all?: boolean;
      only?: readonly (readonly unknown[])[];
      failed?: (e: unknown) => boolean;
      quick?: boolean;
    }): Promise<boolean> {
      let found = false;
      const out: Outcome<R> = await submit(o.slot, o.sig ?? o.slot, o.send, async (r) => {
        await reloadFast(o.only, o.all);
        /* Engine bisa masih memegang daftar lama sesaat setelah broker mengeksekusi, jadi diperiksa beberapa kali. */
        for (let i = 0; r.state === "unsure" && o.seen && !(found = o.seen()) && i < RECHECKS; i++) {
          await sleep(1200);
          await reloadFast(o.only, o.all);
        }
        return found;
      }, o.quick);
      if (out.state === "ok") {
        if (!o.only) {
          void sleep(1500).then(() =>
            Promise.all([...FAST_KEYS, keys.history].map((queryKey) => qc.invalidateQueries({ queryKey }))).catch(() => undefined),
          );
        }
        const text = typeof o.done === "string" ? o.done : o.done(out.value);
        /* Teks kosong menghapus peringatan lama yang sudah tidak berlaku. */
        say(text, text.length > 80);
      } else if (out.state === "unsure") {
        if (found) say("Jawaban server terputus, tetapi aksi ini sudah berlaku.", true);
        else {
          const why = out.error instanceof ApiError && out.error.code === "broker_upstream_error" ? ` ${out.error.message}` : "";
          say(`${UNSURE}${why} ${o.unsure}`, true);
        }
      } else if (out.state === "failed") {
        if (!o.failed?.(out.error)) say(explain(out.error), true);
      }
      return out.state === "ok" || found;
    }
    const positions = () => qc.getQueryData<TradingPositionsResponse>(keys.positions)?.items ?? [];
    const pendings = () => qc.getQueryData<TradingOrdersResponse>(keys.orders)?.items ?? [];
    const status = () => qc.getQueryData<TradingStatus>(keys.status);
    const held = (id: string) => positions().find((p) => p.id === id);

    /* Hasil aksi pada order sendiri sudah terlihat di chart dan daftar. Pesan hanya untuk order milik bot. */
    const own = (p: Pick<TradingPosition, "botId" | "origin">) => ["manual", "unknown"].includes(ownerOf(p));

    const order = (o: NewOrder) => {
      const known = new Set([...positions(), ...pendings()].map((p) => p.id));
      const what = `${SIDE[o.side]}${o.type === "market" ? "" : o.type === "limit" ? " Limit" : " Stop"} ${lot(o.volume)} lot ${o.sym}`;
      const levels = {
        ...(o.stopLoss ? { stopLoss: o.stopLoss } : {}),
        ...(o.takeProfit ? { takeProfit: o.takeProfit } : {}),
      };
      return act({
        slot: slots.order,
        /* Harga tidak ikut: menekan tombol yang sama lagi adalah niat yang sama walaupun harganya sudah bergerak. */
        sig: [o.sym, o.side, o.type, o.volume, o.price].join("|"),
        send: (key) =>
          accepted(
            o.type === "market"
              ? tradingApi.openPosition({ instrument: o.sym, side: o.side, volume: o.volume, ...levels }, key)
              : tradingApi.placeOrder(
                  { instrument: o.sym, orderType: o.type, side: o.side, volume: o.volume, price: o.price!, ...levels },
                  key,
                ),
          ),
        done: (a) => (a.status === "accepted" ? `${what} terkirim. Menunggu konfirmasi broker.` : ""),
        unsure: "Periksa daftar posisi dan order sebelum menekan lagi.",
        seen: () =>
          o.type === "market"
            ? positions().some(
                (p) =>
                  !known.has(p.id) &&
                  p.side === o.side &&
                  symbolOf(p.instrument) === o.sym &&
                  ["manual", "unknown"].includes(ownerOf(p)),
              )
            : pendings().some(
                (p) => !known.has(p.id) && p.orderType === o.type && p.side === o.side && symbolOf(p.instrument) === o.sym,
              ),
      });
    };

    /** Tanpa `volume`, seluruh posisi ditutup. */
    const closePosition = (p: PositionView, volume?: string) =>
      act({
        slot: slots.position(p.id),
        sig: `tutup:${p.id}:${volume ?? ""}`,
        send: (key) => accepted(tradingApi.closePosition(p.id, key, volume)),
        done: (a) =>
          a.status === "accepted"
            ? `Penutupan ${p.symbol} terkirim.`
            : own(p.raw)
              ? ""
              : `Posisi ${p.symbol} ditutup${volume ? ` ${lot(volume)} lot` : ""}.`,
        unsure: `Periksa apakah posisi ${p.symbol} masih terbuka.`,
        seen: () => {
          const now = held(p.id);
          return !now || (!!volume && Number(now.volume) < Number(p.raw.volume));
        },
      });
    /** Menutup dua posisi berlawanan di instrumen yang sama dengan satu spread. */
    const closeBy = (p: PositionView, other: PositionView) =>
      act({
        slot: slots.position(p.id),
        sig: `lawan:${p.id}:${other.id}`,
        send: (key) => accepted(tradingApi.closeBy(p.id, other.id, key)),
        done: (a) => (a.status === "accepted" ? `Close By ${p.symbol} terkirim.` : own(p.raw) ? "" : `Close By ${p.symbol} selesai.`),
        unsure: `Periksa posisi ${p.symbol} yang masih terbuka.`,
        seen: () => !held(p.id) || !held(other.id),
      });
    const closeMany = (which: CloseWhich) =>
      act({
        slot: slots.many,
        sig: `massal:${which}`,
        send: (key) => tradingApi.closeMany(which, key),
        done: (r) =>
          [
            r.closed.length || r.failed.length || r.unpriced.length ? "" : "Tidak ada posisi yang ditutup.",
            r.failed.length
              ? `${r.closed.length} posisi ditutup, ${r.failed.length} gagal: ${explainText([...new Set(r.failed.map((f) => f.reason))].join("; "))}`
              : "",
            r.unpriced.length ? `${r.unpriced.length} posisi belum punya harga terkini, jadi tidak ikut ditutup.` : "",
          ]
            .filter(Boolean)
            .join(" "),
        unsure: "Periksa daftar posisi sebelum menekan lagi.",
        seen: () => which === "all" && !positions().length,
      });

    const same = (a?: string | null, b?: string | null) => (a && b ? Number(a) === Number(b) : !a && !b);
    /** Null menghapus level itu. Hanya yang berubah yang dikirim, supaya SL yang baru digeser Trailing Stop tidak mundur. */
    const setLevels = async (p: TradingPosition, stopLoss: string | null, takeProfit: string | null, done: string) => {
      const change: TradingModifyOrderRequest = {
        ...(same(p.stopLoss, stopLoss) ? {} : { stopLoss }),
        ...(same(p.takeProfit, takeProfit) ? {} : { takeProfit }),
      };
      if (!Object.keys(change).length) return true;
      return act({
        slot: slots.position(p.id),
        quick: true,
        sig: `level:${p.id}:${JSON.stringify(change)}`,
        send: (key) =>
          accepted(
            p.sltpOrderId
              ? tradingApi.modifyOrder(p.sltpOrderId, change, key)
              : tradingApi.placeOrder(
                  { instrument: p.instrument, orderType: "sltp", positionId: p.id, stopLoss, takeProfit },
                  key,
                ),
          ),
        done: (a) => (a.status === "accepted" ? "Perubahan SL dan TP terkirim." : own(p) ? "" : done),
        unsure: "Periksa SL dan TP di kartu posisi.",
        seen: () => {
          const now = held(p.id);
          return (
            !!now &&
            (!("stopLoss" in change) || same(now.stopLoss, stopLoss)) &&
            (!("takeProfit" in change) || same(now.takeProfit, takeProfit))
          );
        },
      });
    };
    /** Jarak dari harga sekarang, atau null untuk mematikan. */
    const setTrailing = (p: TradingPosition, distance: string | null) =>
      act({
        slot: slots.position(p.id),
        sig: `trailing:${p.id}:${distance}`,
        send: (key) => (distance ? tradingApi.setTrailing(p.id, distance, key) : tradingApi.clearTrailing(p.id, key)),
        done: "",
        unsure: "Periksa Trailing Stop di pengaturan posisi.",
        seen: () => same(held(p.id)?.trailingDistance, distance),
      });
    /** Target ambil profit parsial (TP1) yang dijalankan server, atau null untuk mematikan. */
    const setScaleOut = (p: TradingPosition, rule: TradingScaleOut | null) =>
      act({
        slot: slots.position(p.id),
        sig: `scaleout:${p.id}:${rule ? `${rule.targetPrice}:${rule.closeVolume}:${rule.moveSlToBe}` : "off"}`,
        send: (key) => (rule ? tradingApi.setScaleOut(p.id, rule, key) : tradingApi.clearScaleOut(p.id, key)),
        done: "",
        unsure: "Periksa target TP1 di pengaturan posisi.",
        seen: () => {
          const cur = held(p.id)?.scaleOut ?? null;
          if (!rule) return cur === null;
          return (
            !!cur &&
            same(cur.targetPrice, rule.targetPrice) &&
            same(cur.closeVolume, rule.closeVolume) &&
            cur.moveSlToBe === rule.moveSlToBe
          );
        },
      });
    /** Mengubah harga tunggu, SL, atau TP pending order. */
    const editOrder = async (o: TradingOrder, change: TradingModifyOrderRequest) => {
      const now = { price: o.price, stopLoss: o.stopLoss, takeProfit: o.takeProfit };
      const moved = (Object.keys(change) as (keyof typeof now)[]).filter((k) => !same(now[k], change[k]));
      if (!moved.length) return true;
      const body: TradingModifyOrderRequest = Object.fromEntries(moved.map((k) => [k, change[k] ?? null]));
      return act({
        slot: slots.pending(o.id),
        quick: true,
        sig: `ubah:${o.id}:${JSON.stringify(body)}`,
        send: (key) => accepted(tradingApi.modifyOrder(o.id, body, key)),
        done: (a) => (a.status === "accepted" ? "Perubahan order terkirim." : ""),
        unsure: "Periksa daftar order.",
        seen: () => {
          const x = pendings().find((q) => q.id === o.id);
          return !!x && moved.every((k) => same(x[k], change[k]));
        },
      });
    };
    const breakeven = (p: PositionView) => {
      const { openPrice, stopLoss, takeProfit, side } = p.raw;
      const past = stopLoss ? (Number(stopLoss) - Number(openPrice)) * (side === "buy" ? 1 : -1) : -1;
      if (past === 0) return say(`SL ${p.symbol} sudah di titik entry.`);
      /* Memindahkannya ke entry berarti melepas untung yang sudah terkunci. */
      if (past > 0) return say(`SL ${p.symbol} sudah melewati entry dan mengunci untung.`);
      void setLevels(p.raw, openPrice, takeProfit ?? null, `SL ${p.symbol} dipindah ke entry.`);
    };
    const cancel = (id: string, sym: string) =>
      act({
        slot: slots.pending(id),
        send: (key) => accepted(tradingApi.cancelOrder(id, key)),
        done: (a) => (a.status === "accepted" ? `Pembatalan order ${sym} terkirim.` : ""),
        unsure: "Periksa daftar order.",
        seen: () => !pendings().some((o) => o.id === id),
      });

    const activate = (sym: Symbol4) => {
      const from = symbolOf(status()?.instrument);
      open({
        kind: "confirm",
        title: `Jadikan ${sym} aktif?`,
        body: `Instrumen aktif berlaku untuk seluruh sistem. Order manual${admin ? ", chart utama, dan AI Autopilot" : " dan chart utama"} pindah ke instrumen ini. Posisi dan pending order yang sudah ada tidak berubah.`,
        facts: [
          { label: "Sekarang", value: from ?? "-" },
          { label: "Menjadi", value: sym },
        ],
        confirmLabel: "Jadikan aktif",
        danger: false,
        run: () =>
          act({
            slot: slots.account,
            sig: `instrumen:${sym}`,
            send: (key) => tradingApi.setInstrument(sym, key),
            done: `Instrumen aktif: ${sym}.`,
            unsure: "Periksa instrumen aktif di Terminal.",
            seen: () => symbolOf(status()?.instrument) === sym,
            all: true,
          }),
      });
    };

    const uses = admin ? "Order, chat AI, dan bot" : "Order dan bot";
    const accountsNow = () => qc.getQueryData<Awaited<ReturnType<typeof accountsApi.list>>>(keys.accounts);
    const pickProfile = (p: { id: string; name: string; detail: string }) => {
      const a = accountsNow()?.accounts.find((x) => x.id === p.id);
      if (!a) return;
      open({
        kind: "confirm",
        title: status()?.mode === "none" ? `Hubungkan ${p.name}?` : `Ganti ke ${p.name}?`,
        body:
          status()?.mode === "none"
            ? `${uses} memakai akun Exness ini.`
            : `Layar berpindah ke akun ini. Bot yang aktif di akun Exness lain tetap berjalan di latar belakang. ${admin ? "AI Autopilot dan batas" : "Batas"} risiko mengikuti simpanan akun ini.`,
        facts: [
          { label: "Profile", value: p.name },
          { label: "Akun", value: p.detail },
        ],
        ...(a.mode === "real" ? { acknowledge: "Saya paham akun ini memakai uang sungguhan." } : {}),
        confirmLabel: status()?.mode === "none" ? "Hubungkan" : "Ganti profile",
        danger: a.mode === "real",
        run: () =>
          act({
            slot: slots.account,
            sig: `profile:${p.id}`,
            send: (key) => accountsApi.activate(p.id, key),
            done: `Profile aktif: ${p.name}.`,
            unsure: "Periksa akun aktif sebelum membuka order.",
            all: true,
          }),
      });
    };

    /* Bot */
    const profileName = () => {
      const a = accountsNow();
      return a?.accounts.find((x) => x.isActive)?.alias ?? a?.envAccount?.alias ?? "Akun Exness";
    };
    const onDemo = () => isDemo(accountsNow());
    const start = (b: BotView, back: Panel | null) => {
      const bot = b.bot as PythonBotId;
      if (status()?.haltActive) return say(KILLED, true);
      open({
        kind: "confirm",
        title: `Jalankan ${nameOf(bot)}?`,
        body: `Bot akan mengirim order ke akun Exness tanpa bertanya lagi.${isCustom(bot) ? " Aturannya buatan Anda sendiri, jadi hasilnya juga keputusan Anda." : ""}`,
        facts: [
          { label: "Profile", value: profileName() },
          { label: "Instrumen", value: b.instruments.join(", ") || "Belum ada" },
        ],
        ...(onDemo() ? {} : { acknowledge: "Saya paham order ini memakai uang sungguhan." }),
        confirmLabel: "Jalankan",
        back,
        run: () =>
          act({
            slot: slots.bot(bot),
            sig: `nyala:${bot}`,
            send: (key) => botsApi.start(bot, "live", true, key),
            done: `${nameOf(bot)} berjalan.`,
            unsure: `Periksa status ${nameOf(bot)}.`,
          }),
      });
    };
    const toggleAi = (on: boolean) => {
      if (on && status()?.haltActive) return say(KILLED, true);
      void act({
        slot: slots.bot("ai_autopilot"),
        sig: `ai:${on}`,
        send: (key) => (on ? autopilotApi.start(key) : autopilotApi.stop(key)),
        done: on ? "AI Autopilot menyala." : "AI Autopilot dimatikan. Posisi terbuka tetap ada.",
        unsure: "Periksa status AI Autopilot.",
      });
    };
    const toggleBot = (b: BotView, on: boolean, back: Panel | null = null) => {
      if (b.bot === "ai_autopilot") return toggleAi(on);
      const bot = b.bot;
      if (on) return start(b, back);
      void act({
        slot: slots.bot(bot),
        sig: `mati:${bot}`,
        send: (key) => botsApi.stop(bot, key),
        done: `${nameOf(bot)} dimatikan. Posisi terbuka tetap ada.`,
        unsure: `Periksa status ${nameOf(bot)}.`,
      });
    };
    const pauseBot = (b: BotView) => {
      const bot = b.bot as PythonBotId;
      const paused = b.status === "PAUSED";
      void act({
        slot: slots.bot(bot),
        sig: `jeda:${bot}:${!paused}`,
        send: (key) => (paused ? botsApi.resume(bot, key) : botsApi.pause(bot, key)),
        done: paused ? `${nameOf(bot)} dilanjutkan.` : `${nameOf(bot)} dijeda. Posisi terbuka tetap dikelola.`,
        unsure: `Periksa status ${nameOf(bot)}.`,
      });
    };
    const setBotInstrument = (b: BotView, sym: Symbol4, on: boolean, back: Panel | null) => {
      const bot = b.bot as PythonBotId;
      const send = (confirmLive: boolean): Promise<boolean> =>
        act({
          slot: slots.bot(bot),
          sig: `instrumen:${bot}:${sym}:${on}:${confirmLive}`,
          send: (key) => botsApi.setInstrument(bot, sym, on, confirmLive, key),
          done: (r) => explainText(r.note ?? "") || `${sym} ${on ? "diaktifkan" : "dimatikan"} di ${nameOf(bot)}.`,
          unsure: `Periksa instrumen ${nameOf(bot)}.`,
          failed: (e) => {
            if (confirmLive || !(e instanceof ApiError) || e.code !== "live_confirmation_required") return false;
            open({
              kind: "confirm",
              title: `Aktifkan ${sym} di ${nameOf(bot)}?`,
              body: "Bot sedang berjalan dan akan mengirim order instrumen ini ke akun Exness tanpa bertanya lagi.",
              facts: [{ label: "Instrumen", value: sym }],
              ...(onDemo() ? {} : { acknowledge: "Saya paham order ini memakai uang sungguhan." }),
              confirmLabel: "Aktifkan",
              back,
              run: () => send(true),
            });
            return true;
          },
        });
      void send(false);
    };
    const setAiGuard = (b: BotView, on: boolean) => {
      const bot = b.bot as PythonBotId;
      void act({
        slot: slots.bot(bot),
        sig: `kawal:${bot}:${on}`,
        send: (key) => botsApi.setAiGuard(bot, on, key),
        done: on ? `AI Autopilot mengawal posisi ${nameOf(bot)}.` : `${nameOf(bot)} mengelola posisinya sendiri.`,
        unsure: `Periksa pengaturan ${nameOf(bot)}.`,
      });
    };
    const saveIntervals = (intervalSeconds: number, activePositionIntervalSeconds: number) =>
      act({
        slot: slots.bot("ai_autopilot"),
        sig: `interval:${intervalSeconds}:${activePositionIntervalSeconds}`,
        send: (key) => autopilotApi.configure({ intervalSeconds, activePositionIntervalSeconds }, key),
        done: "Interval AI Autopilot tersimpan.",
        unsure: "Periksa interval AI Autopilot.",
      });
    const saveLimits = (body: TradingRiskLimitsUpdate, done: string) =>
      act({
        slot: slots.limits,
        sig: JSON.stringify(body),
        send: (key) => tradingApi.saveLimits(body, key),
        done,
        unsure: "Periksa angka yang tersimpan.",
      });
    /** Jadwal memakai WIB, sama dengan jadwal bot lain. */
    const saveAiSchedule = (body: Parameters<typeof autopilotApi.configure>[0]) =>
      act({
        slot: slots.bot("ai_autopilot"),
        sig: `jadwal:${JSON.stringify(body)}`,
        send: (key) => autopilotApi.configure(body, key),
        done: "Jadwal AI Autopilot tersimpan.",
        unsure: "Periksa jadwal AI Autopilot.",
      });
    const saveBotConfig = (bot: PythonBotId, config: BotConfigPatch, done: string, back: Panel | null) => {
      const send = (confirmLive: boolean): Promise<boolean> =>
        act({
          slot: slots.bot(bot),
          sig: `setelan:${bot}:${JSON.stringify(config)}:${confirmLive}`,
          send: (key) => botsApi.saveConfig(bot, config, confirmLive, key),
          done,
          unsure: "Periksa angka yang tersimpan.",
          failed: (e) => {
            if (confirmLive || !(e instanceof ApiError) || e.code !== "live_confirmation_required") return false;
            open({
              kind: "confirm",
              title: `Longgarkan risiko ${nameOf(bot)}?`,
              body: "Bot sedang berjalan. Order berikutnya bisa memakai lot atau risiko yang lebih besar.",
              ...(onDemo() ? {} : { acknowledge: "Saya paham order ini memakai uang sungguhan." }),
              confirmLabel: "Simpan",
              back,
              run: () => send(true),
            });
            return true;
          },
        });
      return send(false);
    };
    /** Menjawab id bot yang tersimpan. Penolakan diserahkan ke dialog, supaya alasannya bisa dibaca lengkap. */
    const importBot = async (text: string, replace: PythonBotId | undefined, refused: (e: unknown) => void) => {
      let id: PythonBotId | null = null;
      const ok = await act({
        slot: slots.imports,
        sig: `impor:${replace ?? "baru"}:${text}`,
        send: (key) =>
          botsApi.importCustom(text, replace, key).then((r) => {
            id = r.botId;
            nameBot(r.botId, r.botName);
            return r;
          }),
        done: (r) => `${r.botName} tersimpan dan masih mati. Atur lot dan risikonya, lalu nyalakan.`,
        unsure: "Periksa daftar bot buatan sendiri.",
        failed: (e) => {
          refused(e);
          return true;
        },
      });
      return ok ? (id as PythonBotId | null) : null;
    };
    const deleteBot = (b: CustomBot) =>
      open({
        kind: "confirm",
        title: `Hapus ${b.botName}?`,
        body: "Aturan dan setelannya dihapus dari daftar. Riwayat trade tetap memakai nama bot ini. Ekspor dulu bila Anda masih memerlukan JSON-nya.",
        confirmLabel: "Hapus bot",
        back: { kind: "rules", bot: b.botId },
        run: async () => {
          const ok = await act({
            slot: slots.imports,
            sig: `hapus:${b.botId}`,
            send: (key) => botsApi.deleteCustom(b.botId, key),
            done: `${b.botName} dihapus.`,
            unsure: "Periksa daftar bot buatan sendiri.",
          });
          if (ok) close();
        },
      });
    /* Alarm yang tersimpan terlihat di chart dan daftar, jadi tidak diberi pesan. */
    const addAlarm = (sym: Symbol4, price: string) =>
      act({
        slot: slots.alarm("baru"),
        quick: true,
        only: [keys.alarms],
        sig: `alarm:${sym}:${price}`,
        send: (key) => tradingApi.addAlarm(sym, price, key),
        done: "",
        unsure: "Periksa daftar alarm.",
      });
    const moveAlarm = (id: string, price: string) =>
      act({
        slot: slots.alarm(id),
        quick: true,
        only: [keys.alarms],
        sig: `alarm:${id}:${price}`,
        send: (key) => tradingApi.moveAlarm(id, price, key),
        done: "",
        unsure: "Periksa daftar alarm.",
      });
    const removeAlarm = (id: string) =>
      act({
        slot: slots.alarm(id),
        quick: true,
        only: [keys.alarms],
        sig: `hapus-alarm:${id}`,
        send: (key) => tradingApi.removeAlarm(id, key),
        done: "",
        unsure: "Periksa daftar alarm.",
      });
    const setMarginAlarm = (level: number | null) =>
      act({
        slot: slots.marginAlarm,
        quick: true,
        only: [keys.alarms],
        sig: `margin:${level}`,
        send: (key) => tradingApi.setMarginAlarm(level, key),
        done: level === null ? "Peringatan margin dimatikan." : `Peringatan dikirim saat level margin turun ke ${level}%.`,
        unsure: "Periksa batas peringatan margin.",
      });
    const startReplay = (bot: PythonBotId, instrument: Symbol4, days: ReplayDays) =>
      act({
        slot: slots.replay,
        quick: true,
        only: [],
        sig: `uji:${bot}:${instrument}:${days}`,
        send: async (key) => qc.setQueryData(keys.replay(bot), await botsApi.startReplay(bot, { instrument, days }, key)),
        done: "",
        unsure: "Tutup lalu buka lagi panel ini.",
      });
    const cancelReplay = (bot: PythonBotId) =>
      act({
        slot: slots.replay,
        quick: true,
        only: [],
        sig: `batal-uji:${bot}`,
        send: async (key) => qc.setQueryData(keys.replay(bot), await botsApi.cancelReplay(bot, key)),
        done: "",
        unsure: "Tutup lalu buka lagi panel ini.",
      });
    const startReport = (instrument: Symbol4, days: ReplayDays) =>
      act({
        slot: slots.replay,
        quick: true,
        only: [],
        sig: `rapor:${instrument}:${days}`,
        send: async (key) => qc.setQueryData(keys.signalReport, await botsApi.startSignalReport({ instrument, days }, key)),
        done: "",
        unsure: "Muat ulang halaman ini.",
      });
    const cancelReport = () =>
      act({
        slot: slots.replay,
        quick: true,
        only: [],
        sig: "batal-rapor",
        send: async (key) => qc.setQueryData(keys.signalReport, await botsApi.cancelSignalReport(key)),
        done: "",
        unsure: "Muat ulang halaman ini.",
      });
    const scan = () => {
      if (status()?.haltActive) return say(KILLED, true);
      say("Analisa diminta. Hasilnya muncul di daftar keputusan.");
      void act({
        slot: slots.scan,
        send: autopilotApi.runNow,
        done: "Analisa selesai.",
        unsure: "Siklus mungkin masih berjalan di server.",
      });
    };

    /* Kill switch */
    const stopBots = () =>
      act({
        slot: slots.halt,
        sig: "jeda-semua",
        send: async (key) => {
          const r = await Promise.allSettled([botsApi.pauseAll(key), ...(admin ? [autopilotApi.stop(crypto.randomUUID())] : [])]);
          const bad = r.find((x) => x.status === "rejected");
          if (bad) throw bad.reason;
        },
        done: `Semua bot dijeda${admin ? " dan AI Autopilot dimatikan" : ""}. Posisi tetap terbuka.`,
        unsure: "Periksa status setiap bot.",
      });
    const killAll = () =>
      act({
        slot: slots.halt,
        sig: "tutup-semua",
        send: (key) => tradingApi.killSwitch(REASON, key),
        done: (r) => {
          const n = `${r.closedPositions} posisi ditutup, ${r.cancelledOrders} order dibatalkan.`;
          return r.errors?.length ? `${n} Sebagian gagal: ${explainText(r.errors.join("; "))}` : `Trading terkunci. ${n}`;
        },
        unsure: "Periksa posisi dan status kill switch.",
        seen: () => !!status()?.haltActive && !positions().length,
        all: true,
      });
    const unlock = () =>
      open({
        kind: "confirm",
        title: "Buka kunci trading?",
        body: "Bot tetap mati sampai Anda menyalakannya satu per satu.",
        confirmLabel: "Buka kunci",
        cancelLabel: "Tetap terkunci",
        danger: false,
        run: () =>
          act({
            slot: slots.halt,
            sig: "buka",
            send: (key) => tradingApi.resetKillSwitch(REASON, key),
            done: "Kunci trading dibuka.",
            unsure: "Periksa status kill switch.",
            seen: () => status()?.haltActive === false,
            all: true,
          }),
      });
    const halt = () => (status()?.haltActive ? unlock() : open({ kind: "stop" }));

    return {
      order,
      closePosition,
      closeBy,
      closeMany,
      setLevels,
      setTrailing,
      setScaleOut,
      editOrder,
      breakeven,
      cancel,
      activate,
      pickProfile,
      toggleBot,
      toggleAi,
      pauseBot,
      setBotInstrument,
      setAiGuard,
      saveIntervals,
      saveLimits,
      saveBotConfig,
      saveAiSchedule,
      importBot,
      deleteBot,
      addAlarm,
      moveAlarm,
      removeAlarm,
      setMarginAlarm,
      startReplay,
      cancelReplay,
      startReport,
      cancelReport,
      scan,
      stopBots,
      killAll,
      halt,
      reload,
    };
  }, [qc, say, open, close, admin]);
}
export type Actions = ReturnType<typeof useActions>;
