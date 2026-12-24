"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useMemo } from "react";
import type { Symbol4 } from "@/components/ui/types";
import { BOTS } from "@/components/ui/base";
import { accountsApi } from "@/lib/api/accounts";
import { botsApi } from "@/lib/api/bots";
import { AccessExpiredError, ApiError } from "@/lib/api/http";
import { autopilotApi, tradingApi } from "@/lib/api/trading";
import type { BotRunMode, PythonBotId } from "@/lib/api/types/bots";
import type { TradingOrdersResponse, TradingPosition, TradingPositionsResponse, TradingStatus } from "@/lib/api/types/trading";
import { DEMO_ID, ENV_ID, type BotKey, type BotView } from "@/lib/desk/account";
import { accepted, draftMode, submit, type Outcome } from "@/lib/desk/act";
import { ownerOf, symbolOf } from "@/lib/desk/base";
import { keys } from "@/lib/desk/keys";
import { markAccessExpired } from "@/lib/desk/link";
import type { PositionView } from "@/lib/desk/orders";
import { explain, explainText } from "@/lib/desk/reasons";
import { lot } from "@/lib/format";
import { useUi, type Panel } from "./ui-state";

type Side = "buy" | "sell";
export interface NewOrder {
  sym: Symbol4;
  side: Side;
  type: "market" | "limit" | "stop";
  volume: string;
  /** Harga tunggu untuk limit dan stop. */
  price?: string;
  stopLoss: string;
  takeProfit: string;
}
const SIDE = { buy: "Buy", sell: "Sell" } as const;
const KILLED = "Kill switch aktif. Buka kunci trading dulu.";
const UNSURE = "Server tidak menjawab, jadi hasilnya belum pasti.";
const REASON = "Dari Nyxholm Trading";
/** Pemeriksaan tambahan setelah jawaban hilang. */
const RECHECKS = 2;
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const nameOf = (b: BotKey) => BOTS[b].name;
/** Slot per hal yang diubah. Dua aksi pada hal yang sama tidak pernah berjalan bersamaan. */
export const slots = {
  order: "order",
  position: (id: string) => `posisi:${id}`,
  pending: (id: string) => `order:${id}`,
  account: "akun",
  bot: (b: BotKey) => `bot:${b}`,
  scan: "scan",
  halt: "halt",
};

/** Semua aksi yang mengubah akun, order, atau bot. Tampilan dan kuncinya diatur oleh pemanggil. */
export function useActions() {
  const qc = useQueryClient();
  const { say, open } = useUi();
  return useMemo(() => {
    /* Dibatasi supaya tombol tidak terkunci lama saat jaringan lambat. */
    const reload = (all?: boolean) =>
      Promise.race([qc.invalidateQueries(all ? {} : { queryKey: keys.live }), sleep(5000)]).catch(() => undefined);

    /**
     * Kirim satu aksi, muat ulang data, lalu laporkan hasilnya. `seen` memeriksa apakah aksi yang
     * jawabannya hilang ternyata sudah berlaku. Menjawab true hanya bila aksi pasti berhasil.
     */
    async function act<R>(o: {
      slot: string;
      sig?: string;
      send: (key: string) => Promise<R>;
      done: string | ((r: R) => string);
      unsure: string;
      seen?: () => boolean;
      all?: boolean;
      failed?: (e: unknown) => boolean;
    }): Promise<boolean> {
      let found = false;
      const out: Outcome<R> = await submit(o.slot, o.sig ?? o.slot, o.send, async (r) => {
        await reload(o.all);
        /* Engine bisa masih memegang daftar lama sesaat setelah broker mengeksekusi, jadi diperiksa beberapa kali. */
        for (let i = 0; r.state === "unsure" && o.seen && !(found = o.seen()) && i < RECHECKS; i++) {
          await sleep(1200);
          await reload(o.all);
        }
        return found;
      });
      if (out.state === "ok") {
        void sleep(1500).then(() => reload());
        const text = typeof o.done === "string" ? o.done : o.done(out.value);
        say(text, text.length > 80);
      } else if (out.state === "unsure") {
        if (found) say("Jawaban server terputus, tetapi aksi ini sudah berlaku.", true);
        else {
          const why = out.error instanceof ApiError && out.error.code === "broker_upstream_error" ? ` ${out.error.message}` : "";
          say(`${UNSURE}${why} ${o.unsure}`, true);
        }
      } else if (out.state === "failed") {
        if (out.error instanceof AccessExpiredError) markAccessExpired();
        if (!o.failed?.(out.error)) say(explain(out.error), true);
      }
      return out.state === "ok" || found;
    }
    const positions = () => qc.getQueryData<TradingPositionsResponse>(keys.positions)?.items ?? [];
    const pendings = () => qc.getQueryData<TradingOrdersResponse>(keys.orders)?.items ?? [];
    const status = () => qc.getQueryData<TradingStatus>(keys.status);
    const held = (id: string) => positions().find((p) => p.id === id);

    const order = (o: NewOrder) => {
      const known = new Set([...positions(), ...pendings()].map((p) => p.id));
      const what = `${SIDE[o.side]}${o.type === "market" ? "" : o.type === "limit" ? " Limit" : " Stop"} ${lot(o.volume)} lot ${o.sym}`;
      const levels = { stopLoss: o.stopLoss, takeProfit: o.takeProfit };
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
        done: (a) =>
          a.status === "accepted"
            ? `${what} terkirim. Menunggu konfirmasi broker.`
            : o.type === "market"
              ? `${what} terisi.`
              : `${what} dipasang.`,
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

    const closePosition = (p: PositionView) =>
      act({
        slot: slots.position(p.id),
        sig: `tutup:${p.id}`,
        send: (key) => accepted(tradingApi.closePosition(p.id, key)),
        done: (a) => (a.status === "accepted" ? `Penutupan ${p.symbol} terkirim.` : `Posisi ${p.symbol} ditutup.`),
        unsure: `Periksa apakah posisi ${p.symbol} masih terbuka.`,
        seen: () => !held(p.id),
      });

    const setLevels = (p: TradingPosition, stopLoss: string, takeProfit: string | null, done: string) =>
      act({
        slot: slots.position(p.id),
        sig: `level:${p.id}:${stopLoss}:${takeProfit}`,
        send: (key) =>
          accepted(
            p.sltpOrderId
              ? tradingApi.modifyOrder(p.sltpOrderId, { stopLoss, takeProfit }, key)
              : tradingApi.placeOrder(
                  { instrument: p.instrument, orderType: "sltp", positionId: p.id, stopLoss, takeProfit },
                  key,
                ),
          ),
        done: (a) => (a.status === "accepted" ? "Perubahan SL dan TP terkirim." : done),
        unsure: "Periksa SL dan TP di kartu posisi.",
        seen: () => {
          const now = held(p.id);
          const same = (a?: string | null, b?: string | null) => (a && b ? Number(a) === Number(b) : !a && !b);
          return !!now && same(now.stopLoss, stopLoss) && same(now.takeProfit, takeProfit);
        },
      });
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
        done: `Order ${sym} dibatalkan.`,
        unsure: "Periksa daftar order.",
        seen: () => !pendings().some((o) => o.id === id),
      });

    const activate = (sym: Symbol4) => {
      const from = symbolOf(status()?.instrument);
      open({
        kind: "confirm",
        title: `Jadikan ${sym} aktif?`,
        body: "Instrumen aktif berlaku untuk seluruh sistem. Order manual, chart utama, dan AI Autopilot pindah ke instrumen ini. Harus tidak ada posisi atau pending order.",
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

    const pickProfile = (p: { id: string; name: string; detail: string }) => {
      const demo = p.id === DEMO_ID;
      const known = p.id === ENV_ID || p.id === "real";
      const now = status()?.mode;
      open({
        kind: "confirm",
        title: `Ganti ke ${p.name}?`,
        body: demo
          ? "Order dan chat AI pindah ke simulator. AI Autopilot dimatikan. Posisi di akun Exness tetap terbuka di broker."
          : now === "real"
            ? "Order, chat AI, dan bot mode Live pindah ke akun ini. Posisi di akun sebelumnya tetap terbuka di broker. AI Autopilot dan batas risiko mengikuti simpanan akun ini."
            : "Order, chat AI, dan bot mode Live memakai akun Exness ini. AI Autopilot dimatikan. Posisi di simulator tidak ikut pindah.",
        facts: [
          { label: "Profile", value: p.name },
          { label: "Akun", value: p.detail },
        ],
        ...(demo ? {} : { acknowledge: "Saya paham akun ini memakai uang sungguhan." }),
        confirmLabel: "Ganti profile",
        danger: !demo,
        run: () =>
          act({
            slot: slots.account,
            sig: `profile:${p.id}`,
            send: async (key) => {
              if (demo) return tradingApi.setMode("demo_sim", key);
              if (!known) await accountsApi.activate(p.id, key);
              const s = known ? status() : await tradingApi.status();
              return s?.mode === "real" ? s : tradingApi.setMode("real", crypto.randomUUID());
            },
            done: `Profile aktif: ${p.name}.`,
            unsure: "Periksa akun aktif sebelum membuka order.",
            all: true,
          }),
      });
    };

    /* Bot */
    const profileName = () => {
      const a = qc.getQueryData<Awaited<ReturnType<typeof accountsApi.list>>>(keys.accounts);
      return a?.accounts.find((x) => x.isActive)?.alias ?? a?.envAccount?.alias ?? "Akun Exness";
    };
    const start = (bot: PythonBotId, mode: BotRunMode, confirmLive: boolean) =>
      act({
        slot: slots.bot(bot),
        sig: `nyala:${bot}:${mode}`,
        send: (key) => botsApi.start(bot, mode, confirmLive, key),
        done: () => {
          draftMode(bot, null);
          const real = status()?.mode === "real";
          return `${nameOf(bot)} berjalan di mode ${mode === "live" ? "Live" : mode === "demo_sim" ? "Demo Sim" : "Shadow"}.${
            mode === "demo_sim" && real ? " Bot ini baru membuka order setelah profile diganti ke Demo Simulator." : ""
          }`;
        },
        unsure: `Periksa status ${nameOf(bot)}.`,
      });
    const startAs = (b: BotView, mode: BotRunMode, back: Panel | null) => {
      const bot = b.bot as PythonBotId;
      if (status()?.haltActive) return say(KILLED, true);
      if (mode !== "live") return void start(bot, mode, false);
      if (status()?.mode !== "real") return say("Mode Live butuh profile akun Exness. Ganti profile dulu.", true);
      open({
        kind: "confirm",
        title: `Jalankan ${nameOf(bot)} di mode live?`,
        body: "Bot akan mengirim order ke akun Exness tanpa bertanya lagi.",
        facts: [
          { label: "Profile", value: profileName() },
          { label: "Instrumen", value: b.instruments.join(", ") || "Belum ada" },
        ],
        acknowledge: "Saya paham order ini memakai uang sungguhan.",
        confirmLabel: "Jalankan live",
        back,
        run: () => start(bot, "live", true),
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
      if (on) return startAs(b, b.mode ?? "shadow", back);
      void act({
        slot: slots.bot(bot),
        sig: `mati:${bot}`,
        send: (key) => botsApi.stop(bot, key),
        done: `${nameOf(bot)} dimatikan. Posisi terbuka tetap ada.`,
        unsure: `Periksa status ${nameOf(bot)}.`,
      });
    };
    const setBotMode = (b: BotView, mode: BotRunMode, back: Panel | null) => {
      if (b.enabled) return startAs(b, mode, back);
      draftMode(b.bot as PythonBotId, mode);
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
              body: "Bot berjalan di mode Live dan akan mengirim order instrumen ini ke akun Exness tanpa bertanya lagi.",
              facts: [{ label: "Instrumen", value: sym }],
              acknowledge: "Saya paham order ini memakai uang sungguhan.",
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
          const r = await Promise.allSettled([botsApi.pauseAll(key), autopilotApi.stop(crypto.randomUUID())]);
          const bad = r.find((x) => x.status === "rejected");
          if (bad) throw bad.reason;
        },
        done: "Semua bot dijeda dan AI Autopilot dimatikan. Posisi tetap terbuka.",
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
      setLevels,
      breakeven,
      cancel,
      activate,
      pickProfile,
      toggleBot,
      toggleAi,
      setBotMode,
      pauseBot,
      setBotInstrument,
      setAiGuard,
      saveIntervals,
      scan,
      stopBots,
      killAll,
      halt,
      reload,
    };
  }, [qc, say, open]);
}
export type Actions = ReturnType<typeof useActions>;
