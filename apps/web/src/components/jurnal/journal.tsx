"use client";

import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useMemo, useState, type ReactNode } from "react";
import { useTask } from "@/components/akun/frame";
import { Empty, Head, Load } from "@/components/layar/parts";
import { useUi } from "@/components/layar/ui-state";
import { BotBadge, Button, Delta, Icon, IconButton, InstrumentMark, Segmented } from "@/components/ui";
import { cx, pathOf, useWidth } from "@/components/ui/base";
import { nameBot } from "@/components/ui/bot-id";
import { Select, TextArea } from "@/components/ui/field";
import { journalApi, saveDay } from "@/lib/api/journal";
import type { GroupName, Journal, JournalDay, JournalQuery, JournalTrade } from "@/lib/api/types/journal";
import { symbolOf } from "@/lib/desk/base";
import { saveFile } from "@/lib/desk/files";
import {
  dayOf,
  dayText,
  facts,
  FLAG_TEXT,
  groupLabel,
  GROUPS,
  headline,
  insightText,
  lead,
  level,
  maker,
  monthDays,
  monthText,
  moveMonth,
  shortMoney,
  toCsv,
  today,
  winText,
} from "@/lib/desk/journal";
import { keys } from "@/lib/desk/keys";
import { explain } from "@/lib/desk/reasons";
import { useNow } from "@/lib/desk/views";
import { clock, lot, money, rMultiple, tone } from "@/lib/format";
import { BotCompareCard, ExcursionCard, HeatmapCard } from "./analytics";
import { JournalTradeDialog } from "./trade";

type Range = "week" | "month" | "all";
const RANGES = [
  { value: "week", label: "7 hari" },
  { value: "month", label: "Per bulan" },
  { value: "all", label: "Semua" },
] as const;
type Filter = Pick<JournalQuery, "bot" | "instrument" | "result" | "tag">;
const PAGE = 50;
/** Batas server untuk satu permintaan. */
const EXPORT_PAGE = 500;

export function JournalScreen({ user }: { user?: { id: string; name: string } }) {
  const { screen } = useUi();
  const router = useRouter();
  const now = today(useNow(60_000));
  const [range, setRange] = useState<Range>("month");
  const [month, setMonth] = useState(now.slice(0, 7));
  const [day, setDay] = useState<string | null>(null);
  const [filter, setFilter] = useState<Filter>({});
  const [open, setOpen] = useState<string | null>(null);
  const api = useMemo(() => journalApi(user?.id), [user?.id]);

  const days = monthDays(month);
  const span: JournalQuery =
    range === "month"
      ? { from: days[0]!, to: days[days.length - 1]! }
      : range === "week"
        ? { from: today(Date.parse(`${now}T00:00:00Z`) - 6 * 86_400_000 - 7 * 3_600_000), to: now }
        : {};
  const whole = { ...span, ...filter };
  const query = day ? { ...filter, from: day, to: day } : whole;
  const base = [...keys.journal, user?.id ?? ""];
  const list = useInfiniteQuery({
    queryKey: [...base, "list", query],
    queryFn: ({ signal, pageParam }) => api.read({ ...query, offset: pageParam, limit: PAGE }, signal),
    initialPageParam: 0,
    getNextPageParam: (p: Journal) => p.nextOffset,
    refetchInterval: 30_000,
  });
  /* Kalender tetap memperlihatkan sebulan penuh walaupun satu hari sedang dipilih. */
  const calendar = useQuery({
    queryKey: [...base, "days", whole],
    queryFn: ({ signal }) => api.read({ ...whole, limit: 1 }, signal),
    enabled: range === "month",
    refetchInterval: 30_000,
  });
  const first = list.data?.pages[0];
  first?.choices.bots.forEach((b) => nameBot(b.botId, b.botName));
  const items = list.data?.pages.flatMap((p) => p.items) ?? [];
  const currency = first?.currency ?? "";
  const pick = (r: Range) => {
    setRange(r);
    setDay(null);
  };
  const back = user ? `/pengguna/${encodeURIComponent(user.id)}` : "/";
  const mobile = screen.layout === "mobile";

  const left = (
    <>
      <div className="nx-row" style={{ flexWrap: "wrap" }}>
        <Segmented size="s" label="Rentang jurnal" options={[...RANGES]} value={range} onChange={pick} />
        <span className="nx-grow" />
        <Export query={query} api={api} currency={currency} empty={!first?.summary.trades} name={day ?? (range === "month" ? month : range)} />
      </div>
      <Filters value={filter} onChange={setFilter} choices={first?.choices} />
      {first && !first.upToDate ? <p className="caption ly-stale">Exness belum menjawab. Trade terbaru mungkin belum masuk.</p> : null}
      <Load name="Jurnal" space={420} of={list}>
        {first ? (
          <>
            <Summary journal={first} title={day ? dayText(day) : range === "month" ? monthText(month) : range === "week" ? "7 hari terakhir" : "Semua trade"} />
            <Insights journal={first} />
            <ExcursionCard journal={first} items={items} onOpen={setOpen} />
            <HeatmapCard journal={first} items={items} />
            <BotCompareCard
              journal={first}
              items={items}
              {...(filter.bot ? { activeBot: filter.bot } : {})}
              onFilterBot={(botId) =>
                setFilter((cur) => {
                  const { bot: _, ...rest } = cur;
                  return botId ? { ...rest, bot: botId } : rest;
                })
              }
            />
            <Groups journal={first} />
          </>
        ) : null}
      </Load>
    </>
  );
  const right = (
    <>
      {range === "month" ? (
        <Load name="Kalender" space={330} of={calendar}>
          <Calendar
            month={month}
            now={now}
            days={calendar.data?.days ?? []}
            currency={calendar.data?.currency ?? ""}
            value={day}
            onPick={(d) => setDay(d === day ? null : d)}
            onMove={(by) => {
              setMonth(moveMonth(month, by));
              setDay(null);
            }}
          />
        </Load>
      ) : null}
      {day ? (
        <DayNote
          key={`${day}:${calendar.data ? "ada" : ""}`}
          day={day}
          note={calendar.data?.days.find((d) => d.day === day)?.note ?? ""}
          readOnly={!!user}
          onClear={() => setDay(null)}
        />
      ) : null}
      <Head title="Daftar trade" />
      <Load name="Daftar trade" as="rows" of={list}>
        {items.length ? (
          <Trades items={items} days={first?.days ?? []} currency={currency} onOpen={setOpen} />
        ) : (
          <Empty>
            {Object.values(filter).some(Boolean)
              ? "Tidak ada trade yang cocok dengan saringan ini."
              : "Belum ada trade yang ditutup di rentang ini. Trade masuk ke jurnal sendiri setelah ditutup."}
          </Empty>
        )}
        {list.hasNextPage ? (
          <Button variant="neutral" block loading={list.isFetchingNextPage} onClick={() => void list.fetchNextPage()}>
            Muat trade sebelumnya
          </Button>
        ) : null}
        {first?.since ? (
          <p className="caption nx-muted" style={{ padding: "4px 4px 12px" }}>
            Trade tertua di jurnal akun ini ditutup {dayText(dayOf(first.since))}. Setiap akun Exness punya jurnal sendiri.
            {user ? "" : " Admin aplikasi juga bisa membaca jurnal ini."}
          </p>
        ) : null}
      </Load>
    </>
  );
  const dialog = open ? (
    <JournalTradeDialog key={open} id={open} api={api} base={base} currency={currency} tags={first?.choices.tags ?? []} readOnly={!!user} onClose={() => setOpen(null)} />
  ) : null;

  if (mobile)
    return (
      <main className="ly-page jr">
        <div className="nx-row">
          <IconButton variant="ghost" icon="left" label="Kembali" onClick={() => router.push(back)} />
          <h1 className="title ly-break">{user ? `Jurnal ${user.name}` : "Jurnal"}</h1>
        </div>
        {left}
        {right}
        {dialog}
      </main>
    );
  return (
    <div className={cx("jr", screen.layout === "tablet" ? "t-home t-one" : "d-home")}>
      <div className="nx-scroll ly-col">
        {user ? (
          <div className="nx-row">
            <Link href={back} className="label ly-more" aria-label="Kembali ke akun pengguna">
              <Icon name="left" size={18} />
            </Link>
            <h2 className="heading ly-break">Jurnal {user.name}</h2>
            <span className="caption nx-muted">Hanya bisa dilihat.</span>
          </div>
        ) : null}
        {left}
      </div>
      <div className="nx-scroll ly-col">{right}</div>
      {dialog}
    </div>
  );
}

function Filters({ value, onChange, choices }: { value: Filter; onChange: (f: Filter) => void; choices: Journal["choices"] | undefined }) {
  /* Pilihan yang sedang dipakai tetap ada walaupun rentangnya diganti dan tidak lagi memuatnya. */
  const keep = (list: string[], now: string | undefined) => (now && !list.includes(now) ? [now, ...list] : list);
  const set = (k: keyof Filter) => (v: string) => {
    const { [k]: _, ...rest } = value;
    onChange(v ? { ...rest, [k]: v } : rest);
  };
  const field = (k: keyof Filter, label: string, all: string, list: string[], name: (v: string) => string = (v) => v) => (
    <Select label={label} value={value[k] ?? ""} onChange={set(k)} options={[{ value: "", label: all }, ...list.map((v) => ({ value: v, label: name(v) }))]} />
  );
  const tags = keep(choices?.tags ?? [], value.tag);
  return (
    <div className="jr-filters" role="group" aria-label="Saringan jurnal">
      {field("bot", "Pembuat", "Semua pembuat", keep(choices?.bots.map((b) => b.botId) ?? [], value.bot), (v) => groupLabel("bot", v))}
      {field("instrument", "Instrumen", "Semua instrumen", keep(choices?.instruments ?? [], value.instrument))}
      {field("result", "Hasil", "Semua hasil", ["win", "loss"], (v) => (v === "win" ? "Menang" : "Kalah"))}
      {tags.length ? field("tag", "Tag", "Semua tag", tags) : null}
    </div>
  );
}

function Summary({ journal: { summary: s, currency }, title }: { journal: Journal; title: string }) {
  const [means, setMeans] = useState(false);
  const [ref, w] = useWidth(600);
  const h = 96;
  const zero = (4 + (1 - (0 - Math.min(...s.curve)) / (Math.max(...s.curve) - Math.min(...s.curve) || 1)) * (h - 8)).toFixed(1);
  const list = facts(s, currency);
  return (
    <section className="nx-card" aria-label="Ringkasan jurnal">
      <div>
        <h2 className="label nx-muted">{title}</h2>
        <Delta value={money(s.net, currency, true)} tone={tone(s.net)} size="xl" />
        <p className="body" style={{ margin: "4px 0 0" }}>
          {headline(s, currency)}
        </p>
      </div>
      {s.trades > 1 ? (
        <div ref={ref} className={`nx-${tone(s.net)}`}>
          <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`} role="img" aria-label="Kurva hasil kumulatif dari trade pertama sampai terakhir">
            <line x1="0" x2={w} y1={zero} y2={zero} stroke="var(--line-strong)" strokeDasharray="3 4" />
            <path d={pathOf(s.curve, w, h, 4)} fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" />
          </svg>
        </div>
      ) : null}
      {s.trades ? (
        <>
          <dl className="jr-facts">
            {list.map((f) => (
              <div key={f.label}>
                <dt className="caption nx-muted">{f.label}</dt>
                <dd className="label nx-num">{f.value}</dd>
                {means ? <dd className="caption nx-muted">{f.means}</dd> : null}
              </div>
            ))}
          </dl>
          <button type="button" className="nx-rowbtn label" aria-expanded={means} onClick={() => setMeans(!means)}>
            <span className="nx-grow">{means ? "Sembunyikan arti angka" : "Apa arti angka ini?"}</span>
            <Icon name={means ? "minus" : "info"} size={18} />
          </button>
        </>
      ) : null}
    </section>
  );
}

function Insights({ journal: { insights, summary, currency } }: { journal: Journal }) {
  if (!summary.trades) return null;
  return (
    <section className="nx-card" aria-label="Yang terlihat dari trade ini">
      <h2 className="heading">Yang terlihat dari trade ini</h2>
      {insights.length ? (
        <ul className="jr-insights">
          {insights.map((i) => (
            <li key={insightText(i, currency)}>
              <span className={i.good ? "nx-up" : "nx-warn"}>
                <Icon name={i.good ? "check" : "warning"} size={18} label={i.good ? "Bagus" : "Perlu diperhatikan"} />
              </span>
              <span className="body">{insightText(i, currency)}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="body nx-muted" style={{ margin: 0 }}>
          {summary.trades < 5
            ? `Baru ${summary.trades} trade. Kesimpulan baru ditulis mulai 5 trade.`
            : "Belum ada pola yang menonjol di rentang ini."}
        </p>
      )}
      <p className="caption nx-muted" style={{ margin: 0 }}>
        Dihitung dari trade yang sudah terjadi, bukan perkiraan hasil berikutnya.
      </p>
    </section>
  );
}

function Groups({ journal: { summary, currency } }: { journal: Journal }) {
  const [by, setBy] = useState<GroupName>("bot");
  if (!summary.trades) return null;
  const rows = summary.groups[by];
  const top = Math.max(...rows.map((g) => Math.abs(Number(g.net))), 0.01);
  return (
    <section className="nx-card" aria-label="Hasil per kelompok">
      <h2 className="heading">Hasil per kelompok</h2>
      <div className="nx-chips" role="group" aria-label="Kelompokkan menurut">
        {GROUPS.map((g) => (
          <button key={g.value} type="button" className={cx("nx-chip", by === g.value && "is-active")} aria-pressed={by === g.value} onClick={() => setBy(g.value)}>
            {g.label}
          </button>
        ))}
      </div>
      {rows.length ? (
        <ul className="jr-groups">
          {rows.map((g) => (
            <li key={g.key}>
              <div className="nx-row">
                <span className="label nx-grow ly-break">{groupLabel(by, g.key)}</span>
                <Delta value={money(g.net, currency, true)} tone={tone(g.net)} icon={false} />
              </div>
              <span className={cx("jr-bar", `nx-${tone(g.net)}`)} aria-hidden>
                <span style={{ width: `${(Math.abs(Number(g.net)) / top) * 100}%` }} />
              </span>
              <span className="caption nx-muted nx-num">
                {winText(g)}
                {g.averageR === null ? "" : `, rata-rata ${rMultiple(g.averageR)}`}
              </span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="body nx-muted" style={{ margin: 0 }}>
          {by === "tag" ? "Belum ada trade yang diberi tag. Buka satu trade untuk menambahkannya." : "Belum ada data."}
        </p>
      )}
    </section>
  );
}

const WEEK = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"];
function Calendar({
  month,
  now,
  days,
  currency,
  value,
  onPick,
  onMove,
}: {
  month: string;
  now: string;
  days: JournalDay[];
  currency: string;
  value: string | null;
  onPick: (day: string) => void;
  onMove: (by: number) => void;
}) {
  const by = new Map(days.map((d) => [d.day, d]));
  return (
    <section className="nx-card" aria-label="Kalender hasil">
      <div className="nx-row">
        <IconButton variant="ghost" icon="left" label="Bulan sebelumnya" onClick={() => onMove(-1)} />
        <h2 className="heading nx-grow" style={{ textAlign: "center" }}>
          {monthText(month)}
        </h2>
        <IconButton variant="ghost" icon="right" label="Bulan berikutnya" disabled={month >= now.slice(0, 7)} onClick={() => onMove(1)} />
      </div>
      <div className="jr-cal">
        {WEEK.map((d) => (
          <span key={d} className="caption nx-muted" aria-hidden>
            {d}
          </span>
        ))}
        {monthDays(month).map((d, i) => {
          const at = by.get(d);
          const way = at?.trades ? tone(at.net) : null;
          const says = at?.trades ? `${money(at.net, currency, true)} dari ${at.trades} trade` : "tidak ada trade";
          return (
            <button
              key={d}
              type="button"
              className={cx("jr-day", way && `is-${way}`)}
              style={i ? undefined : { gridColumnStart: lead(month) + 1 }}
              aria-pressed={value === d}
              disabled={d > now}
              onClick={() => onPick(d)}
            >
              <span className="nx-sr">{`${dayText(d)}, ${says}${at?.note ? ", ada catatan" : ""}`}</span>
              <span className="caption" aria-hidden>
                {i + 1}
                {at?.note ? <span className="jr-dot" /> : null}
              </span>
              {way ? <span className="jr-net nx-num" aria-hidden>{shortMoney(at!.net)}</span> : null}
            </button>
          );
        })}
      </div>
      <p className="caption nx-muted" style={{ margin: 0 }}>
        Tekan satu tanggal untuk melihat trade dan catatan hari itu.
      </p>
    </section>
  );
}

function DayNote({ day, note, readOnly, onClear }: { day: string; note: string; readOnly: boolean; onClear: () => void }) {
  const [text, setText] = useState(note);
  const client = useQueryClient();
  const { run, busy, off, note: says } = useTask((e) => explain(e));
  const save = () =>
    void run(async () => {
      await saveDay(day, text);
      await client.invalidateQueries({ queryKey: keys.journal });
    }, text.trim() ? "Catatan disimpan." : "Catatan dihapus.");
  return (
    <section className="nx-card" aria-label="Catatan hari">
      <div className="nx-row">
        <h2 className="heading nx-grow">{dayText(day)}</h2>
        <Button variant="ghost" size="s" onClick={onClear}>
          Tampilkan semua
        </Button>
      </div>
      {readOnly ? (
        <p className="body jr-note">{note || "Tidak ada catatan untuk hari ini."}</p>
      ) : (
        <>
          <TextArea
            label="Catatan hari ini"
            rows={3}
            maxLength={2000}
            value={text}
            onChange={setText}
            spellCheck
            placeholder="Misalnya kondisi pasar, suasana hati, atau pelajaran hari ini."
          />
          <Button variant="neutral" loading={busy} disabled={off || text === note} onClick={save}>
            Simpan catatan hari
          </Button>
          {says}
        </>
      )}
    </section>
  );
}

function Trades({ items, days, currency, onOpen }: { items: JournalTrade[]; days: JournalDay[]; currency: string; onOpen: (id: string) => void }) {
  const groups = new Map<string, JournalTrade[]>();
  for (const t of items) {
    const d = dayOf(t.closedAt);
    groups.set(d, [...(groups.get(d) ?? []), t]);
  }
  return [...groups].map(([d, list]) => {
    const sum = days.find((x) => x.day === d);
    return (
      <section key={d} className="ly-day">
        <h3 className="caption nx-muted nx-row">
          <span className="nx-grow">{dayText(d)}</span>
          {sum ? (
            <span className="nx-num">
              {sum.trades} trade, {money(sum.net, currency, true)}
            </span>
          ) : null}
        </h3>
        {sum?.note ? <p className="caption jr-note">{sum.note}</p> : null}
        {list.map((t) => (
          <Row key={t.positionId} t={t} currency={currency} onOpen={() => onOpen(t.positionId)} />
        ))}
      </section>
    );
  });
}

const SHORT_EXIT: Record<JournalTrade["exitReason"], string> = {
  SL_HIT: "SL",
  SL_PLUS_HIT: "SL+",
  BE_HIT: "BE",
  TP_HIT: "TP",
  TP_PARTIAL: "TP",
  AI_CLOSE: "AI",
  MANUAL_CLOSE: "Manual",
  BOT_CLOSE: "Bot",
  STOP_OUT: "Stop out",
  KILL_SWITCH: "Kill switch",
  UNKNOWN: "Tutup",
};
function Row({ t, currency, onOpen }: { t: JournalTrade; currency: string; onOpen: () => void }) {
  const symbol = symbolOf(t.instrument);
  const bad = t.flags.filter((f) => FLAG_TEXT[f][1] === "bad").length;
  const chip = (icon: string, text: ReactNode) => (
    <span className="nx-row" style={{ gap: 3 }}>
      <Icon name={icon} size={14} />
      {text}
    </span>
  );
  return (
    <button type="button" className="nx-trade jr-row" onClick={onOpen}>
      {symbol ? <InstrumentMark symbol={symbol} size={40} /> : null}
      <span className="nx-grow">
        <span className="nx-row">
          <span className="num-md">{t.instrument}</span>
          <span className={`label ${t.side === "buy" ? "nx-up" : "nx-down"}`}>{t.side === "buy" ? "Buy" : "Sell"}</span>
          <span className="num-sm nx-num">{lot(t.volume)}</span>
        </span>
        <span className="nx-row caption nx-muted nx-num">
          <BotBadge bot={maker(t)} compact />
          <span>
            {level(t, t.entryPrice)} → {level(t, t.exitPrice)}
          </span>
        </span>
        {bad || t.note || t.tags.length || t.rating ? (
          <span className="nx-row caption nx-muted jr-marks">
            {bad ? <span className="nx-warn">{chip("warning", `${bad} perhatian`)}</span> : null}
            {t.rating ? chip("check", `Nilai ${t.rating}`) : null}
            {t.note ? chip("draw", "Catatan") : null}
            {t.tags.length ? <span className="ly-break">{t.tags.join(", ")}</span> : null}
          </span>
        ) : null}
      </span>
      <span className="nx-pos-pnl">
        <Delta value={money(t.net, currency, true)} tone={tone(t.net)} size="md" icon={false} />
        <span className="caption nx-muted nx-num">
          {t.r === null ? "" : `${rMultiple(t.r)} · `}
          {SHORT_EXIT[t.exitReason]} · {clock(t.closedAt)}
        </span>
      </span>
      <Icon name="right" size={16} />
    </button>
  );
}

function Export({
  query,
  api,
  currency,
  empty,
  name,
}: {
  query: JournalQuery;
  api: ReturnType<typeof journalApi>;
  currency: string;
  empty: boolean;
  name: string;
}) {
  const { say } = useUi();
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try {
      const items: JournalTrade[] = [];
      for (let offset: number | null = 0; offset !== null; ) {
        const page: Journal = await api.read({ ...query, offset, limit: EXPORT_PAGE });
        items.push(...page.items);
        offset = page.nextOffset;
      }
      saveFile(`jurnal-${name}.csv`, toCsv(items, currency), "text/csv;charset=utf-8");
      say(`${items.length} trade diunduh. Berkasnya bisa dibuka di Excel atau Google Sheets.`, true);
    } catch (e) {
      say(`Jurnal gagal diunduh. ${explain(e)}`);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Button variant="neutral" size="s" icon="download" loading={busy} disabled={empty} onClick={() => void run()}>
      Unduh CSV
    </Button>
  );
}
