"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { Button, IconButton, Segmented } from "@/components/ui";
import { cx } from "@/components/ui/base";
import type { Symbol4 } from "@/components/ui/types";
import type { ReplayDays, ReportGroup, SignalReport, TestStats } from "@/lib/api/types/bots";
import { useBusy } from "@/lib/desk/act";
import { digitsOf, SYMBOL_OPTIONS } from "@/lib/desk/base";
import { useActiveSymbol, useDesk, useSignalReport } from "@/lib/desk/data";
import { costText, inR, percent, worth } from "@/lib/desk/tests";
import { useNoAccount, useOffline } from "@/lib/desk/views";
import { EMPTY, price } from "@/lib/format";
import { slots, useActions } from "./actions";
import { Parts } from "./hasil";
import { Empty, Load } from "./parts";
import { LiveTag } from "./shell";
import { useUi } from "./ui-state";

const DAYS = [7, 14, 30] as const;
const PHASE = { candle: "Mengambil candle dari Exness", uji: "Menilai sinyal" };
const DATE = new Intl.DateTimeFormat("id-ID", { day: "numeric", month: "short", timeZone: "Asia/Jakarta" });
const WHEN = new Intl.DateTimeFormat("id-ID", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "Asia/Jakarta" });
const SESSION = { ASIA: "Asia", LONDON: "London", LONDON_NY_OVERLAP: "Overlap London-NY", NEW_YORK: "New York", OFF_HOURS: "Di luar sesi utama" };
const KIND = { sweep: "Sweep", engulfing: "Engulfing", tweezer: "Tweezer", hammer: "Hammer" };
const GRADE = { "A+": "Grade A+", A: "Grade A", low: "Di bawah A (tidak ditampilkan di chart)" };
const NAMES: Record<string, string> = { ...SESSION, ...KIND, ...GRADE };

function Total({ s }: { s: TestStats }) {
  const w = worth(s);
  const rows: [string, string][] = [
    ["Rata-rata", inR(s.expectancyR)],
    ["Sinyal", String(s.trades)],
    ["Menang", percent(s.winRate)],
    ["Profit factor", s.profitFactor === null ? EMPTY : price(s.profitFactor, 2)],
  ];
  return (
    <>
      <p className={cx("label", `nx-${w.tone}`)}>{w.text}</p>
      {s.trades ? (
        <dl className="nx-stats">
          {rows.map(([k, v]) => (
            <div key={k}>
              <dt className="caption nx-muted">{k}</dt>
              <dd className="num-md nx-num">{v}</dd>
            </div>
          ))}
        </dl>
      ) : null}
      {s.winRateCI95 && s.trades ? (
        <p className="caption nx-muted nx-num">
          Dengan {s.trades} sinyal, win rate sebenarnya bisa antara {percent(s.winRateCI95[0])} dan {percent(s.winRateCI95[1])}.
        </p>
      ) : null}
    </>
  );
}

function Groups({ title, items }: { title: string; items: ReportGroup[] }) {
  if (!items.length) return null;
  return (
    <div>
      <h3 className="label">{title}</h3>
      <ul className="nx-tests" aria-label={title}>
        {items.map((g) => (
          <li key={g.key} className="ly-row">
            <span className="nx-row">
              <span className="label nx-grow ly-break">{NAMES[g.key] ?? g.key}</span>
              <span className={cx("num-sm nx-num", g.sufficientSample ? `nx-${worth(g).tone}` : "nx-muted")}>{inR(g.expectancyR)}</span>
            </span>
            <span className="caption nx-muted nx-num">
              {g.trades} sinyal{g.sufficientSample ? "" : " (sedikit)"}, menang {percent(g.winRate)}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function Report({ r, limits }: { r: SignalReport; limits: string[] }) {
  const desk = useDesk();
  const { entry, patterns } = r;
  return (
    <>
      <section className="nx-card" aria-label="Rekomendasi Entry">
        <h2 className="heading">Rekomendasi Entry</h2>
        <Total s={entry.total} />
        {entry.total.trades ? <Parts p={entry.periods} /> : null}
        <Groups title="Sesi" items={entry.groups.session} />
      </section>
      <section className="nx-card" aria-label="Pola candle A dan A+">
        <h2 className="heading">Pola candle A dan A+</h2>
        <Total s={patterns.total} />
        {patterns.total.trades ? <Parts p={patterns.periods} /> : null}
        <Groups title="Grade" items={patterns.groups.grade} />
        <Groups title="Timeframe" items={patterns.groups.timeframe} />
        <Groups title="Sesi" items={patterns.groups.session} />
        <Groups title="Jenis pola" items={patterns.groups.kind} />
      </section>
      <section className="nx-card" aria-label="Cara menghitung">
        <h2 className="heading">Cara menghitung</h2>
        <p className="caption nx-muted">
          1R adalah rugi bila Stop Loss kena. Rata-rata +0,20R berarti tiap sinyal untung seperlima dari risikonya, setelah biaya. Hasil di masa lalu tidak menjamin
          hasil berikutnya.
        </p>
        <ul className="nx-rules caption nx-muted">
          {[...costText(r.costs, digitsOf(desk, r.instrument as Symbol4, 0)), ...limits].map((x) => (
            <li key={x}>{x}</li>
          ))}
        </ul>
      </section>
    </>
  );
}

/** Sinyal chart dinilai atas candle lama di server. Tidak ada order yang dikirim. */
export function SignalReportScreen() {
  const { screen } = useUi();
  const router = useRouter();
  const q = useSignalReport();
  const act = useActions();
  const offline = useOffline();
  const none = useNoAccount();
  const busy = useBusy().has(slots.replay);
  const active = useActiveSymbol();
  const [own, setSym] = useState<Symbol4 | null>(null);
  const [days, setDays] = useState<ReplayDays>(30);
  const d = q.data;
  const sym = own ?? (d?.reports[0]?.instrument as Symbol4 | undefined) ?? active ?? "XAUUSD";
  const run = d?.running;
  const mine = run?.botId === "signals";
  const report = d?.reports.find((r) => r.instrument === sym);
  const mobile = screen.layout === "mobile";
  const controls = (
    <section className="nx-card" aria-label="Hitung rapor">
      <p className="caption nx-muted">Seberapa sering sinyal di chart untung setelah biaya, dihitung atas candle asli Exness. Tidak ada order yang dikirim.</p>
      <Segmented variant="quiet" size="s" label="Instrumen rapor" options={SYMBOL_OPTIONS} value={sym} onChange={setSym} />
      <Segmented
        variant="quiet"
        size="s"
        label="Rentang rapor"
        options={DAYS.map((n) => ({ value: String(n), label: `${n} hari` }))}
        value={String(days)}
        onChange={(n) => setDays(Number(n) as ReplayDays)}
      />
      {run ? (
        <div className="nx-form" role="status">
          <p className="label nx-num">
            {mine ? `${run.instrument}: ${PHASE[run.phase]}, ${Math.round(run.progress * 100)}%` : "Uji bot sedang berjalan. Tunggu sampai selesai."}
          </p>
          {mine ? (
            <>
              <progress className="nx-progress" aria-label="Kemajuan rapor" max={1} value={run.progress} />
              <p className="caption nx-muted">Rentang 30 hari bisa berjalan belasan menit. Halaman ini boleh ditutup.</p>
              <Button variant="neutral" block loading={busy} disabled={!!offline || busy} onClick={() => void act.cancelReport()}>
                Batalkan
              </Button>
            </>
          ) : null}
        </div>
      ) : (
        <Button block loading={busy} disabled={!!offline || none || busy} onClick={() => void act.startReport(sym, days)}>
          {report ? "Hitung ulang" : "Hitung rapor"}
        </Button>
      )}
      {offline ? <p className="caption nx-muted">{offline}</p> : null}
      {none ? <p className="caption nx-muted">Hubungkan akun Exness dulu untuk mengambil candle.</p> : null}
      {d?.error ? (
        <p role="alert" className="label nx-down">
          {d.error}
        </p>
      ) : null}
      {report ? (
        <p className="caption nx-muted nx-num">
          {report.instrument}, {DATE.format(new Date(report.from))} sampai {DATE.format(new Date(report.to))}. Dihitung {WHEN.format(new Date(report.testedAt))} WIB.
        </p>
      ) : null}
    </section>
  );
  const body = (
    <Load name="Rapor sinyal" as="lines" of={q}>
      {controls}
      {report ? <Report r={report} limits={d!.limitations} /> : run ? null : <Empty>Belum ada rapor untuk {sym}.</Empty>}
    </Load>
  );
  return mobile ? (
    <main className="ly-page">
      <div className="nx-row">
        <IconButton variant="ghost" icon="left" label="Kembali" onClick={() => router.push("/bot")} />
        <h1 className="title nx-grow">Rapor sinyal</h1>
        <LiveTag />
      </div>
      {body}
    </main>
  ) : (
    <div className="ly-rapor nx-scroll">{body}</div>
  );
}
