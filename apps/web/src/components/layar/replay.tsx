"use client";

import { useState } from "react";
import { Button, Icon, Segmented } from "@/components/ui";
import { cx } from "@/components/ui/base";
import { botOf } from "@/components/ui/bot-id";
import type { PythonBotId, ReplayDays, ReplayResult, ReplayTrade } from "@/lib/api/types/bots";
import type { Symbol4 } from "@/components/ui/types";
import { useBusy } from "@/lib/desk/act";
import { digitsOf, SYMBOLS, usd, type Desk } from "@/lib/desk/base";
import { useActiveSymbol, useBots, useDesk, useReplay } from "@/lib/desk/data";
import { useOffline } from "@/lib/desk/views";
import { EMPTY, price, tone } from "@/lib/format";
import { slots, useActions } from "./actions";
import { CardHead, Empty, Load } from "./parts";
import { useUi } from "./ui-state";

const DAYS = [7, 14, 30] as const;
const PHASE = { candle: "Mengambil candle dari Exness", uji: "Menjalankan aturan bot" };
const OUT: Record<ReplayTrade["outcome"], string> = { tp: "Kena TP", sl: "Kena SL", timeout: "Batas waktu", bot: "Ditutup bot", open: "Masih terbuka" };
const DATE = new Intl.DateTimeFormat("id-ID", { day: "numeric", month: "short", timeZone: "Asia/Jakarta" });
const WHEN = new Intl.DateTimeFormat("id-ID", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "Asia/Jakarta" });
const num = (v: number | null | undefined, digits: number) => (v === null || v === undefined ? EMPTY : price(v, digits));

/** Aturan bot dijalankan atas candle lama di server. Tidak ada order yang dikirim. */
export function Replay({ bot }: { bot: PythonBotId }) {
  const { close } = useUi();
  const q = useReplay(bot);
  const act = useActions();
  const lock = useOffline();
  const busy = useBusy().has(slots.replay);
  const active = useActiveSymbol();
  const mine = useBots().data?.items.find((b) => b.botId === bot)?.activeInstruments ?? [];
  const [own, setSym] = useState<Symbol4 | null>(null);
  const [days, setDays] = useState<ReplayDays>(7);
  const sym = own ?? SYMBOLS.find((s) => mine.includes(s)) ?? active ?? "XAUUSD";
  const d = q.data;
  const run = d?.running;
  const here = run?.botId === bot;
  return (
    <section className="nx-card">
      <CardHead title={`Uji ${botOf(bot).name} di data lampau`} close={close} label="Tutup panel" />
      <p className="caption nx-muted">Aturan dan setelan bot yang sekarang dijalankan atas candle asli Exness. Tidak ada order yang dikirim.</p>
      <Segmented variant="quiet" size="s" label="Instrumen uji" options={SYMBOLS.map((s) => ({ value: s, label: s }))} value={sym} onChange={setSym} />
      <Segmented
        variant="quiet"
        size="s"
        label="Rentang uji"
        options={DAYS.map((n) => ({ value: String(n), label: `${n} hari` }))}
        value={String(days)}
        onChange={(n) => setDays(Number(n) as ReplayDays)}
      />
      <Load name="Uji data lampau" as="lines" of={q}>
        {run ? (
          <div className="nx-form" role="status">
            <p className="label nx-num">
              {here ? `${PHASE[run.phase]}, ${Math.round(run.progress * 100)}%` : `${botOf(run.botId as PythonBotId).name} sedang diuji. Tunggu sampai selesai.`}
            </p>
            {here ? (
              <>
                <progress className="nx-progress" aria-label="Kemajuan uji" max={1} value={run.progress} />
                <p className="caption nx-muted">Bisa berjalan beberapa menit. Panel ini boleh ditutup.</p>
                <Button variant="neutral" block loading={busy} disabled={!!lock || busy} onClick={() => void act.cancelReplay(bot)}>
                  Batalkan uji
                </Button>
              </>
            ) : null}
          </div>
        ) : (
          <Button block loading={busy} disabled={!!lock || busy} onClick={() => void act.startReplay(bot, sym, days)}>
            Mulai uji
          </Button>
        )}
        {lock ? <p className="caption nx-muted">{lock}</p> : null}
        {d?.error ? (
          <p role="alert" className="label nx-down">
            {d.error}
          </p>
        ) : null}
        {d?.result && !here ? <Result r={d.result} /> : null}
        {d ? (
          <details className="nx-more">
            <summary className="label">Yang tidak ikut dihitung</summary>
            <ul className="nx-rules caption nx-muted">
              {d.limitations.map((x) => (
                <li key={x}>{x}</li>
              ))}
            </ul>
          </details>
        ) : null}
      </Load>
    </section>
  );
}

function Result({ r }: { r: ReplayResult }) {
  const desk = useDesk();
  const s = r.summary;
  const range = r.from && r.to ? `${DATE.format(new Date(r.from))} sampai ${DATE.format(new Date(r.to))}` : `${r.days} hari`;
  if (!r.trades || !s) return <Empty>{r.note ?? `Tidak ada entry di ${r.instrument} selama ${range}.`}</Empty>;
  const rows: [string, string, string?][] = [
    ["Untung bersih", usd(s.netPnlUsd), `nx-${tone(s.netPnlUsd)}`],
    ["Trade", String(r.trades)],
    ["Menang", s.winRate === null ? EMPTY : `${price(s.winRate * 100, 0)}%`],
    ["Rata-rata", s.expectancyR === null ? EMPTY : `${price(s.expectancyR, 2)}R`],
    ["Profit factor", num(s.profitFactor, 2)],
    ["Penurunan terdalam", s.maxDrawdownUsd === null ? EMPTY : usd(Math.abs(s.maxDrawdownUsd), false)],
  ];
  return (
    <div className="nx-form" role="group" aria-label="Hasil uji">
      <h3 className="heading">
        {r.instrument}, {range}
      </h3>
      <dl className="nx-stats">
        {rows.map(([k, v, color]) => (
          <div key={k}>
            <dt className="caption nx-muted">{k}</dt>
            <dd className={cx("num-md nx-num", color)}>{v}</dd>
          </div>
        ))}
      </dl>
      {s.sufficientSample ? null : (
        <p className="nx-note nx-note-warn">
          <Icon name="warning" size={18} />
          <span>Jumlah trade masih sedikit, jadi hasil ini belum bisa menjadi pegangan.</span>
        </p>
      )}
      {r.daily?.length ? <Daily days={r.daily} /> : null}
      <Trades r={r} desk={desk} />
      <p className="caption nx-muted">Hasil di masa lalu tidak menjamin hasil berikutnya.</p>
    </div>
  );
}

const day = (d: string) => DATE.format(new Date(`${d}T12:00:00+07:00`));
/** Untung dan rugi per hari. Angkanya juga ada di teks, supaya tidak hanya terbaca dari warna. */
function Daily({ days }: { days: NonNullable<ReplayResult["daily"]> }) {
  const top = Math.max(...days.map((d) => Math.abs(d.pnlUsd)), 0.01);
  return (
    <div className="nx-daily" role="list" aria-label="PnL per hari">
      {days.map((d) => (
        <div key={d.day} role="listitem" className="nx-num">
          <span className="caption nx-muted">{day(d.day)}</span>
          <span className="nx-daily-bar" aria-hidden>
            <i className={`is-${d.pnlUsd < 0 ? "loss" : "profit"}`} style={{ width: `${(Math.abs(d.pnlUsd) / top) * 100}%` }} />
          </span>
          <span className={cx("num-sm", `nx-${tone(d.pnlUsd)}`)}>{usd(d.pnlUsd)}</span>
        </div>
      ))}
    </div>
  );
}

const FIRST = 5;
function Trades({ r, desk }: { r: ReplayResult; desk: Desk }) {
  const [all, setAll] = useState(false);
  const list = [...(r.sample ?? [])].reverse();
  if (!list.length) return null;
  const digits = digitsOf(desk, r.instrument, list[0]!.entry);
  return (
    <div>
      <h3 className="label">{r.trades > list.length ? `${list.length} trade terakhir` : "Semua trade"}</h3>
      {list.slice(0, all ? undefined : FIRST).map((t) => (
        <div key={`${t.openedAt}${t.entry}`} className="ly-row" style={{ display: "grid", gap: 2 }}>
          <div className="nx-row">
            <span className={cx("label", t.side === "buy" ? "nx-up" : "nx-down")}>{t.side === "buy" ? "Buy" : "Sell"}</span>
            <span className="caption nx-muted nx-num nx-grow">{WHEN.format(new Date(t.openedAt))} WIB</span>
            <span className={cx("num-sm nx-num", `nx-${tone(t.pnlUsd)}`)}>{usd(t.pnlUsd)}</span>
          </div>
          <span className="caption nx-muted nx-num">
            {price(t.volume, 2)} lot, {price(t.entry, digits)} ke {price(t.exitPrice, digits)}, {OUT[t.outcome]}
          </span>
        </div>
      ))}
      {!all && list.length > FIRST ? (
        <Button variant="ghost" block onClick={() => setAll(true)}>
          Tampilkan {list.length} trade
        </Button>
      ) : null}
    </div>
  );
}
