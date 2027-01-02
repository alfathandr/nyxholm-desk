"use client";

import { useState } from "react";
import { Button, Icon, Segmented } from "@/components/ui";
import { cx } from "@/components/ui/base";
import { botOf } from "@/components/ui/bot-id";
import type { PythonBotId, ReplayAnalytics, ReplayBucket, ReplayDays, ReplayRecord, ReplayResult, ReplayTrade } from "@/lib/api/types/bots";
import type { Symbol4 } from "@/components/ui/types";
import { useBusy } from "@/lib/desk/act";
import { digitsOf, SYMBOL_OPTIONS, SYMBOLS, usd, type Desk } from "@/lib/desk/base";
import { useActiveSymbol, useBots, useDesk, useReplay } from "@/lib/desk/data";
import { costText, inR, liveText, percent, PERIOD_TEXT } from "@/lib/desk/tests";
import { useOffline } from "@/lib/desk/views";
import { EMPTY, price, tone } from "@/lib/format";
import { slots, useActions } from "./actions";
import { Note, Parts } from "./hasil";
import { CardHead, Empty, Load } from "./parts";
import { useUi } from "./ui-state";

const DAYS = [7, 14, 30] as const;
const PHASE = { candle: "Mengambil candle dari Exness", uji: "Menjalankan aturan bot" };
const OUT: Record<ReplayTrade["outcome"], string> = { tp: "Kena TP", sl: "Kena SL", timeout: "Batas waktu", bot: "Ditutup bot", open: "Masih terbuka" };
const SKIPPED: Record<string, string> = {
  NO_SETUP: "Syarat entry belum terpenuhi",
  BLOCKED_SESSION: "Di luar jam aktif bot",
  BLOCKED_HOSTILE_REGIME: "Kondisi market tidak cocok untuk bot",
  BLOCKED_HTF_OPPOSING: "Arah timeframe besar berlawanan",
  BLOCKED_SPREAD_RATIO: "Spread terlalu lebar dibanding target",
  BLOCKED_DIRECTION_COOLDOWN: "Jeda setelah entry searah",
  BLOCKED_MIN_LOT_RISK: "Lot terkecil melebihi batas risiko",
  BLOCKED_NO_DATA: "Data candle belum cukup",
};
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
      <Segmented variant="quiet" size="s" label="Instrumen uji" options={SYMBOL_OPTIONS} value={sym} onChange={setSym} />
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
              {here
                ? `${PHASE[run.phase]}, ${Math.round(run.progress * 100)}%`
                : `${run.botId === "signals" ? "Rapor sinyal sedang dihitung" : `${botOf(run.botId as PythonBotId).name} sedang diuji`}. Tunggu sampai selesai.`}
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
        {d && d.history.length > 1 ? <History items={d.history} /> : null}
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
  if (!r.trades || !s)
    return (
      <>
        <Empty>{r.note ?? `Tidak ada entry di ${r.instrument} selama ${range}.`}</Empty>
        <Skipped by={r.skipReasonBreakdown} />
      </>
    );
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
      {r.testedAt ? <p className="caption nx-muted nx-num">Diuji {WHEN.format(new Date(r.testedAt))} WIB</p> : null}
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
      {r.costs ? <Costs r={r} costs={r.costs} desk={desk} /> : null}
      {r.periods ? <Parts p={r.periods} /> : null}
      {r.live ? <Live live={r.live} tested={s.expectancyR} /> : null}
      {r.analytics ? <Analytics a={r.analytics} /> : null}
      {r.daily?.length ? <Daily days={r.daily} /> : null}
      <Trades r={r} desk={desk} />
      <p className="caption nx-muted">Hasil di masa lalu tidak menjamin hasil berikutnya.</p>
    </div>
  );
}

function Costs({ r, costs: c, desk }: { r: ReplayResult; costs: NonNullable<ReplayResult["costs"]>; desk: Desk }) {
  const rows: [string, number][] = [
    ["Sebelum biaya", c.grossPnlUsd],
    ["Komisi", -c.commissionUsd],
    ["Selisih harga Stop Loss", -c.slippageUsd],
  ];
  return (
    <div className="nx-form" role="group" aria-label="Biaya">
      <h3 className="label">Biaya</h3>
      <dl className="nx-stats">
        {rows.map(([k, v]) => (
          <div key={k}>
            <dt className="caption nx-muted">{k}</dt>
            <dd className="num-sm nx-num">{usd(v)}</dd>
          </div>
        ))}
      </dl>
      <ul className="nx-rules caption nx-muted">
        {costText(c, digitsOf(desk, r.instrument, r.sample?.[0]?.entry ?? 0)).map((x) => (
          <li key={x}>{x}</li>
        ))}
        {c.overnightTrades ? <li>{c.overnightTrades} trade melewati pergantian hari. Swap-nya tidak ikut dihitung.</li> : null}
      </ul>
    </div>
  );
}

function Live({ live, tested }: { live: NonNullable<ReplayResult["live"]>; tested: number | null }) {
  const t = liveText(live);
  const s = live.results;
  return (
    <div className="nx-form" role="group" aria-label="Dibanding trade sungguhan">
      <h3 className="label">Dibanding trade sungguhan</h3>
      {s.trades ? (
        <dl className="nx-stats">
          <div>
            <dt className="caption nx-muted">Rata-rata uji</dt>
            <dd className="num-sm nx-num">{inR(tested)}</dd>
          </div>
          <div>
            <dt className="caption nx-muted">Rata-rata sungguhan</dt>
            <dd className="num-sm nx-num">{inR(s.expectancyR)}</dd>
          </div>
          <div>
            <dt className="caption nx-muted">Trade sungguhan</dt>
            <dd className="num-sm nx-num">{s.trades}</dd>
          </div>
        </dl>
      ) : null}
      <Note warn={t.warn}>{t.text}</Note>
      {live.otherSettings ? (
        <p className="caption nx-muted">{live.otherSettings} trade sungguhan berjalan dengan setelan lain dari yang diuji.</p>
      ) : null}
    </div>
  );
}

/** Uji yang tersimpan, supaya dua setelan bisa dibandingkan. */
function History({ items }: { items: ReplayRecord[] }) {
  return (
    <details className="nx-more">
      <summary className="label">Bandingkan dengan uji sebelumnya ({items.length - 1})</summary>
      <ul className="nx-tests" aria-label="Uji tersimpan">
        {items.map((t, i) => (
          <li key={t.id} className="ly-row">
            <span className="nx-row">
              <span className="label nx-grow nx-num">
                {t.instrument}, {t.days} hari{i ? "" : " (terakhir)"}
              </span>
              <span className={cx("num-sm nx-num", t.netPnlUsd === null ? "" : `nx-${tone(t.netPnlUsd)}`)}>
                {t.netPnlUsd === null ? EMPTY : usd(t.netPnlUsd)}
              </span>
            </span>
            <span className="caption nx-muted nx-num">
              {WHEN.format(new Date(t.testedAt))} WIB, setelan revisi {t.configRevision ?? EMPTY}
            </span>
            <span className="caption nx-muted nx-num">
              {t.trades} trade{t.sufficientSample ? "" : " (sedikit)"}, menang {percent(t.winRate)}, rata-rata {inR(t.expectancyR)}, profit factor {num(t.profitFactor, 2)}
            </span>
            {t.periods && t.sufficientSample ? <span className="caption nx-muted">{PERIOD_TEXT[t.periods].text}</span> : null}
          </li>
        ))}
      </ul>
    </details>
  );
}

/** Kenapa tidak ada entry. Satu menit yang diperiksa dihitung satu kali. */
function Skipped({ by }: { by: ReplayResult["skipReasonBreakdown"] }) {
  const rows = Object.entries(by ?? {});
  const total = rows.reduce((sum, [, n]) => sum + n, 0);
  if (!total) return null;
  return (
    <div className="nx-form" role="group" aria-label="Alasan tidak ada entry">
      <h3 className="label">Alasan bot tidak entry</h3>
      <ul className="nx-rules caption nx-muted">
        {rows.slice(0, 5).map(([code, n]) => (
          <li key={code} className="nx-num">
            {SKIPPED[code] ?? code}: {price(n, 0)} menit ({price((n / total) * 100, 0)}%)
          </li>
        ))}
      </ul>
    </div>
  );
}

const ANALYTICS_TABS = [
  { value: "market", label: "Kondisi market" },
  { value: "session", label: "Sesi" },
  { value: "day", label: "Hari" },
  { value: "hour", label: "Jam (WIB)" },
  { value: "side", label: "Arah & Hasil" },
] as const;
type AnalyticsTab = (typeof ANALYTICS_TABS)[number]["value"];

const pct = (v: number | null | undefined) => (v === null || v === undefined ? EMPTY : `${price(v * 100, 0)}%`);

function Analytics({ a }: { a: ReplayAnalytics }) {
  const [tab, setTab] = useState<AnalyticsTab>("market");
  const h = a.highlights;
  const bestHoursLabel = h.bestHoursWib.length ? h.bestHoursWib.map((x) => x.label).join(", ") : EMPTY;
  const cards: [string, string, string][] = [
    ["Kondisi terbaik", h.bestMarketCondition?.label ?? EMPTY, h.bestMarketCondition ? `${pct(h.bestMarketCondition.winRate)} (${h.bestMarketCondition.trades} trade)` : ""],
    ["Sesi terbaik", h.bestSession?.label ?? EMPTY, h.bestSession ? `${pct(h.bestSession.winRate)} (${h.bestSession.trades} trade)` : ""],
    ["Hari terbaik (WIB)", h.bestDayOfWeek?.label ?? EMPTY, h.bestDayOfWeek ? `${pct(h.bestDayOfWeek.winRate)} (${h.bestDayOfWeek.trades} trade)` : ""],
    ["Jam terbaik (WIB)", bestHoursLabel, h.bestHoursWib[0] ? `${pct(h.bestHoursWib[0].winRate)}` : ""],
  ];

  const holding = a.holding;
  const holdStats: [string, string][] = [
    ["Rata-rata durasi", `${price(holding.avgMinutes, 0)} mnt`],
    ["Rata-rata MFE / MAE", `${price(holding.avgMfeR, 2)}R / ${price(holding.avgMaeR, 2)}R`],
    ["Deret menang / kalah", `${holding.maxWinStreak} / ${holding.maxLossStreak}`],
    ["Volatilitas terbaik", h.bestVolatility?.label ?? EMPTY],
  ];

  return (
    <div className="nx-form" role="region" aria-label="Analisa hasil uji">
      <h3 className="heading">Ringkasan kecocokan</h3>
      <dl className="nx-stats">
        {cards.map(([k, v, sub]) => (
          <div key={k}>
            <dt className="caption nx-muted">{k}</dt>
            <dd className="label ly-break">{v}</dd>
            {sub ? <dd className="caption nx-muted nx-num">{sub}</dd> : null}
          </div>
        ))}
      </dl>
      {h.notes.length ? (
        <ul className="nx-rules caption nx-muted">
          {h.notes.map((n) => (
            <li key={n}>{n}</li>
          ))}
        </ul>
      ) : null}
      <dl className="nx-stats">
        {holdStats.map(([k, v]) => (
          <div key={k}>
            <dt className="caption nx-muted">{k}</dt>
            <dd className="num-sm nx-num">{v}</dd>
          </div>
        ))}
      </dl>

      <h3 className="label">Rincian analisa</h3>
      <Segmented
        variant="quiet"
        size="s"
        label="Kategori analisa"
        options={[...ANALYTICS_TABS]}
        value={tab}
        onChange={(v) => setTab(v as AnalyticsTab)}
      />
      {tab === "market" ? (
        <div className="nx-form">
          <BucketList title="Kondisi market" items={a.byMarketCondition} />
          <BucketList title="Volatilitas" items={a.byVolatility} />
        </div>
      ) : null}
      {tab === "session" ? <BucketList title="Sesi trading" items={a.bySession} /> : null}
      {tab === "day" ? <BucketList title="Hari (WIB)" items={a.byDayOfWeek} /> : null}
      {tab === "hour" ? <BucketList title="Jam masuk (WIB)" items={a.byHourWib} /> : null}
      {tab === "side" ? (
        <div className="nx-form">
          <BucketList title="Arah posisi" items={a.bySide} />
          <BucketList title="Hasil penutupan" items={a.byOutcome} />
        </div>
      ) : null}
    </div>
  );
}

function BucketList({ title, items }: { title: string; items: ReplayBucket[] }) {
  if (!items.length) return null;
  return (
    <div style={{ display: "grid", gap: 6 }}>
      <span className="caption nx-muted">{title}</span>
      {items.map((b) => {
        const wr = b.winRate ?? 0;
        return (
          <div key={b.key} className="ly-row" style={{ display: "grid", gap: 4 }}>
            <div className="nx-row" style={{ gap: 8 }}>
              <span className="label nx-grow ly-break">{b.label}</span>
              <span className="caption nx-muted nx-num">
                {b.trades} trade{b.sufficientSample ? "" : " (kecil)"}
              </span>
              <span className="num-sm nx-num">{pct(b.winRate)}</span>
              <span className={cx("num-sm nx-num", `nx-${tone(b.netPnlUsd)}`)}>{usd(b.netPnlUsd)}</span>
            </div>
            <div className="nx-row" style={{ gap: 8, alignItems: "center" }}>
              <span className="nx-daily-bar nx-grow" aria-hidden>
                <i className={`is-${wr >= 0.5 ? "profit" : "loss"}`} style={{ width: `${Math.max(0, Math.min(100, wr * 100))}%` }} />
              </span>
              <span className="caption nx-muted nx-num">
                Rata-rata {b.expectancyR === null ? EMPTY : `${price(b.expectancyR, 2)}R`}
              </span>
            </div>
          </div>
        );
      })}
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
