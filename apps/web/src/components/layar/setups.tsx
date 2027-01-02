"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { IconButton } from "@/components/ui/base";
import type { ChartGeometry, ChartPattern, Symbol4 } from "@/components/ui/types";
import type { TradingTimeframe } from "@/lib/api/types/trading";
import { alertStore, frozen, isDone, patternId, setupAt, useAlerts } from "@/lib/desk/alerts";
import type { Space } from "@/lib/desk/drawings";
import { patternsIn } from "@/lib/desk/layers";
import { outcomeOf, type Setup, type SetupState } from "@/lib/desk/setup";
import { unlock } from "@/lib/desk/sound";
import { clock } from "@/lib/format";
import type { Feed } from "./alerts";

export interface ShownSetup extends Setup {
  state: SetupState;
  /** Candle tempat setup selesai. Null selama masih berjalan. */
  end: number | null;
}
const STATE: Record<SetupState, string> = {
  open: "berjalan",
  be: "sudah sampai BE",
  tp: "kena TP",
  sl: "kena SL",
  even: "keluar di BE",
  expired: "lewat waktu",
};
const SIZE = 44;

/** Pola yang bisa ditekan: lonceng selama menunggu konfirmasi, kotak entry, SL, BE, dan TP setelahnya. */
export function useSetups({
  sym,
  tf,
  space = "",
  main,
  dense,
  say,
  ...feed
}: Feed & {
  sym: Symbol4;
  tf: TradingTimeframe;
  space?: Space;
  /** Chart utama. Kotak layar pantau tidak mengubah chart yang dipantau. */
  main: boolean;
  /** Chart ponsel: penjelasannya dipersingkat. */
  dense: boolean;
  say: (text: string, long?: boolean) => unknown;
}) {
  const { candles, full, spread, walls } = feed;
  const store = alertStore(space);
  const { all, watch, setups } = useAlerts(space);
  const [picked, setPicked] = useState<string | null>(null);
  const [hover, setHover] = useState<string | null>(null);
  const leave = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(leave.current), []);
  const point = (id: string | null) => {
    clearTimeout(leave.current);
    if (id) setHover(id);
    else leave.current = setTimeout(() => setHover(null), 300);
  };
  useEffect(() => {
    setPicked(null);
    setHover(null);
  }, [sym, tf]);
  useEffect(() => {
    if (main) alertStore(space).set({ view: { sym, tf } });
  }, [main, space, sym, tf]);

  const { levels, patterns } = useMemo(
    () => patternsIn(full, candles, tf, undefined, { spread, walls, sym }),
    [full, candles, tf, spread, walls, sym],
  );
  const idOf = (p: ChartPattern) => patternId({ sym, tf }, candles[p.at]!.t!, p.side);
  const at = picked ?? hover;
  const p = at ? patterns.find((q) => idOf(q) === at) : undefined;
  /* Pola yang dipilih saat menunggu langsung menampilkan kotaknya begitu terkonfirmasi. */
  const ready = !!picked && p?.state === "ok" && !setups[picked];
  useEffect(() => {
    if (ready && p) frozen(space, picked, candles, p, levels, spread);
  }, [ready, p, space, picked, candles, levels, spread]);
  const setup = picked && p?.state === "ok" ? setups[picked] : undefined;
  const shown = useMemo<ShownSetup | null>(() => (setup ? { ...setup, ...outcomeOf(setup, candles) } : null), [setup, candles]);

  /** Pola yang setup-nya sudah selesai diredupkan, kecuali yang sedang dibuka. */
  const aged = (list: ChartPattern[]) =>
    list.map((q) => {
      const id = idOf(q);
      if (q.state !== "ok") return q;
      /* Namanya sudah ada di kartu setup. */
      if (id === picked) return { ...q, text: "" };
      const s = setupAt(space, id, candles, q, levels, spread);
      return s && isDone(outcomeOf(s, candles).state) ? { ...q, done: true } : q;
    });

  const bell = (id: string, q: ChartPattern, phase: "wait" | SetupState) => {
    const on = all || !!watch[id];
    const toggle = () => {
      unlock();
      if (all) return void say("Semua pola sudah diberitahukan. Matikan di pengaturan chart.", true);
      const now = store.read().watch;
      const off = !!now[id];
      const rest = Object.entries(now).filter(([k]) => k !== id);
      const entry = { sym, tf, time: candles[q.at]!.t!, name: q.text ?? q.label, phase };
      store.set({ watch: Object.fromEntries(off ? rest : [...rest, [id, entry]]) });
      say(
        off
          ? "Notifikasi dimatikan untuk pola ini."
          : phase === "wait"
            ? "Anda diberi tahu saat pola ini terkonfirmasi atau batal, selama aplikasi terbuka."
            : "Anda diberi tahu saat BE, TP, atau SL tersentuh dan saat tidak berlaku lagi, selama aplikasi terbuka.",
        true,
      );
    };
    return (
      <IconButton
        variant="ghost"
        icon="bell"
        label={on ? "Matikan notifikasi pola" : "Beri tahu saya"}
        active={on}
        onClick={toggle}
      />
    );
  };

  const layer = (g: ChartGeometry) => {
    const marks = (g.patterns ?? []).filter((m) => m.q.state === "wait" || m.q.state === "ok");
    const mark = p && marks.find((m) => idOf(m.q) === at);
    const name = p?.text ?? p?.label;
    /* Tidak pernah menutupi penandanya sendiri. */
    const above = !!mark && mark.y - 66 > g.top && (p?.side === "sell" || mark.y + 66 > g.height);
    /* Kartu berada di sisi SL, supaya tidak menutupi TP. */
    const low = shown?.side === "buy";
    const statusGlyph = { pass: "✓", warn: "!", fail: "×" } as const;
    return (
      <>
        {marks.map((m) => {
          const id = idOf(m.q);
          /* Pola yang berdekatan berbagi tempat, jadi yang ditekan selalu yang terlihat. */
          const near = Math.min(
            SIZE,
            ...marks.filter((o) => o !== m).map((o) => Math.max(Math.abs(o.x - m.x), Math.abs(o.y - m.y))),
          );
          const size = Math.max(16, near);
          return (
            <button
              key={id}
              type="button"
              className="nx-pat"
              aria-label={`${m.q.text || name} ${clock(candles[m.q.at]!.t! * 1000)}, ${m.q.state === "ok" ? (m.q.done ? "selesai, tampilkan hasilnya" : "tampilkan SL dan TP") : "menunggu konfirmasi"}`}
              aria-pressed={picked === id}
              style={{ left: m.x - size / 2, top: m.y - size / 2, width: size, height: size }}
              onPointerEnter={(e) => e.pointerType === "mouse" && point(id)}
              onPointerLeave={() => point(null)}
              onClick={(e) => {
                e.stopPropagation();
                setHover(null);
                setPicked(picked === id ? null : id);
              }}
            />
          );
        })}
        {mark && at && p.state === "wait" ? (
          <div
            className="nx-patpop"
            role="group"
            aria-label={`${name}, menunggu konfirmasi`}
            style={{
              left: Math.max(4, Math.min(mark.x - 90, g.width - 184)),
              top: above ? mark.y - 62 : mark.y + 14,
            }}
            onPointerEnter={() => point(at)}
            onPointerLeave={() => point(null)}
            onClick={(e) => e.stopPropagation()}
          >
            <span className="nx-grow">
              <b>{name}</b>
              <span>menunggu konfirmasi multi-faktor</span>
            </span>
            {bell(at, p, "wait")}
          </div>
        ) : null}
        {shown && picked && p ? (
          <div
            className="nx-setup"
            role="group"
            aria-label={`Setup ${shown.name}`}
            style={low ? { bottom: `calc(100% - ${g.height - 6}px)` } : { top: g.top + 4 }}
            onClick={(e) => e.stopPropagation()}
          >
            <header>
              <b className="nx-grow">
                {shown.name} · {STATE[shown.state]}
              </b>
              {shown.grade ? (
                <span className="nx-grade" data-grade={shown.grade}>
                  {shown.grade}
                  {shown.score != null ? ` · ${shown.score}` : ""}
                </span>
              ) : null}
              {isDone(shown.state) ? null : bell(picked, p, shown.state)}
              <IconButton variant="ghost" icon="close" label="Tutup setup" onClick={() => setPicked(null)} />
            </header>
            <p>
              SL di balik {shown.behind ?? "ujung pola"}. TP{" "}
              {shown.target
                ? `di depan ${shown.target}`
                : dense
                  ? "2x jarak SL"
                  : "2x jarak SL, karena tidak ada level kuat yang pas"}
              .{shown.block ? ` Ada ${shown.block} sebelum BE${dense ? "" : ", harga bisa tertahan di sana"}.` : ""}
            </p>
            {shown.factors?.length && dense ? (
              /* Di chart kecil daftarnya menutupi garis SL, jadi hanya yang belum lolos disebut. */
              <p>
                {shown.factors.filter((f) => f.status === "pass").length} dari {shown.factors.length} faktor lolos
                {shown.factors.some((f) => f.status !== "pass")
                  ? `. Belum: ${shown.factors
                      .filter((f) => f.status !== "pass")
                      .map((f) => f.label)
                      .join(", ")}`
                  : ""}
                .
              </p>
            ) : shown.factors?.length ? (
              <ul className="nx-factors" aria-label="Faktor konfirmasi">
                {shown.factors.map((f) => (
                  <li key={f.id} data-status={f.status}>
                    <i aria-hidden>{statusGlyph[f.status]}</i>
                    <b>{f.label}</b>
                    <span>{f.detail}</span>
                  </li>
                ))}
              </ul>
            ) : null}
          </div>
        ) : null}
      </>
    );
  };
  /* Ruang di balik SL disediakan untuk kartunya, supaya kartu tidak menutupi label dan penanda. Di balik TP ada
     ruang untuk namanya. */
  const fit = shown
    ? [shown.tp + (shown.tp - shown.sl) * (dense ? 0.12 : 0.08), shown.sl - (shown.tp - shown.sl) * (dense ? (shown.factors?.length ? 1 : 0.72) : 0.46)]
    : [];
  return { shown, fit, aged, layer };
}
