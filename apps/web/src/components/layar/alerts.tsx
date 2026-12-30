"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Button, Icon, IconButton, Switch } from "@/components/ui/base";
import type { Candle, Symbol4 } from "@/components/ui/types";
import type { TradingCandlesWithStructures, TradingTimeframe } from "@/lib/api/types/trading";
import {
  alertOf,
  alertStore,
  frozen,
  hintAlert,
  hintOn,
  isDone,
  patternId,
  phaseOf,
  useAlerts,
  type Alert,
  type Pair,
  type Phase,
  type Watch,
} from "@/lib/desk/alerts";
import type { Space } from "@/lib/desk/drawings";
import { patternsIn } from "@/lib/desk/layers";
import type { Signal } from "@/lib/desk/signal";
import { play, preview, TONES, unlock } from "@/lib/desk/sound";

export interface Feed {
  candles: Candle[];
  full: Pick<TradingCandlesWithStructures, "dailyPivot" | "structures" | "economicCalendar"> | undefined;
  spread: number;
  digits: number;
  walls?: { side: "buy" | "sell"; price: number; size: number }[];
}
export type UseFeed = (sym: Symbol4, tf: TradingTimeframe) => Feed;
export type Push = (a: Omit<Alert, "id">) => void;

/** Harga tutup dari tik bisa berbeda tipis dari candle server, jadi hasil konfirmasi ditunggu sampai candle dimuat ulang. */
const STEADY = 16_000;
const SHOW = 12_000;

/** Memantau satu chart. Tetap berjalan walaupun pengguna sedang melihat chart atau halaman lain. */
function Watcher({ sym, tf, space, useFeed, push }: Pair & { space: Space; useFeed: UseFeed; push: Push }) {
  const { candles, full, spread, digits, walls } = useFeed(sym, tf);
  const found = useMemo(
    () => patternsIn(full, candles, tf, undefined, { spread, walls, sym }),
    [full, candles, tf, spread, walls, sym],
  );
  const steady = useRef(new Map<string, { phase: Phase | null; since: number }>());
  const known = useRef<Set<string> | null>(null);

  const check = useCallback(() => {
    if (!candles.length) return;
    const store = alertStore(space);
    const { all, strongOnly, view, watch, setups } = store.read();
    const next = new Map<string, Watch>(Object.entries(watch));
    const pair = { sym, tf };
    const ids = new Map(found.patterns.map((p) => [patternId(pair, candles[p.at]!.t!, p.side), p]));
    if (all && view?.sym === sym && view.tf === tf)
      for (const [id, p] of ids) {
        /* Yang sudah selesai saat halaman dibuka tidak diberitahukan. Yang baru saja selesai tetap masuk. */
        const fresh = known.current && !known.current.has(id) && p.at + 2 === candles.length - 1;
        if (!next.has(id) && (p.state === "wait" || fresh))
          next.set(id, { ...pair, time: candles[p.at]!.t!, name: p.text ?? p.label, phase: "wait", auto: true });
      }
    known.current = new Set([...(known.current ?? []), ...ids.keys()]);

    for (const [id, w] of [...next]) {
      if (w.sym !== sym || w.tf !== tf) continue;
      const p = ids.get(id);
      const kept = setups[id];
      if (w.phase === "wait") {
        const now = p?.state === "ok" ? "open" : p?.state === "fail" ? "fail" : p ? "wait" : null;
        if (now === "wait") {
          steady.current.delete(id);
          continue;
        }
        const seen = steady.current.get(id);
        if (seen?.phase !== now) steady.current.set(id, { phase: now, since: Date.now() });
        if (seen?.phase !== now || Date.now() - seen.since < STEADY) continue;
        steady.current.delete(id);
        if (w.auto && strongOnly && now === "open" && p?.grade !== "A+") {
          next.delete(id);
          continue;
        }
        const s = now === "open" && p ? frozen(space, id, candles, p, found.levels, spread) : null;
        const note = now && alertOf(w, now, s, digits);
        if (note) push(note);
        if (s) next.set(id, { ...w, name: s.name, phase: "open" });
        else next.delete(id);
        continue;
      }
      const to = phaseOf(p, kept, candles);
      const note = to && alertOf(w, to, kept ?? null, digits);
      if (note) push(note);
      if (!to || isDone(to)) next.delete(id);
      else if (to !== w.phase) next.set(id, { ...w, phase: to });
    }
    const now = store.read().watch;
    if (Object.keys(now).length !== next.size || [...next].some(([id, w]) => now[id] !== w))
      store.set({ watch: Object.fromEntries(next) });
  }, [candles, found, sym, tf, space, spread, digits, push]);

  const latest = useRef(check);
  useEffect(() => {
    latest.current = check;
    check();
  }, [check]);
  useEffect(() => {
    const t = setInterval(() => latest.current(), 5000);
    return () => clearInterval(t);
  }, []);
  return null;
}

/** Rekomendasi Entry pada instrumen yang terakhir dilihat. `useSignal` menjawab undefined selama belum ada jawaban. */
export type UseHint = (sym: Symbol4) => { signal: Signal | null | undefined; digits: number };
function HintWatcher({ sym, useHint, push }: { sym: Symbol4; useHint: UseHint; push: Push }) {
  const { signal, digits } = useHint(sym);
  const before = useRef<Signal | null | undefined>(undefined);
  useEffect(() => {
    if (signal === undefined) return;
    const old = before.current;
    /* Yang sudah selesai menurut harga tidak dibuka lagi oleh hitungan server berikutnya. */
    if (old && signal && old.at === signal.at && old.side === signal.side && old.state !== "open") return;
    before.current = signal;
    const note = hintAlert(old, signal, sym, digits);
    if (note) push(note);
  }, [signal, sym, digits, push]);
  return null;
}

const ICON = { open: "check", loss: "trend-down", profit: "trend-up" } as const;

/** Pemantau dan tampilan notifikasi. Dipasang sekali di luar halaman, untuk pemilik dan untuk tamu secara terpisah. */
export function Alerts({
  space = "",
  useFeed,
  useHint,
  extra,
}: {
  space?: Space;
  useFeed: UseFeed;
  useHint: UseHint;
  extra?: (push: Push) => ReactNode;
}) {
  const saved = useAlerts(space);
  const { all, view, watch } = saved;
  const [list, setList] = useState<Alert[]>([]);
  const last = useRef(0);
  const drop = useCallback((id: number) => setList((l) => l.filter((a) => a.id !== id)), []);
  const push = useCallback<Push>(
    (a) => {
      const id = ++last.current;
      setList((l) => [...l.slice(-2), { ...a, id }]);
      setTimeout(() => drop(id), SHOW);
      if (alertStore(space).read().sound) play(a.tone);
    },
    [drop, space],
  );
  useEffect(() => {
    window.addEventListener("pointerdown", unlock);
    return () => window.removeEventListener("pointerdown", unlock);
  }, []);
  const pairs = new Map(
    [...(all && view && view.tf !== "M1" ? [view] : []), ...Object.values(watch)].map((p) => [`${p.sym}${p.tf}`, p]),
  );
  return (
    <>
      {[...pairs].map(([key, { sym, tf }]) => (
        <Watcher key={key} sym={sym} tf={tf} space={space} useFeed={useFeed} push={push} />
      ))}
      {view && hintOn(saved, space) ? <HintWatcher key={view.sym} sym={view.sym} useHint={useHint} push={push} /> : null}
      {extra?.(push)}
      <div className="nx-alerts" role="status">
        {list.map((a) => (
          <div key={a.id} className="nx-alert" data-tone={a.tone}>
            <Icon name={ICON[a.tone]} size={20} />
            <span className="nx-grow">
              <b className="label">{a.title}</b>
              <span className="caption nx-num">{a.text}</span>
            </span>
            <IconButton variant="ghost" icon="close" label="Tutup notifikasi" onClick={() => drop(a.id)} />
          </div>
        ))}
      </div>
    </>
  );
}

export function AlertSettings({ space = "", sound, hinted = true }: { space?: Space; sound: string; hinted?: boolean }) {
  const s = useAlerts(space);
  const { set } = alertStore(space);
  return (
    <>
      <Switch
        label="Beri tahu semua pola"
        hint="Di chart yang terakhir dibuka, selama aplikasi terbuka"
        checked={s.all}
        onChange={(all) => set({ all })}
      />
      <Switch
        label="Hanya sinyal terkuat (A+)"
        hint="Saring notifikasi pola otomatis khusus skor ≥ 85"
        disabled={!s.all}
        checked={s.all && s.strongOnly}
        onChange={(strongOnly) => set({ strongOnly })}
      />
      {hinted ? (
        <Switch
          label="Beri tahu Rekomendasi Entry"
          hint={s.feature ? "Setup baru, kena TP atau SL, dan tidak berlaku lagi" : "Nyalakan dulu Rekomendasi Entry di chart"}
          disabled={!s.feature}
          checked={hintOn(s, space)}
          onChange={(hint) => set({ hint })}
        />
      ) : null}
      <Switch label="Suara notifikasi" hint={sound} checked={s.sound} onChange={(v) => set({ sound: v })} />
      <div className="nx-tones" role="group" aria-label="Coba suara">
        {TONES.map((t) => (
          <Button
            key={t.id}
            variant="neutral"
            size="s"
            aria-label={`Coba suara ${t.label}: ${t.hint}`}
            onClick={() => preview(t.id)}
          >
            {t.label}
          </Button>
        ))}
      </div>
    </>
  );
}
